"""Run isolated loopback catalog, workbook, and mixed workload benchmarks."""

import argparse
import asyncio
import json
import math
import os
import platform
import random
import re
import secrets
import socket
import subprocess
import sys
from collections import Counter
from contextlib import ExitStack, contextmanager
from hashlib import file_digest, md5
from pathlib import Path
from statistics import median
from time import perf_counter, sleep
from uuid import UUID, uuid4

import httpx
import sqlalchemy as sa
from openpyxl import Workbook
from specsync.auth import issue_token
from sqlalchemy.engine import make_url

BASE_HEADERS = ("name", "description", "supplier_code", "color_label", "material")
SUPPLIER_COUNT = 10
TERMINAL_JOB_STATES = ("ready_for_review", "failed", "cancelled")


def synthetic_uuid(company_id, kind, index):
    return UUID(hex=md5(f"{company_id}/{kind}/{index}".encode(), usedforsecurity=False).hexdigest())


def runtime_env(args, output):
    env = os.environ.copy()
    env.update(
        DATABASE_URL=args.database_url,
        PYTHONPATH=str(args.source_root / "backend"),
        SPECSYNC_JWT_SECRET=secrets.token_urlsafe(32),
        SPECSYNC_STORAGE_DIR=str(output / "storage"),
        TEMP=str(output),
        TMP=str(output),
    )
    if args.profile == "mixed":
        env.update(
            SPECSYNC_AGENT_PROVIDER="disabled",
            SPECSYNC_AGENT_AUTO_FAILOVER="disabled",
            SPECSYNC_VISION_PROVIDER="disabled",
            SPECSYNC_LOCAL_PILOT="0",
        )
    os.environ["SPECSYNC_JWT_SECRET"] = env["SPECSYNC_JWT_SECRET"]
    return env


def verify_benchmark_database(engine):
    with engine.connect() as connection:
        current = connection.execute(
            sa.text(
                "SELECT current_database() AS database, rolname, rolsuper, rolcreatedb, rolcreaterole "
                "FROM pg_roles WHERE rolname = current_user"
            )
        ).one()
        if current.database != current.rolname or any((current.rolsuper, current.rolcreatedb, current.rolcreaterole)):
            raise RuntimeError("Use a dedicated matching benchmark database and role with no cluster privileges")
        return {
            setting: connection.exec_driver_sql(f"SHOW {setting}").scalar_one()
            for setting in ("server_version", "fsync", "synchronous_commit", "max_connections")
        }


def seed_tenant(engine, user_count):
    company_id = uuid4()
    subjects = [f"benchmark:{uuid4()}" for _ in range(user_count)]
    users = [
        {"user_id": uuid4(), "subject": subject, "name": f"Benchmark employee {index + 1}"}
        for index, subject in enumerate(subjects)
    ]
    with engine.begin() as connection:
        connection.execute(
            sa.text("INSERT INTO companies (company_id, name) VALUES (:company, 'Synthetic benchmark')"),
            {"company": company_id},
        )
        connection.execute(
            sa.text("INSERT INTO app_users (user_id, auth_subject, display_name) VALUES (:user_id, :subject, :name)"),
            users,
        )
        connection.execute(
            sa.text("INSERT INTO company_members (company_id, user_id, role) VALUES (:company, :user_id, 'employee')"),
            [{"company": company_id, "user_id": user["user_id"]} for user in users],
        )
    return company_id, users[0]["user_id"], subjects


def seed_catalog(engine, company_id, verification_actor_id, count):
    params = {
        "company": company_id,
        "verification_actor": verification_actor_id,
        "count": count,
        "prefix": str(company_id),
        "supplier_count": SUPPLIER_COUNT,
    }
    with engine.begin() as connection:
        connection.execute(
            sa.text(
                """
                INSERT INTO suppliers (company_id, supplier_id, display_name)
                VALUES (:company, :supplier, :name)
                """
            ),
            [
                {
                    "company": company_id,
                    "supplier": synthetic_uuid(company_id, "supplier", index),
                    "name": f"Synthetic supplier {index}",
                }
                for index in range(SUPPLIER_COUNT)
            ],
        )
        for query in (
            """
            INSERT INTO products (company_id, product_id, name)
            SELECT :company, CAST(md5(:prefix || '/product/' || item) AS uuid), 'Synthetic garment ' || item
            FROM generate_series(1, :count) item
            """,
            """
            INSERT INTO product_variants (company_id, product_id, variant_id, color_label)
            SELECT :company, CAST(md5(:prefix || '/product/' || item) AS uuid),
                   CAST(md5(:prefix || '/variant/' || item) AS uuid), 'Navy'
            FROM generate_series(1, :count) item
            """,
            """
            INSERT INTO supplier_identifiers
                (company_id, supplier_id, product_id, variant_id, raw_code, normalized_code,
                 verification_status, verified_by, verified_at)
            SELECT :company, CAST(md5(:prefix || '/supplier/' || (item % :supplier_count)) AS uuid),
                   CAST(md5(:prefix || '/product/' || item) AS uuid), CAST(md5(:prefix || '/variant/' || item) AS uuid),
                   'SKU-' || item, 'sku-' || item, 'verified', :verification_actor, now()
            FROM generate_series(1, :count) item
            """,
        ):
            connection.execute(sa.text(query), params)
        for table in ("products", "product_variants", "supplier_identifiers", "company_members", "app_users"):
            connection.exec_driver_sql(f"ANALYZE {table}")


@contextmanager
def local_process(args, env, output, logfile, *cmd):
    with (output / logfile).open("wb") as log:
        process = subprocess.Popen(
            [sys.executable, *cmd],
            cwd=args.source_root,
            env=env,
            stdin=subprocess.DEVNULL,
            stdout=log,
            stderr=subprocess.STDOUT,
        )
        try:
            yield process
        finally:
            if process.poll() is None:
                process.terminate()
                try:
                    process.wait(timeout=10)
                except subprocess.TimeoutExpired:
                    process.kill()
                    process.wait()


def wait_for_http(client, process):
    deadline = perf_counter() + 30
    while perf_counter() < deadline:
        if process.poll() is not None:
            break
        try:
            if client.get("/healthz").status_code == 200:
                return
        except httpx.TransportError:
            pass
        sleep(0.15)
    raise RuntimeError("Benchmark server failed to become healthy. See api.log.")


def percentile(samples, percentile_value):
    ordered = sorted(samples)
    return ordered[math.ceil(len(samples) * percentile_value) - 1]


async def run_exact_search(base_url, company, subjects, rows, requests_per_user, *, workload=None, observations=None):
    go = asyncio.Event()
    all_warmed = asyncio.Event()
    ready_users = 0
    active_requests = 0
    peak_active_requests = 0
    background = None

    async def virtual_user(user_index, subject):
        nonlocal ready_users
        rng = random.Random(104729 + user_index)
        token = issue_token(subject, company)
        failures = Counter()
        latencies = []
        async with httpx.AsyncClient(
            base_url=base_url,
            headers={"Authorization": f"Bearer {token}"},
            timeout=10,
            limits=httpx.Limits(max_connections=1, max_keepalive_connections=1),
            trust_env=False,
        ) as client:

            async def lookup(item):
                nonlocal active_requests, peak_active_requests
                supplier = synthetic_uuid(company, "supplier", item % SUPPLIER_COUNT)
                expected = str(synthetic_uuid(company, "product", item))
                started = perf_counter()
                active_requests += 1
                if go.is_set():
                    peak_active_requests = max(peak_active_requests, active_requests)
                try:
                    response = await client.get(
                        "/api/v1/products",
                        params={"supplier_id": str(supplier), "supplier_code": f"SKU-{item}"},
                    )
                    elapsed = (perf_counter() - started) * 1000
                    if response.status_code != 200:
                        return None, f"http_{response.status_code}"
                    items = response.json()["items"]
                    if len(items) != 1 or items[0]["product_id"] != expected:
                        return None, "wrong_result"
                    return elapsed, None
                except httpx.TransportError as exc:
                    return None, type(exc).__name__
                finally:
                    active_requests -= 1

            warmup_errors = []
            for _ in range(5):
                _, failure = await lookup(rng.randint(1, rows))
                if failure:
                    warmup_errors.append(failure)
            ready_users += 1
            if ready_users == len(subjects):
                all_warmed.set()
            await go.wait()
            requests = 0
            while (background is None and requests < requests_per_user) or (background and not background.done()):
                request_started = perf_counter()
                latency, error = await lookup(rng.randint(1, rows))
                requests += 1
                if observations is not None:
                    observations.append((request_started, perf_counter(), user_index, latency, error))
                if error:
                    failures[error] += 1
                else:
                    latencies.append(latency)
        return latencies, failures, warmup_errors

    tasks = [asyncio.create_task(virtual_user(index, subject)) for index, subject in enumerate(subjects)]
    await asyncio.wait_for(all_warmed.wait(), timeout=60)
    started = perf_counter()
    if workload is not None:
        background = asyncio.create_task(workload())
    go.set()
    results = await asyncio.gather(*tasks)
    if background is not None:
        await background
    elapsed = perf_counter() - started
    samples = [sample for latencies, _, _ in results for sample in latencies]
    errors = Counter()
    warmup_errors = Counter()
    for _, failures, warmups in results:
        errors.update(failures)
        warmup_errors.update(warmups)
    return {
        "target_met_for_this_run": bool(samples)
        and not errors
        and not warmup_errors
        and percentile(samples, 0.95) <= 2000,
        "catalog_products": rows,
        "catalog_variants": rows,
        "verified_supplier_identifiers": rows,
        "suppliers": SUPPLIER_COUNT,
        "concurrent_authenticated_users": len(subjects),
        "peak_requests_in_flight": peak_active_requests,
        "requests_per_user": requests_per_user if background is None else None,
        "warmup_requests_per_user": 5,
        "successful_responses": len(samples),
        "errors": dict(errors),
        "warmup_errors": dict(warmup_errors),
        "seconds": round(elapsed, 3),
        "successful_requests_per_second": round(len(samples) / elapsed, 2),
        "p50_ms": round(median(samples), 2) if samples else None,
        "p95_ms": round(percentile(samples, 0.95), 2) if samples else None,
        "p99_ms": round(percentile(samples, 0.99), 2) if samples else None,
        "max_ms": round(max(samples), 2) if samples else None,
    }, samples


def write_workbook(path, rows):
    path.parent.mkdir(parents=True, exist_ok=True)
    workbook = Workbook(write_only=True)
    sheet = workbook.create_sheet("Catalog")
    sheet.append(BASE_HEADERS)
    for index in range(1, rows + 1):
        sheet.append((f"Garment {index}", f"Description {index}", f"SKU-{index}", "Navy", "100% cotton"))
    workbook.save(path)
    workbook.close()


def run_workbook_import(args, client, engine, company, subject, workbook, worker_stack, *, on_status=None):
    headers = {"Authorization": f"Bearer {issue_token(subject, company)}"}
    with engine.connect() as connection:
        size = connection.execute(sa.text("SELECT pg_database_size(current_database())")).scalar_one()

    started = perf_counter()
    with workbook.open("rb") as source:
        response = client.post(
            "/api/v1/imports",
            files={
                "file": (workbook.name, source, "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")
            },
            headers={**headers, "Idempotency-Key": f"benchmark-{uuid4()}"},
        )
    acknowledged = perf_counter() - started
    response.raise_for_status()
    if response.status_code != 202:
        raise RuntimeError(f"Expected durable upload acknowledgement, got HTTP {response.status_code}")
    job_id = response.json()["job_id"]
    discovery = None
    finished = None
    next_report = 0
    while True:
        status_response = client.get(f"/api/v1/imports/{job_id}", headers=headers)
        status_response.raise_for_status()
        result = status_response.json()
        observed = perf_counter()
        if on_status is not None:
            on_status(result["status"], started, observed)
        elapsed = observed - started
        if result["discovery_complete"] and discovery is None:
            discovery = elapsed
        if elapsed >= next_report or result["status"] in TERMINAL_JOB_STATES:
            print(
                f"{elapsed:.1f}s {result['status']}: "
                f"{result['registered_items']:,} registered, {result['succeeded_items']:,} succeeded, "
                f"{result['failed_final_items']:,} failed, {result['active_items']:,} active",
                flush=True,
            )
            next_report = elapsed + 15
        if result["status"] in TERMINAL_JOB_STATES:
            finished = elapsed
            break
        if elapsed >= args.timeout:
            break
        sleep(min(0.35 if on_status is not None else 1, args.timeout - elapsed))

    worker_stack.close()
    with workbook.open("rb") as source:
        workbook_sha256 = file_digest(source, "sha256").hexdigest()
    with engine.connect() as connection:
        measurements = {}
        for table in ("product_drafts", "source_evidence", "extracted_claims"):
            measurements[table] = connection.execute(
                sa.text(f"SELECT count(*) FROM {table} WHERE company_id = :company"),
                {"company": company},
            ).scalar_one()
        final_size = connection.execute(sa.text("SELECT pg_database_size(current_database())")).scalar_one()
    succeeded = (
        finished is not None
        and result["status"] == "ready_for_review"
        and result["expected_items"] == result["registered_items"] == result["succeeded_items"] == args.rows
        and result["failed_final_items"] == result["active_items"] == 0
        and measurements["product_drafts"] == args.rows
        and measurements["source_evidence"] == measurements["extracted_claims"] == args.rows * len(BASE_HEADERS)
    )
    return {
        "target_met_for_this_run": succeeded and finished <= 300,
        "workbook_rows": args.rows,
        "workbook_columns": list(BASE_HEADERS),
        "workbook_bytes": workbook.stat().st_size,
        "workbook_sha256": workbook_sha256,
        "worker_processes": args.workers,
        "upload_ack_seconds": round(acknowledged, 3),
        "discovery_observed_seconds": round(discovery, 3) if discovery is not None else None,
        "terminal_observed_seconds": round(finished, 3) if finished is not None else None,
        "last_poll_seconds": round(elapsed, 3),
        "processing_after_upload_seconds": round(finished - acknowledged, 3) if finished is not None else None,
        "time_limit_seconds": args.timeout,
        "completed_and_verified": succeeded,
        "job": result,
        "observed_record_counts": measurements,
        "database_bytes_before_import": size,
        "database_bytes_at_measurement": final_size,
    }


async def run_mixed_workload(args, base_url, engine, company, subjects, workbook, workers, prepared_review):
    from mixed_review import run_mixed_review

    active = asyncio.Event()
    loop = asyncio.get_running_loop()
    run_started = perf_counter()
    import_times = {}
    observations = []

    def observe_import(status, started, observed):
        import_times["import_upload_started"] = started
        if status == "running":
            if "import_first_running_observed" not in import_times:
                import_times["import_first_running_observed"] = observed
                loop.call_soon_threadsafe(active.set)
            import_times["import_last_running_observed"] = observed
        elif status in TERMINAL_JOB_STATES:
            import_times["import_terminal_observed"] = observed

    def import_workbook():
        with httpx.Client(base_url=base_url, timeout=30, trust_env=False) as client:
            return run_workbook_import(
                args, client, engine, company, subjects[0], workbook, workers, on_status=observe_import
            )

    def review_change():
        with httpx.Client(base_url=base_url, timeout=30, trust_env=False) as client:
            return run_mixed_review(client, prepared_review)

    async def run_import_and_review():
        import_task = asyncio.create_task(asyncio.to_thread(import_workbook))
        running = asyncio.create_task(active.wait())
        await asyncio.wait((import_task, running), return_when=asyncio.FIRST_COMPLETED)
        if not running.done():
            running.cancel()
            await asyncio.gather(running, return_exceptions=True)
        return await asyncio.gather(import_task, asyncio.to_thread(review_change), return_exceptions=True)

    background = None

    async def measure_background():
        nonlocal background
        background = await run_import_and_review()

    query, samples = await run_exact_search(
        base_url,
        company,
        subjects,
        args.rows,
        args.requests_per_user,
        workload=measure_background,
        observations=observations,
    )
    workbook_result, review = background
    if isinstance(workbook_result, Exception):
        raise workbook_result
    if isinstance(review, Exception):
        raise review

    first_running = import_times.get("import_first_running_observed", math.inf)
    last_running = import_times.get("import_last_running_observed", -math.inf)
    active_requests = [request for request in observations if first_running <= request[0] <= request[1] <= last_running]
    active_samples = [latency for _, _, _, latency, error in active_requests if error is None]
    active_errors = Counter(error for _, _, _, _, error in active_requests if error is not None)
    active_users = len({user for _, _, user, _, _ in active_requests})
    active_p95 = percentile(active_samples, 0.95) if active_samples else None
    review_overlap = first_running <= review["started_at"] <= review["finished_at"] <= last_running
    completed = (
        workbook_result["completed_and_verified"]
        and review["completed_and_verified"]
        and review_overlap
        and active_users == len(subjects)
        and not query["errors"]
        and not query["warmup_errors"]
    )
    times = {
        **import_times,
        "review_started": review.pop("started_at"),
        "review_finished": review.pop("finished_at"),
    }
    if observations:
        times["query_first_started"] = min(request[0] for request in observations)
        times["query_last_finished"] = max(request[1] for request in observations)
    if active_requests:
        times["overlapping_query_first_started"] = min(request[0] for request in active_requests)
        times["overlapping_query_last_finished"] = max(request[1] for request in active_requests)
    return {
        "target_met_for_this_run": bool(
            completed and workbook_result["target_met_for_this_run"] and active_p95 is not None and active_p95 <= 2000
        ),
        "completed_and_verified": completed,
        "query": query,
        "query_during_observed_running_import": {
            "distinct_authenticated_users": active_users,
            "successful_responses": len(active_samples),
            "errors": dict(active_errors),
            "p95_ms": round(active_p95, 2) if active_p95 is not None else None,
        },
        "import": workbook_result,
        "review": {**review, "entire_flow_during_observed_running_import": review_overlap},
        "timings_seconds_from_run_start": {name: round(value - run_started, 6) for name, value in times.items()},
        "workload_scope": [
            "Synthetic structured workbook and catalog, using the same synthetic tenant for import and exact lookup.",
            "The employee and owner review a seeded product in a separate synthetic tenant on the same API and database.",
            "One synchronous in-flight lookup per simulated employee, repeated while the import and review run.",
            "Overlap counts only lookups that start and finish within the observed running import window.",
            "No external network, model providers, browser, or supplier data.",
        ],
    }, samples


def parse_args():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("profile", choices=("query", "import", "mixed"))
    parser.add_argument("--label", required=True, help="Unique run name used for logs under .local/benchmarks")
    parser.add_argument("--source-root", type=Path, default=Path.cwd())
    parser.add_argument("--revision-label", required=True, help="Source revision or candidate label")
    parser.add_argument("--workbook", type=Path, help="Write a fixture if this path is new, otherwise reuse the bytes")
    parser.add_argument("--rows", type=int, default=100_000)
    parser.add_argument("--users", type=int, default=50)
    parser.add_argument("--requests-per-user", type=int, default=80, help="Fixed request count for the query profile")
    parser.add_argument("--workers", type=int, default=4)
    parser.add_argument("--timeout", type=int, default=300)
    parser.add_argument("--port", type=int, default=8011)
    args = parser.parse_args()
    if any(getattr(args, name) < 1 for name in ("rows", "users", "requests_per_user", "workers", "timeout")):
        parser.error("Counts and timeout must be positive")
    if not args.label or not args.label.isascii() or any(not (c.isalnum() or c in "-_") for c in args.label):
        parser.error("Choose a unique alphanumeric label (dashes and underscores are allowed)")
    args.database_url = os.getenv("SPECSYNC_BENCHMARK_DATABASE_URL", "")
    if not args.database_url:
        parser.error("Set SPECSYNC_BENCHMARK_DATABASE_URL to a dedicated PostgreSQL benchmark database")
    db_url = make_url(args.database_url)
    if (
        db_url.get_backend_name() != "postgresql"
        or not db_url.database
        or not re.fullmatch(r"specsync_benchmark(?:_[a-z0-9_]+)?", db_url.database)
    ):
        parser.error("Use a PostgreSQL database named specsync_benchmark or specsync_benchmark_*")
    if args.profile == "mixed" and (db_url.host not in ("127.0.0.1", "localhost", "::1") or db_url.query):
        parser.error("Use a dedicated loopback PostgreSQL database URL without query parameters for the mixed run")
    args.source_root = args.source_root.resolve()
    return args


def main():
    args = parse_args()
    output = Path(".local/benchmarks").resolve() / args.label
    output.mkdir(parents=True, exist_ok=False)
    env = runtime_env(args, output)
    engine = sa.create_engine(args.database_url, hide_parameters=True)
    try:
        postgres = verify_benchmark_database(engine)
        subprocess.run(
            [sys.executable, "-m", "alembic", "upgrade", "head"],
            cwd=args.source_root,
            env=env,
            check=True,
        )
        with engine.connect() as connection:
            schema = connection.execute(sa.text("SELECT version_num FROM alembic_version")).scalar_one()
            existing = connection.execute(sa.text("SELECT count(*) FROM companies")).scalar_one()
        if existing:
            raise RuntimeError("Use a fresh dedicated benchmark database so runs do not influence each other")

        company, first_user, subjects = seed_tenant(engine, args.users if args.profile != "import" else 1)
        if args.profile != "import":
            print(f"Seeding {args.rows:,} products, variants and verified supplier identifiers", flush=True)
            seed_catalog(engine, company, first_user, args.rows)
        if args.profile != "query":
            workbook = args.workbook.resolve() if args.workbook else output / "catalog.xlsx"
            if not workbook.exists():
                print(f"Writing a {args.rows:,}-row workbook", flush=True)
                write_workbook(workbook, args.rows)
        if args.profile == "mixed":
            from mixed_review import prepare_mixed_review

            prepared_review = prepare_mixed_review(engine)

        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as probe:
            probe.bind(("127.0.0.1", args.port))
        base_url = f"http://127.0.0.1:{args.port}"
        with ExitStack() as stack:
            api = stack.enter_context(
                local_process(
                    args,
                    env,
                    output,
                    "api.log",
                    "-m",
                    "uvicorn",
                    "specsync.main:app",
                    "--host",
                    "127.0.0.1",
                    "--port",
                    str(args.port),
                    "--log-level",
                    "warning",
                    "--no-access-log",
                )
            )
            client = stack.enter_context(httpx.Client(base_url=base_url, timeout=30, trust_env=False))
            wait_for_http(client, api)
            if args.profile != "query":
                workers = stack.enter_context(ExitStack())
                for index in range(args.workers):
                    workers.enter_context(
                        local_process(args, env, output, f"worker-{index + 1}.log", "-m", "specsync.worker")
                    )
            if args.profile == "import":
                measurements = run_workbook_import(args, client, engine, company, subjects[0], workbook, workers)
            elif args.profile == "mixed":
                measurements, samples = asyncio.run(
                    run_mixed_workload(args, base_url, engine, company, subjects, workbook, workers, prepared_review)
                )
            else:
                with engine.connect() as connection:
                    catalog_size = connection.execute(
                        sa.text("SELECT pg_database_size(current_database())")
                    ).scalar_one()
                measurements, samples = asyncio.run(
                    run_exact_search(base_url, company, subjects, args.rows, args.requests_per_user)
                )
                measurements["database_bytes_after_seed"] = catalog_size
            if args.profile != "import":
                (output / "request-latencies-ms.json").write_text(json.dumps(samples), encoding="utf-8")
        result = {
            "profile": args.profile,
            "source": args.revision_label,
            "alembic_revision": schema,
            "python": platform.python_version(),
            "platform": platform.platform(),
            "logical_cpus": os.cpu_count(),
            "http_transport": "loopback TCP, Uvicorn, one API process",
            "postgres": postgres,
            **measurements,
        }
        payload = json.dumps(result, indent=2)
        (output / "result.json").write_text(payload + "\n", encoding="utf-8")
        print(payload, flush=True)
        return 0 if result["target_met_for_this_run"] else 2
    finally:
        engine.dispose()


if __name__ == "__main__":
    sys.exit(main())
