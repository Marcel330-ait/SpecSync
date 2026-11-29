"""Owner-confirmed public research and local reply drafts for private Gmail inquiries."""

from datetime import UTC, datetime
from decimal import Decimal
from typing import Annotated, Literal
from uuid import UUID

from fastapi import APIRouter
from pydantic import Field, StringConstraints, field_validator, model_validator
from sqlalchemy import select
from sqlalchemy.orm import Session

from ..auth import Actor, CurrentActor
from ..common import ApiError, DbSession, IdempotencyKey, audit, idempotent
from ..models import AgentTask, CompanyMember
from ..schemas import Input, Name
from .business import _connection, _is_gmail_wish, _origin, _requested_quantity, _wish, gmail_pilot_directory
from .business_models import WishRequest
from .public_search import PublicSearchError, is_public_source_url, public_search_configured, search_public
from .runtime import ACTIVE_TASK_STATES

router = APIRouter(prefix="/wishes", tags=["Public sourcing"])
Mode = Literal["search", "manual"]
Money = Annotated[Decimal, Field(gt=0, max_digits=12, decimal_places=4)]
Currency = Annotated[str, StringConstraints(strip_whitespace=True, to_upper=True, pattern=r"^[A-Z]{3}$")]
BudgetFit = Literal["within_budget", "above_budget", "unconfirmed"]
Stage = Literal["awaiting_budget", "reply_pending_review"]
_RESULT_KEY = "public_sourcing"
_AGENT_TASK_KEY = "public_sourcing_agent_task_id"
_MAX_SOURCES = 8
PUBLIC_AGENT_INPUT = "_public_sourcing_agent"


class Budget(Input):
    max_unit_price: Money
    currency: Currency


class PublicSource(Input):
    title: Name
    url: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=2000)]
    description: Annotated[str, StringConstraints(strip_whitespace=True, max_length=600)] | None = None
    reference_unit_price: Money | None = None
    currency: Currency | None = None
    price_basis: Literal["listed_unit", "starting_at"] = "listed_unit"

    @field_validator("url")
    @classmethod
    def validate_url(cls, value: str) -> str:
        if not is_public_source_url(value):
            raise ValueError("Use a public HTTPS product or supplier URL.")
        return value

    @field_validator("title", "description")
    @classmethod
    def validate_text(cls, value: str | None) -> str | None:
        if value is not None and "\x00" in value:
            raise ValueError("Source text cannot contain a null character.")
        return value

    @model_validator(mode="after")
    def require_price_and_currency_together(self):
        if (self.reference_unit_price is None) != (self.currency is None):
            raise ValueError("An observed unit price requires its currency.")
        if self.price_basis == "starting_at" and self.reference_unit_price is None:
            raise ValueError("A starting price requires an amount and currency.")
        return self


class ResearchRequest(Input):
    query: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=200)]
    budget: Budget | None = None
    approximate_dollars: Money | None = None

    @model_validator(mode="after")
    def validate_budget(self):
        if self.budget is not None and self.approximate_dollars is not None:
            raise ValueError(
                "Choose a confirmed budget or an approximate amount whose currency still needs confirmation."
            )
        return self

    @field_validator("query")
    @classmethod
    def validate_query(cls, value: str) -> str:
        if not value.isprintable() or "@" in value or "://" in value:
            raise ValueError("Enter a public product term without email addresses, URLs, or line breaks.")
        return value


class ResearchInput(ResearchRequest):
    mode: Mode = "search"
    sources: list[PublicSource] = Field(default_factory=list, max_length=_MAX_SOURCES)

    @model_validator(mode="after")
    def validate_manual_sources(self):
        if self.mode == "search" and self.sources:
            raise ValueError("Enter checked source links in manual mode.")
        if len({source.url for source in self.sources}) != len(self.sources):
            raise ValueError("Source URLs must be unique within one search round.")
        return self


class ReviewedSource(PublicSource):
    price_status: BudgetFit


class AgentSearchMetadata(Input):
    model: Annotated[str, StringConstraints(min_length=1, max_length=120)]
    response_id: Annotated[str, StringConstraints(min_length=1, max_length=120)]
    web_search_calls: Annotated[int, Field(ge=1)]
    input_tokens: Annotated[int, Field(ge=0)] | None = None
    output_tokens: Annotated[int, Field(ge=0)] | None = None


class CatalogSource(Input):
    product_id: UUID
    title: str
    match: Literal["name", "style_code"]


class ResearchRound(Input):
    query: str
    budget: Budget | None
    stage: Stage
    sources: list[ReviewedSource]
    draft: str
    updated_at: datetime
    mode: Literal["search", "manual", "agent"]
    task_id: UUID | None = None
    agent_sources: list[ReviewedSource] = Field(default_factory=list, max_length=_MAX_SOURCES)
    agent_search: AgentSearchMetadata | None = None
    catalog_checked: bool = False
    catalog_sources: list[CatalogSource] = Field(default_factory=list, max_length=_MAX_SOURCES)
    web_search_state: Literal["not_needed", "completed", "unavailable"] | None = None
    approximate_dollars: Money | None = None


class ResearchView(Input):
    wish_id: UUID
    search_available: bool
    latest: ResearchRound | None
    search_preview: list[ReviewedSource] | None = None
    agent_task_id: UUID | None = None
    agent_search_available: bool
    hosted_search_available: bool = False


class PublicAgentQueued(Input):
    task_id: UUID


def _private_wish(db: Session, actor: Actor, wish_id: UUID, *, lock: bool = False) -> WishRequest:
    if gmail_pilot_directory(actor) is None:
        raise ApiError(
            404, "gmail_public_sourcing_unavailable", "Public sourcing is available in the private Gmail pilot."
        )
    wish = _wish(db, actor, wish_id, lock=lock)
    if not _is_gmail_wish(wish) or wish.origin_message_id is None:
        raise ApiError(404, "gmail_public_sourcing_unavailable", "Public sourcing requires an imported Gmail inquiry.")
    _, conversation = _origin(db, actor, wish.origin_message_id)
    connection = _connection(db, actor, conversation.connection_id, lock=False, allow_gmail=True)
    if connection.provider != "gmail" or connection.gmail_owner_id != actor.user_id:
        raise ApiError(404, "gmail_public_sourcing_unavailable", "Public sourcing requires an owned Gmail inquiry.")
    return wish


def _require_open(wish: WishRequest) -> None:
    if wish.status in {"resolved", "closed"}:
        raise ApiError(409, "wish_closed", "The inquiry is closed.")


def _search_preview(query: str) -> list[ReviewedSource]:
    if not public_search_configured():
        raise ApiError(
            409, "public_search_unconfigured", "Connect public search or record checked source links manually."
        )
    try:
        hits = search_public(query)
    except PublicSearchError as error:
        status = 422 if error.code == "public_search_invalid_query" else 503
        raise ApiError(status, error.code, str(error)) from None
    return [
        ReviewedSource(
            title=hit.title[:300],
            url=hit.url,
            description=hit.description[:600] if hit.description else None,
            price_status="unconfirmed",
        )
        for hit in hits[:_MAX_SOURCES]
    ]


def _price_status(source: PublicSource, budget: Budget | None) -> BudgetFit:
    if (
        budget is None
        or source.reference_unit_price is None
        or source.currency != budget.currency
        or source.price_basis == "starting_at"
    ):
        return "unconfirmed"
    return "within_budget" if source.reference_unit_price <= budget.max_unit_price else "above_budget"


def _reply_draft(
    budget: Budget | None,
    sources: list[ReviewedSource],
    *,
    quantity_known: bool,
    approximate_dollars: Decimal | None = None,
) -> str:
    if budget is None:
        quantity_question = "" if quantity_known else " Please also share your expected order quantity."
        if approximate_dollars is not None:
            return (
                f"Thanks for sharing an approximate target of {approximate_dollars:f} dollars. "
                f"Could you confirm the dollar currency and whether that is the price per unit?{quantity_question}"
            )
        return (
            "Thanks for your sourcing inquiry. What price range or maximum price per unit are you targeting, "
            f"and in which currency?{quantity_question} Please tell us if you need the original brand "
            "or would consider a similar style."
        )
    matches = [source for source in sources if source.price_status == "within_budget"]
    if not matches:
        return (
            "Thanks for sharing your target price. We are checking sourcing options against it. "
            "We do not have a confirmed option within that target yet. Price, minimum order quantity, "
            "availability and lead time remain subject to confirmation."
        )
    items = []
    for source in matches[:3]:
        line = f"- {' '.join(source.title.split())}: {source.currency} {source.reference_unit_price:f} per unit ({source.url})"
        if source.description:
            line += " Listing details: " + " ".join(source.description.split())
        items.append(line)
    listings = "\n".join(items)
    return (
        "We found the following public listings with listed unit prices within your target:\n"
        f"{listings}\n"
        "These are reference prices. Final price, minimum order quantity, availability and lead time need confirmation."
    )


def _view(wish: WishRequest) -> ResearchView:
    from .public_agent_search import web_agent_configured

    rounds = wish.request_details.get(_RESULT_KEY, [])
    return ResearchView(
        wish_id=wish.wish_id,
        search_available=public_search_configured(),
        latest=rounds[-1] if rounds else None,
        agent_task_id=wish.request_details.get(_AGENT_TASK_KEY),
        agent_search_available=wish.status not in {"resolved", "closed"},
        hosted_search_available=web_agent_configured(),
    )


def _active_agent_task(db: Session, actor: Actor, wish: WishRequest) -> AgentTask | None:
    task_id = wish.request_details.get(_AGENT_TASK_KEY)
    if not task_id:
        return None
    return db.scalar(
        select(AgentTask).where(
            AgentTask.company_id == actor.company_id,
            AgentTask.requested_by == actor.user_id,
            AgentTask.task_id == UUID(task_id),
            AgentTask.status.in_(ACTIVE_TASK_STATES),
        )
    )


def _ensure_agent_idle(db: Session, actor: Actor, wish: WishRequest) -> None:
    if _active_agent_task(db, actor, wish):
        raise ApiError(409, "public_agent_search_active", "An Agent search is already active for this inquiry.")


def _record_round(db: Session, actor: Actor, wish: WishRequest, current: ResearchRound) -> None:
    prior_rounds = wish.request_details.get(_RESULT_KEY, [])
    wish.request_details = {**wish.request_details, _RESULT_KEY: [*prior_rounds[-4:], current.model_dump(mode="json")]}
    wish.updated_at = current.updated_at
    audit(
        db,
        actor,
        "gmail_public_sourcing.review_draft_created",
        "wish_request",
        wish.wish_id,
        after={
            "mode": current.mode,
            "stage": current.stage,
            "source_count": len(current.sources),
            "agent_source_count": len(current.agent_sources),
            "catalog_source_count": len(current.catalog_sources),
        },
    )


@router.get("/{wish_id}/public-sourcing", response_model=ResearchView)
def read_public_sourcing(wish_id: UUID, db: DbSession, actor: CurrentActor):
    return _view(_private_wish(db, actor, wish_id))


@router.post("/{wish_id}/public-sourcing/agent", response_model=PublicAgentQueued, status_code=202)
def queue_public_sourcing_agent(
    wish_id: UUID, body: ResearchRequest, db: DbSession, actor: CurrentActor, key: IdempotencyKey
):
    _require_open(_private_wish(db, actor, wish_id))
    request = body.model_dump(
        mode="json", exclude={"approximate_dollars"} if body.approximate_dollars is None else set()
    )

    def enqueue() -> dict:
        return {"task_id": _enqueue_agent(db, actor, wish_id, body)}

    result = idempotent(db, actor, "gmail_public_sourcing.enqueue_agent", key, {"wish_id": wish_id, **request}, enqueue)
    db.commit()
    return result


def _enqueue_agent(
    db: Session, actor: Actor, wish_id: UUID, body: ResearchRequest, *, automatic: bool = False
) -> UUID | None:
    from .api import TaskCreate, _insert_task

    wish = _private_wish(db, actor, wish_id, lock=True)
    if automatic and (wish.status in {"resolved", "closed"} or wish.request_details.get(_AGENT_TASK_KEY)):
        return None
    _require_open(wish)
    request = body.model_dump(
        mode="json", exclude={"approximate_dollars"} if body.approximate_dollars is None else set()
    )
    active = _active_agent_task(db, actor, wish)
    if active:
        if active.input_payload.get(PUBLIC_AGENT_INPUT) == request:
            return active.task_id
        raise ApiError(409, "public_agent_search_active", "An Agent search is already active for this inquiry.")
    task = _insert_task(
        db,
        actor,
        TaskCreate(
            kind="sourcing",
            goal="Check the product catalog, research public options if needed, and draft a reply for review.",
            input={"message_id": str(wish.origin_message_id)},
        ),
        "langgraph",
        result={"wish_id": str(wish.wish_id)},
        allow_gmail=True,
    )
    task.input_payload = {**task.input_payload, PUBLIC_AGENT_INPUT: request}
    task.max_model_calls = 2
    wish.request_details = {**wish.request_details, _AGENT_TASK_KEY: str(task.task_id)}
    db.flush()
    return task.task_id


@router.post("/{wish_id}/public-sourcing", response_model=ResearchView)
def run_public_sourcing(wish_id: UUID, body: ResearchInput, db: DbSession, actor: CurrentActor, key: IdempotencyKey):
    scope = _private_wish(db, actor, wish_id)
    _require_open(scope)
    preview = None

    def research() -> dict:
        nonlocal preview
        _ensure_agent_idle(db, actor, scope)
        if body.mode == "search":
            preview = _search_preview(body.query)
        membership = db.scalar(
            select(CompanyMember)
            .where(CompanyMember.company_id == actor.company_id, CompanyMember.user_id == actor.user_id)
            .with_for_update(read=True)
            .execution_options(populate_existing=True)
        )
        if membership is None or membership.status != "active" or membership.role != "owner":
            raise ApiError(
                403, "gmail_public_sourcing_owner_required", "The private Gmail operator is no longer active."
            )
        wish = _private_wish(db, actor, wish_id, lock=True)
        _require_open(wish)
        _ensure_agent_idle(db, actor, wish)
        prior_rounds = wish.request_details.get(_RESULT_KEY, [])
        reviewed = [
            ReviewedSource(**source.model_dump(), price_status=_price_status(source, body.budget))
            for source in body.sources
        ]
        reuse_saved_sources = body.mode == "search" or "sources" not in body.model_fields_set
        prior = (
            ResearchRound.model_validate(prior_rounds[-1])
            if prior_rounds and prior_rounds[-1]["query"] == body.query
            else None
        )
        if reuse_saved_sources and prior:
            reviewed = [
                source.model_copy(update={"price_status": _price_status(source, body.budget)})
                for source in prior.sources
            ]
        now = datetime.now(UTC)
        current = ResearchRound(
            query=body.query,
            budget=body.budget,
            stage="reply_pending_review" if body.budget else "awaiting_budget",
            sources=reviewed,
            draft=_reply_draft(
                body.budget,
                reviewed,
                quantity_known=_requested_quantity(wish.description) is not None,
                approximate_dollars=body.approximate_dollars,
            ),
            updated_at=now,
            mode=body.mode,
            task_id=prior.task_id if prior else None,
            agent_sources=prior.agent_sources if prior else [],
            agent_search=prior.agent_search if prior else None,
            catalog_checked=prior.catalog_checked if prior else False,
            catalog_sources=prior.catalog_sources if prior else [],
            web_search_state=prior.web_search_state if prior else None,
            approximate_dollars=body.approximate_dollars,
        )
        _record_round(db, actor, wish, current)
        return _view(wish).model_dump(mode="json")

    payload = {"wish_id": wish_id, **body.model_dump(exclude_unset=True)}
    result = idempotent(db, actor, "gmail_public_sourcing.research", key, payload, research)
    db.commit()
    if preview is not None:
        # The search index license allows returning hits for review. Keep them outside the saved research and retry receipt.
        return {**result, "search_preview": preview}
    return result
