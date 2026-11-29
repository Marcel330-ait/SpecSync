"""Capture or restore a quiescent SpecSync database and its available originals."""

import argparse
import hashlib
import json
import os
import subprocess
from datetime import UTC, datetime
from pathlib import Path

from psycopg.conninfo import make_conninfo
from specsync.db import get_database_url
from specsync.storage import COPY_BLOCK_BYTES, LocalObjectStore
from sqlalchemy import create_engine
from sqlalchemy.engine import make_url

DUMP = "database.dump"
MANIFEST = "manifest.json"
FORMAT_VERSION = 1


def pg_tool(command, database_url, *arguments):
    url = make_url(database_url)
    params = url.translate_connect_args(username="user", database="dbname") | dict(url.query)
    password = params.pop("password", None)
    environment = os.environ.copy()
    if password is not None:
        environment["PGPASSWORD"] = str(password)
    subprocess.run(
        [command, "--no-password", "--dbname", make_conninfo(**params), *map(str, arguments)],
        env=environment,
        check=True,
    )


def fingerprint(path):
    with path.open("rb") as stream:
        return {"bytes": os.fstat(stream.fileno()).st_size, "sha256": hashlib.file_digest(stream, "sha256").hexdigest()}


def object_path(root, key):
    path = LocalObjectStore(root).original_path(key)
    if path.resolve() != path:
        raise ValueError(f"Original path must be inside its storage directory: {key}")
    return path


def copy_objects(objects, source_root, destination_root):
    for item in objects:
        key = item["key"]
        source = object_path(source_root, key)
        destination = object_path(destination_root, key)
        destination.parent.mkdir(parents=True, exist_ok=True)
        digest = hashlib.sha256()
        size = 0
        with source.open("rb") as original, destination.open("xb") as copy:
            while block := original.read(COPY_BLOCK_BYTES):
                copy.write(block)
                digest.update(block)
                size += len(block)
            copy.flush()
            os.fsync(copy.fileno())
        if size != item["bytes"] or digest.hexdigest() != item["sha256"]:
            raise ValueError(f"Original does not match the registered size and SHA-256: {key}")


def catalog_state(connection):
    tables = connection.exec_driver_sql(
        "SELECT tablename FROM pg_tables WHERE schemaname = 'public' ORDER BY tablename"
    ).scalars()
    quote = connection.dialect.identifier_preparer.quote
    counts = {
        name: connection.exec_driver_sql(f"SELECT count(*) FROM public.{quote(name)}").scalar_one() for name in tables
    }
    originals = connection.exec_driver_sql(
        "SELECT object_key AS key, byte_size AS bytes, sha256 FROM public.source_files "
        "WHERE state = 'available' ORDER BY object_key"
    ).mappings()
    return {
        "tables": counts,
        "revisions": list(
            connection.exec_driver_sql("SELECT version_num FROM public.alembic_version ORDER BY version_num").scalars()
        ),
        "objects": [dict(row) for row in originals],
    }


def capture(bundle, objects, engine, database_url):
    bundle.mkdir(parents=True, exist_ok=False)
    with engine.connect().execution_options(isolation_level="REPEATABLE READ", postgresql_readonly=True) as connection:
        snapshot = connection.exec_driver_sql("SELECT pg_export_snapshot()").scalar_one()
        server_version = connection.exec_driver_sql("SHOW server_version").scalar_one()
        state = catalog_state(connection)
        pg_tool(
            "pg_dump",
            database_url,
            "--format=custom",
            "--no-owner",
            "--no-privileges",
            "--snapshot",
            snapshot,
            "--file",
            bundle / DUMP,
        )
        copy_objects(state["objects"], objects, bundle)
    manifest = {
        "format_version": FORMAT_VERSION,
        "captured_at": datetime.now(UTC).isoformat(),
        "postgres_version": server_version,
        "dump": fingerprint(bundle / DUMP),
        **state,
    }
    with (bundle / MANIFEST).open("x", encoding="utf-8") as stream:
        json.dump(manifest, stream, ensure_ascii=False, indent=2)
        stream.write("\n")
        stream.flush()
        os.fsync(stream.fileno())
    return manifest


def require_empty_database(connection):
    occupied = connection.exec_driver_sql(
        "SELECT EXISTS (SELECT FROM pg_namespace AS n "
        "WHERE n.nspname <> 'information_schema' AND NOT starts_with(n.nspname::text, 'pg_') "
        "AND (n.nspname <> 'public' OR EXISTS (SELECT FROM pg_class WHERE relnamespace = n.oid) "
        "OR EXISTS (SELECT FROM pg_proc WHERE pronamespace = n.oid))) "
        "OR EXISTS (SELECT FROM pg_extension WHERE extname <> 'plpgsql')"
    ).scalar_one()
    if occupied:
        raise ValueError("Restore requires a newly created, empty PostgreSQL database.")


def restore(bundle, objects, engine, database_url):
    with (bundle / MANIFEST).open(encoding="utf-8") as stream:
        manifest = json.load(stream)
    if manifest["format_version"] != FORMAT_VERSION or manifest["dump"] != fingerprint(bundle / DUMP):
        raise ValueError("Backup version, dump size, or dump SHA-256 failed verification.")
    with engine.connect() as connection:
        require_empty_database(connection)
    objects.mkdir(parents=True, exist_ok=False)
    copy_objects(manifest["objects"], bundle, objects)
    pg_tool(
        "pg_restore",
        database_url,
        "--no-owner",
        "--no-privileges",
        "--exit-on-error",
        "--single-transaction",
        bundle / DUMP,
    )
    with engine.connect() as connection:
        restored = catalog_state(connection)
    if any(restored[field] != manifest[field] for field in restored):
        raise ValueError("Restored tables, migration revision, or registered originals differ from the backup.")
    return manifest


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("operation", choices=("capture", "restore"))
    parser.add_argument("bundle", type=Path, help="New backup directory or an existing trusted backup directory")
    parser.add_argument(
        "--objects", type=Path, required=True, help="Original storage root or a new restore storage root"
    )
    parser.add_argument(
        "--quiescent",
        action="store_true",
        help="Confirm the selected database and original store are isolated from API, worker, and maintenance writes",
    )
    args = parser.parse_args()
    if not args.quiescent:
        parser.error("Pause writers and maintenance for the selected database and storage or use an isolated fixture.")
    database_url = get_database_url()
    engine = create_engine(database_url, hide_parameters=True)
    try:
        operation = capture if args.operation == "capture" else restore
        manifest = operation(args.bundle.resolve(), args.objects.resolve(), engine, database_url)
    finally:
        engine.dispose()
    print(
        json.dumps(
            {
                "operation": args.operation,
                "postgres_version": manifest["postgres_version"],
                "revisions": manifest["revisions"],
                "tables": manifest["tables"],
                "originals": len(manifest["objects"]),
                "original_bytes": sum(item["bytes"] for item in manifest["objects"]),
                "dump_sha256": manifest["dump"]["sha256"],
            },
            indent=2,
        )
    )


if __name__ == "__main__":
    main()
