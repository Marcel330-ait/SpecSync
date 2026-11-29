"""Fixed workflow transitions with typed handoffs between specialist roles."""

from typing import Annotated
from uuid import UUID

from pydantic import Field, ValidationError
from sqlalchemy import select
from sqlalchemy.orm import Session

from ..auth import Actor
from ..common import ApiError
from ..ingestion import _job_for_tenant, _source_for_tenant
from ..models import ImportJob
from ..schemas import Input
from .contracts import AgentContext, AgentFault, StepResult, Tool
from .core_tools import (
    CORE_TOOLS,
    DOCUMENT_REVIEW,
    DRAFT_CANDIDATES,
    LOCATE_EDIT,
    MODEL_DOCUMENT,
    PROPOSE_DRAFT,
    PROPOSE_RENAME,
    READ_CHANGE_STATUS,
    VISION_TYPES,
    EditIntent,
    PrepareDraft,
)
from .doctor import DIAGNOSE, DiagnosisInput, run_doctor, validate_doctor_task

AGENT_ROLES = {
    "orchestrator": "Orchestrator",
    "document": "Document Intelligence",
    "catalog": "Catalog Intelligence",
    "change": "Change Management",
    "sourcing": "Sourcing",
    "communication": "Communication",
    "doctor": "Doctor",
}
STEP_ROLES = {
    "plan": "orchestrator",
    "langgraph_product": "orchestrator",
    "langgraph_sourcing": "orchestrator",
    "document": "document",
    "catalog": "catalog",
    "change": "change",
    "check_change": "change",
    "communication": "communication",
    "sourcing": "sourcing",
    "supplier_followup": "sourcing",
    "customer_reply": "communication",
    "doctor": "doctor",
}


class IngestionTask(Input):
    import_job_id: UUID | None = None
    draft_id: UUID | None = None
    model_assist: bool = False
    model_page: Annotated[int, Field(ge=1, le=100)] = 1


class EditTask(Input):
    product_id: UUID | None = None
    variant_id: UUID | None = None
    supplier_id: UUID | None = None
    import_job_id: UUID | None = None
    draft_id: UUID | None = None


class EditSelection(Input):
    product_id: UUID
    variant_id: UUID | None = None


def role_for_step(step: str | None) -> str:
    return STEP_ROLES.get(step or "plan", "orchestrator")


def registered_tools() -> dict[str, Tool]:
    from .business import BUSINESS_TOOLS
    from .product_graph import PRODUCT_LOOKUP
    from .public_sourcing_graph import PRIVATE_CATALOG_SEARCH, PUBLIC_WEB_SEARCH
    from .sourcing_tools import SOURCING_TOOLS

    tools = (
        *CORE_TOOLS,
        DIAGNOSE,
        PRODUCT_LOOKUP,
        *BUSINESS_TOOLS,
        *SOURCING_TOOLS,
        PRIVATE_CATALOG_SEARCH,
        PUBLIC_WEB_SEARCH,
    )
    return {tool.name: tool for tool in tools}


def validate_task(
    db: Session, actor: Actor, kind: str, input: dict, source_file_ids: list[UUID], *, allow_gmail: bool = False
) -> dict:
    try:
        if kind == "product_ingestion":
            data = IngestionTask.model_validate(input)
            if len(source_file_ids) > 1:
                raise ApiError(422, "agent_source_limit", "Choose one import original per task")
            job = _job_for_tenant(db, actor.company_id, data.import_job_id) if data.import_job_id else None
            if job is None and source_file_ids:
                job = db.scalar(
                    select(ImportJob)
                    .where(ImportJob.company_id == actor.company_id, ImportJob.file_id == source_file_ids[0])
                    .order_by(ImportJob.created_at.desc(), ImportJob.job_id)
                    .limit(1)
                )
            if job is None:
                raise ApiError(422, "agent_import_required", "Upload an original or select an existing import")
            if source_file_ids and job.file_id not in source_file_ids:
                raise ApiError(422, "agent_source_mismatch", "The original does not belong to this import")
            if (
                data.model_assist
                and _source_for_tenant(db, actor.company_id, job.file_id).content_type not in VISION_TYPES
            ):
                raise ApiError(
                    422, "model_source_format_unsupported", "Model assistance applies to PDF and image pages"
                )
            return {**data.model_dump(mode="json"), "import_job_id": str(job.job_id)}
        if kind == "sourcing":
            from .business import validate_business_task

            return validate_business_task(db, actor, input, source_file_ids, allow_gmail=allow_gmail)
        if kind == "catalog_edit":
            data = EditTask.model_validate(input)
            if data.variant_id and not data.product_id:
                raise ApiError(422, "agent_product_required", "Choose a product when selecting a variant")
            if data.draft_id and not data.import_job_id:
                raise ApiError(422, "agent_import_required", "Select the source job when choosing a draft")
            job = _job_for_tenant(db, actor.company_id, data.import_job_id) if data.import_job_id else None
            if source_file_ids and (job is None or source_file_ids != [job.file_id]):
                raise ApiError(422, "agent_source_mismatch", "The original does not belong to this import")
        else:
            if source_file_ids:
                raise ApiError(422, "agent_source_not_applicable", "This workflow does not take original files")
            data = DiagnosisInput.model_validate(input)
            validate_doctor_task(db, actor, data)
        return data.model_dump(mode="json")
    except ValidationError as error:
        raise ApiError(422, "invalid_agent_input", "The inputs for this workflow are invalid") from error


def _plan(ctx: AgentContext) -> StepResult:
    kind = ctx.task.task_kind
    if kind == "catalog_edit":
        intent = ctx.infer("interpret_catalog_edit", {"goal": ctx.task.task_goal}, EditIntent)
        if intent.operation == "unsupported" or not intent.target or not intent.new_name:
            return StepResult("failed", error_code="edit_intent_unsupported")
        if ctx.task.input_payload.get("variant_id") and intent.operation != "rename_variant":
            return StepResult("failed", error_code="edit_variant_intent_required")
        goal = " ".join(ctx.task.task_goal.casefold().split())
        if any(" ".join(value.casefold().split()) not in goal for value in (intent.target, intent.new_name)):
            return StepResult("failed", error_code="edit_values_not_in_request")
        return StepResult("queued", "catalog", {"edit_intent": intent.model_dump(mode="json")})
    next_step = {"product_ingestion": "document", "sourcing": "communication", "diagnose": "doctor"}.get(kind)
    if next_step is None:
        raise AgentFault("agent_workflow_unsupported")
    data = (
        {"original_import_job_id": ctx.task.input_payload["import_job_id"]}
        if (kind == "product_ingestion" and ctx.task.input_payload.get("model_assist"))
        else {}
    )
    return StepResult("queued", next_step, data)


def _ingestion(ctx: AgentContext, result: dict) -> StepResult:
    inputs = ctx.task.input_payload
    original_job = inputs["import_job_id"]
    model_job = result.get("model_review_job_id")
    job_id = model_job or original_job
    draft_id = None if model_job else inputs.get("draft_id")
    scope = {"import_job_id": job_id, "draft_id": draft_id}
    if ctx.task.current_step == "document":
        document = ctx.tool(DOCUMENT_REVIEW, scope)
        if document.status in ("pending", "running"):
            return StepResult("queued", "document", delay_seconds=5)
        if inputs.get("model_assist") and not result.get("model_outcome"):
            try:
                model = ctx.tool(MODEL_DOCUMENT, {"import_job_id": original_job, "page": inputs["model_page"]})
            except AgentFault as error:
                if error.retryable or error.code not in {
                    "model_unavailable",
                    "model_provider_rejected",
                    "model_output_invalid",
                }:
                    raise
                outcome = {"model_outcome": error.code}
                if document.summary is None:
                    return StepResult("failed", data={**outcome, "import_job_id": original_job}, error_code=error.code)
                return StepResult("queued", "document", outcome)
            return StepResult("queued", "document", model.model_dump(mode="json"))
        if document.summary is None:
            return StepResult("failed", data={"import_job_id": job_id}, error_code="import_not_reviewable")
        return StepResult("queued", "catalog", document.model_dump(mode="json", exclude={"status"}))
    if ctx.task.current_step == "catalog":
        candidates = ctx.tool(DRAFT_CANDIDATES, scope)
        return StepResult("queued", "change", {"draft_candidates": candidates.results})
    confirmation = ctx.task.resume_payload or {}
    if not confirmation:
        return StepResult("waiting_for_review", "change", {"review_required": True})
    try:
        request = PrepareDraft.model_validate({**confirmation, "import_job_id": job_id})
    except ValidationError:
        return StepResult("waiting_for_review", "change", error_code="draft_selection_invalid")
    if draft_id and str(request.draft_id) != draft_id:
        return StepResult("waiting_for_review", "change", error_code="draft_outside_task_scope")
    try:
        proposal = ctx.tool(PROPOSE_DRAFT, request.model_dump(mode="json"))
    except AgentFault as error:
        if error.retryable:
            raise
        return StepResult("waiting_for_review", "change", error_code=error.code)
    return StepResult("waiting_for_review", "check_change", proposal.model_dump(mode="json"))


def _edit(ctx: AgentContext, result: dict) -> StepResult:
    intent = result["edit_intent"]
    if ctx.task.current_step == "catalog":
        scope = {key: ctx.task.input_payload.get(key) for key in ("product_id", "variant_id", "supplier_id")}
        target = {key: intent.get(key) for key in ("target", "color", "material")}
        target["scope"] = "variant" if intent["operation"] == "rename_variant" else "product"
        matches = ctx.tool(LOCATE_EDIT, {**target, **scope})
        data = matches.model_dump(mode="json")
        if not matches.candidates:
            return StepResult("failed", data=data, error_code="edit_target_not_found")
        return StepResult("queued", "change", data)
    candidates = result.get("candidates", [])
    if len(candidates) == 1 and not result.get("truncated"):
        selected = candidates[0]
    else:
        try:
            selection = EditSelection.model_validate(ctx.task.resume_payload or {}).model_dump(mode="json")
        except ValidationError:
            return StepResult("waiting_for_review", "change", {"selection_required": True})
        selected = next(
            (
                item
                for item in candidates
                if item["product_id"] == selection["product_id"] and item.get("variant_id") == selection["variant_id"]
            ),
            None,
        )
        if selected is None:
            return StepResult(
                "waiting_for_review", "change", {"selection_required": True}, error_code="edit_target_not_selected"
            )
    proposal = ctx.tool(PROPOSE_RENAME, {"candidate": selected, "new_name": intent["new_name"]})
    return StepResult(
        "waiting_for_review", "check_change", {**proposal.model_dump(mode="json"), "selection_required": False}
    )


def run_step(ctx: AgentContext) -> StepResult:
    step = ctx.task.current_step
    if ctx.task.input_payload.get("_execution_engine") == "langgraph":
        if ctx.task.task_kind == "catalog_edit":
            from .product_graph import run_product_graph

            return run_product_graph(ctx)
        if ctx.task.task_kind == "sourcing":
            from .public_sourcing import PUBLIC_AGENT_INPUT
            from .sourcing_graph import run_sourcing_graph

            if PUBLIC_AGENT_INPUT in ctx.task.input_payload:
                from .public_sourcing_graph import run_public_sourcing_graph

                return run_public_sourcing_graph(ctx)
            return run_sourcing_graph(ctx)
        raise AgentFault("agent_workflow_unsupported")
    if step in (None, "plan"):
        return _plan(ctx)
    result = ctx.task.result_payload or {}
    if step == "check_change" and ctx.task.task_kind in ("catalog_edit", "product_ingestion"):
        change = ctx.tool(READ_CHANGE_STATUS, {"change_set_id": result["change_set_id"]})
        data = {"change_status": change.status}
        if change.status in ("published", "rejected", "conflicted"):
            return StepResult("succeeded", data=data)
        return StepResult("waiting_for_review", "check_change", data)
    if ctx.task.task_kind == "product_ingestion" and step in ("document", "catalog", "change"):
        return _ingestion(ctx, result)
    if ctx.task.task_kind == "catalog_edit" and step in ("catalog", "change"):
        return _edit(ctx, result)
    if ctx.task.task_kind == "sourcing" and step in (
        "communication",
        "sourcing",
        "supplier_followup",
        "customer_reply",
    ):
        from .business import run_business_step

        return run_business_step(ctx)
    if ctx.task.task_kind == "diagnose" and step == "doctor":
        return run_doctor(ctx)
    raise AgentFault("agent_step_invalid")
