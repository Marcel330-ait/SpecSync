"""Verify catalog review and publication while the mixed benchmark runs an import."""

from dataclasses import dataclass
from time import perf_counter
from typing import TYPE_CHECKING

from specsync.db import session_factory

if TYPE_CHECKING:
    from httpx import Client
    from langgraph_comparison import Tenant
    from sqlalchemy.engine import Engine


@dataclass(frozen=True)
class PreparedMixedReview:
    tenant: "Tenant"
    product_id: str


def prepare_mixed_review(engine: "Engine") -> PreparedMixedReview:
    from langgraph_comparison import seed_actor_pair, seed_variant_fixture

    factory = session_factory(engine)
    tenant = seed_actor_pair(factory, engine)
    product_id, _ = seed_variant_fixture(factory, tenant, "SPECSYNC-MIXED-REVIEW")
    return PreparedMixedReview(tenant, product_id)


def run_mixed_review(client: "Client", prepared: PreparedMixedReview) -> dict:
    from langgraph_comparison import api, verify

    employee = prepared.tenant.employee_headers
    owner = prepared.tenant.owner_headers
    product_path = f"/products/{prepared.product_id}"
    description = "Synthetic catalog description verified by the mixed workload review."

    started_at = perf_counter()
    before = api(client, employee, product_path)
    previous_versions = api(client, employee, f"{product_path}/versions")
    verify(before["description"] != description, "The synthetic change has already been published")

    proposal_started_at = perf_counter()
    proposal = api(
        client,
        employee,
        "/changesets",
        body={
            "change_kind": "update_product",
            "product_id": prepared.product_id,
            "expected_product_revision": before["revision"],
            "operations": [{"field_path": "description", "new_value": description}],
        },
        status=201,
    )
    proposal_ms = elapsed_ms(proposal_started_at)
    change_id = proposal["change_set_id"]
    change_path = f"/changesets/{change_id}"
    verify(proposal["status"] == "proposed", "The employee change did not enter review")

    api(client, employee, f"{change_path}/approve", body={}, status=403)
    api(client, owner, f"{change_path}/publish", body={}, status=409)
    verify(api(client, employee, product_path) == before, "The catalog changed before approval")

    approval_started_at = perf_counter()
    approved = api(client, owner, f"{change_path}/approve", body={})
    approve_ms = elapsed_ms(approval_started_at)
    verify(approved["status"] == "approved", "The owner change was not approved")
    verify(api(client, employee, product_path) == before, "Approval changed the catalog before publication")

    publication_started_at = perf_counter()
    published = api(client, owner, f"{change_path}/publish", body={})
    publish_ms = elapsed_ms(publication_started_at)
    next_revision = before["revision"] + 1
    verify(
        published["change_set_id"] == change_id
        and published["product_id"] == prepared.product_id
        and published["new_product_revision"] == next_revision,
        "Publication returned an unexpected change, product, or revision",
    )
    verify(api(client, employee, change_path)["status"] == "published", "Publication status was not persisted")
    expected = {**before, "description": description, "revision": next_revision}
    verify(api(client, employee, product_path) == expected, "The catalog read-back differs from the approved change")

    versions = api(client, employee, f"{product_path}/versions")
    verify(
        len(versions) == len(previous_versions) + 1
        and versions[0]["revision"] == next_revision
        and versions[0]["change_set_id"] == change_id
        and versions[0]["snapshot"] == expected
        and versions[1:] == previous_versions,
        "The version history does not contain exactly the published catalog revision",
    )
    finished_at = perf_counter()

    return {
        "completed_and_verified": True,
        "started_at": started_at,
        "finished_at": finished_at,
        "elapsed_ms": round((finished_at - started_at) * 1000, 2),
        "proposal_ms": proposal_ms,
        "approve_ms": approve_ms,
        "publish_ms": publish_ms,
        "employee_approval_http": 403,
        "unapproved_publish_http": 409,
        "product_id": prepared.product_id,
        "change_set_id": change_id,
        "previous_product_revision": before["revision"],
        "published_product_revision": next_revision,
    }


def elapsed_ms(started_at: float) -> float:
    return round((perf_counter() - started_at) * 1000, 2)
