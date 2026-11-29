import json
from collections.abc import Callable
from dataclasses import dataclass, field
from threading import Lock
from time import monotonic
from typing import TYPE_CHECKING, Any, Literal, Protocol
from uuid import UUID, uuid4

from pydantic import BaseModel, ValidationError

from .workshop_events import EventOrigin, WorkshopObservation

if TYPE_CHECKING:
    from sqlalchemy.orm import Session

    from ..auth import Actor
    from ..models import AgentTask
    from ..storage import LocalObjectStore


class AgentFault(Exception):
    """A bounded, public-safe category for a failed agent operation."""

    def __init__(self, code: str, *, retryable: bool = False):
        super().__init__(code)
        self.code = code
        self.retryable = retryable


class ModelOutputFault(AgentFault):
    """Invalid output with usage already reported by the provider."""

    def __init__(self, input_tokens: int, output_tokens: int, cost_micros: int):
        super().__init__("model_output_invalid")
        self.usage = {"input_tokens": input_tokens, "output_tokens": output_tokens, "cost_micros": cost_micros}


@dataclass(frozen=True)
class StepResult:
    status: Literal["queued", "waiting_for_review", "waiting_for_input", "succeeded", "failed"]
    next_step: str | None = None
    data: dict[str, Any] = field(default_factory=dict)
    delay_seconds: int = 0
    error_code: str | None = None


@dataclass(frozen=True)
class ModelImage:
    content: bytes
    content_type: Literal["image/png", "image/jpeg"]


@dataclass(frozen=True)
class ModelReply:
    value: dict[str, Any]
    input_tokens: int | None = 0
    output_tokens: int | None = 0
    cost_micros: int | None = 0


class ModelProvider(Protocol):
    name: str
    model: str

    def estimate(self, payload: dict, schema: type[BaseModel], image: ModelImage | None) -> tuple[int, int]: ...

    def generate(
        self, operation: str, payload: dict, schema: type[BaseModel], image: ModelImage | None
    ) -> ModelReply: ...


NETWORK_ERRORS = frozenset({"model_timeout", "model_transport", "model_rate_limited"})


class ModelNetworkHealth:
    """Prefer an available provider while a recent network failure cools down."""

    def __init__(self, cooldown_seconds: float = 60):
        self.cooldown_seconds = cooldown_seconds
        self._retry_at: dict[tuple[str, str, str], float] = {}
        self._lock = Lock()

    @staticmethod
    def _key(provider: ModelProvider) -> tuple[str, str, str]:
        return provider.name, provider.model, getattr(provider, "endpoint", "")

    @staticmethod
    def _could_switch(error: AgentFault) -> bool:
        return error.retryable and error.code in NETWORK_ERRORS

    def call[T](self, primary: ModelProvider, fallback: ModelProvider, request: Callable[[ModelProvider], T]) -> T:
        primary_key, fallback_key = self._key(primary), self._key(fallback)
        with self._lock:
            now = monotonic()
            primary_unavailable = self._retry_at.get(primary_key, 0) > now
            fallback_available = self._retry_at.get(fallback_key, 0) <= now
        first, second = (fallback, primary) if primary_unavailable and fallback_available else (primary, fallback)

        try:
            return self._request(first, request)
        except AgentFault as error:
            if not self._could_switch(error):
                raise
        return self._request(second, request)

    def _request[T](self, provider: ModelProvider, request: Callable[[ModelProvider], T]) -> T:
        key = self._key(provider)
        try:
            result = request(provider)
        except AgentFault as error:
            if self._could_switch(error):
                with self._lock:
                    self._retry_at[key] = monotonic() + self.cooldown_seconds
            raise
        with self._lock:
            self._retry_at.pop(key, None)
        return result


@dataclass(frozen=True)
class Tool:
    name: str
    roles: frozenset[str]
    input_model: type[BaseModel]
    output_model: type[BaseModel]
    handler: Callable[["AgentContext", Any], object]
    owner_only: bool = False


@dataclass
class AgentContext:
    db: "Session"
    storage: "LocalObjectStore"
    actor: "Actor"
    task: "AgentTask"
    role: str
    provider: ModelProvider | None
    reserve: Callable[[Literal["model", "tool"], int, int], None]
    traces: list[dict[str, Any]]
    fallback_provider: ModelProvider | None = None
    model_health: ModelNetworkHealth | None = None
    observe: Callable[[WorkshopObservation], None] | None = None
    event_origin: EventOrigin = "baseline"
    event_step: str | None = None

    def report(
        self,
        event_type: str,
        status: str,
        *,
        operation_id: UUID | None = None,
        tool_name: str | None = None,
        error_code: str | None = None,
        target_role: str | None = None,
    ) -> None:
        if self.observe is not None:
            self.observe(
                WorkshopObservation(
                    event_type,
                    status,
                    origin=self.event_origin,
                    role=self.role,
                    target_role=target_role,
                    step=self.event_step or self.task.current_step,
                    tool_name=tool_name,
                    error_code=error_code,
                    operation_id=operation_id,
                )
            )

    def tool(self, spec: Tool, args: dict) -> BaseModel:
        from ..common import ApiError
        from .workflows import registered_tools

        start = monotonic()
        trace = {"kind": "tool", "role": self.role, "name": spec.name, "status": "succeeded"}
        operation_id = None
        try:
            if (
                registered_tools().get(spec.name) is not spec
                or self.role not in spec.roles
                or (spec.owner_only and self.actor.role != "owner")
            ):
                raise AgentFault("tool_forbidden")
            request = spec.input_model.model_validate(args)
            self.reserve("tool", 0, 0)
            operation_id = uuid4()
            self.report("tool.started", "running", operation_id=operation_id, tool_name=spec.name)
            return spec.output_model.model_validate(spec.handler(self, request))
        except ValidationError:
            trace.update(status="failed", error_code="tool_contract_invalid")
            raise AgentFault("tool_contract_invalid") from None
        except ApiError as error:
            trace.update(status="failed", error_code=error.code)
            raise AgentFault(error.code, retryable=error.status in (429, 503)) from None
        except AgentFault as error:
            trace.update(status="failed", error_code=error.code)
            raise
        except Exception:
            trace.update(status="failed", error_code="tool_execution_failed")
            raise
        finally:
            trace["latency_ms"] = round((monotonic() - start) * 1000)
            if operation_id is not None and self.event_origin == "baseline" and trace["status"] == "succeeded":
                # Domain tools may be rolled back in the later fenced checkpoint.
                trace["_workshop_tool_id"] = operation_id
            self.traces.append(trace)
            if operation_id is not None and "_workshop_tool_id" not in trace:
                self.report(
                    "tool.completed" if trace["status"] == "succeeded" else "tool.failed",
                    trace["status"],
                    operation_id=operation_id,
                    tool_name=spec.name,
                    error_code=trace.get("error_code"),
                )

    def infer[T: BaseModel](
        self, operation: str, payload: dict, schema: type[T], *, image: ModelImage | None = None
    ) -> T:
        provider = self.provider
        if provider is None:
            raise AgentFault("model_unavailable")
        if image is None and self.fallback_provider is not None and self.model_health is not None:
            return self.model_health.call(
                provider,
                self.fallback_provider,
                lambda candidate: self._infer_once(candidate, operation, payload, schema, image),
            )
        return self._infer_once(provider, operation, payload, schema, image)

    def _infer_once[T: BaseModel](
        self, provider: ModelProvider, operation: str, payload: dict, schema: type[T], image: ModelImage | None
    ) -> T:
        start = monotonic()
        trace = {
            "kind": "model",
            "role": self.role,
            "name": operation,
            "status": "succeeded",
            "provider": provider.name,
            "model": provider.model,
            "provider_attempted": False,
        }
        operation_id = None
        try:
            token_budget, cost_budget = provider.estimate(payload, schema, image)
            self.reserve("model", token_budget, cost_budget)
            operation_id = uuid4()
            self.report("model.started", "running", operation_id=operation_id, tool_name=operation)
            trace["provider_attempted"] = True
            reply = provider.generate(operation, payload, schema, image)
            trace.update(
                input_tokens=reply.input_tokens, output_tokens=reply.output_tokens, cost_micros=reply.cost_micros
            )
            return schema.model_validate_json(json.dumps(reply.value, allow_nan=False))
        except (ValueError, TypeError):
            trace.update(status="failed", error_code="model_output_invalid")
            raise AgentFault("model_output_invalid") from None
        except ModelOutputFault as error:
            trace.update(status="failed", error_code=error.code, **error.usage)
            raise
        except AgentFault as error:
            trace.update(status="failed", error_code=error.code)
            raise
        except Exception:
            trace.update(status="failed", error_code="model_execution_failed")
            raise
        finally:
            trace["latency_ms"] = round((monotonic() - start) * 1000)
            self.traces.append(trace)
            if operation_id is not None:
                self.report(
                    "model.completed" if trace["status"] == "succeeded" else "model.failed",
                    trace["status"],
                    operation_id=operation_id,
                    tool_name=operation,
                    error_code=trace.get("error_code"),
                )
