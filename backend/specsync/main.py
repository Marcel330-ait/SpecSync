import logging
from contextlib import asynccontextmanager
from time import perf_counter
from uuid import uuid4

from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from sqlalchemy import text
from sqlalchemy.exc import IntegrityError, OperationalError

from . import (
    catalog,
    dashboard,
    disposition,
    ingestion,
    matching,
    members,
    review,
    source_preview,
    web_auth,
    xlsx_images,
)
from .agents import api as agent_api
from .agents import business, gmail_api, public_sourcing, usage_api, workshop_api
from .common import ApiError, DbSession, trace_id
from .config import settings
from .db import create_db_engine, session_factory
from .schemas import ApiErrorBody

logger = logging.getLogger("uvicorn.error")


def error_response(request: Request, status: int, code: str, message: str, details=None) -> JSONResponse:
    body = {"code": code, "message": message, "trace_id": request.state.trace_id}
    if details is not None:
        body["details"] = details
    headers = {"WWW-Authenticate": "Bearer"} if status == 401 else None
    return JSONResponse(body, status_code=status, headers=headers)


def create_app(factory=None) -> FastAPI:
    @asynccontextmanager
    async def lifespan(app: FastAPI):
        _ = settings.jwt_secret
        engine = None
        if factory is None:
            engine = create_db_engine()
        try:
            app.state.session_factory = factory if factory is not None else session_factory(engine)
            yield
        finally:
            if engine is not None:
                engine.dispose()

    app = FastAPI(title="SpecSync", version="0.1.0", lifespan=lifespan)

    @app.middleware("http")
    async def trace_request(request: Request, call_next):
        request.state.trace_id = uuid4().hex
        token = trace_id.set(request.state.trace_id)
        started = perf_counter()
        try:
            response = await call_next(request)
            response.headers["X-Trace-Id"] = request.state.trace_id
            logger.info(
                '{"event_type":"http_request","trace_id":"%s","company_id":%s,"status":%d,"duration_ms":%.1f}',
                request.state.trace_id,
                getattr(request.state, "company_for_log", "null"),
                response.status_code,
                (perf_counter() - started) * 1000,
            )
            return response
        finally:
            trace_id.reset(token)

    @app.exception_handler(ApiError)
    async def handle_api_error(request: Request, exc: ApiError):
        return error_response(request, exc.status, exc.code, exc.message, exc.details)

    @app.exception_handler(RequestValidationError)
    async def handle_validation_error(request: Request, exc: RequestValidationError):
        details = {"issues": [{"location": list(error["loc"]), "type": error["type"]} for error in exc.errors()]}
        return error_response(request, 422, "invalid_request", "The request is invalid", details)

    @app.exception_handler(IntegrityError)
    async def handle_integrity_error(request: Request, exc: IntegrityError):
        if getattr(exc.orig, "sqlstate", None) == "23505":
            return error_response(request, 409, "unique_constraint", "The operation conflicts with existing data")
        return error_response(request, 422, "constraint_violation", "The operation violates a data constraint")

    @app.exception_handler(OperationalError)
    async def handle_database_error(request: Request, _exc: OperationalError):
        return error_response(request, 503, "database_unavailable", "Database work could not be completed")

    @app.get("/healthz", include_in_schema=False)
    def health(db: DbSession):
        db.execute(text("SELECT 1"))
        return {"status": "ok"}

    errors = {code: {"model": ApiErrorBody} for code in (401, 403, 404, 409, 422, 429, 503)}
    for router in (
        agent_api.router,
        usage_api.router,
        workshop_api.router,
        business.router,
        gmail_api.router,
        public_sourcing.router,
        catalog.router,
        dashboard.router,
        ingestion.router,
        source_preview.router,
        xlsx_images.router,
        review.router,
        disposition.router,
        matching.router,
        web_auth.router,
        members.router,
    ):
        app.include_router(router, prefix="/api/v1", responses=errors)
    return app


app = create_app()
