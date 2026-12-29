import sys
import time
from contextlib import asynccontextmanager

import structlog
import uvicorn
from fastapi import Depends, FastAPI, Request, Response
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse
from slowapi import _rate_limit_exceeded_handler
from slowapi.errors import RateLimitExceeded
from sqlalchemy.exc import IntegrityError, OperationalError
from starlette.middleware.base import BaseHTTPMiddleware

from app.database.dry_run import DryRunMiddleware
from app.database.idempotency import IdempotentReplay, replay_handler
from app.database.migrate import MigrationError, check_at_head, upgrade_database
from app.database.unit_of_work import unit_of_work
from app.logging_config import configure_logging
from app.maintenance import MaintenanceGateMiddleware
from app.rate_limit import limiter
from app.repositories.settings import settings

configure_logging(
    log_level=settings.LOG_LEVEL,
    json_logs=settings.LOG_FORMAT == "json",
)

logger = structlog.get_logger()

from app.routers.account_router import account_router
from app.routers.audit_router import audit_router
from app.routers.budget_router import budget_router
from app.routers.fund_flow_router import fund_flow_router
from app.routers.category_router import category_router
from app.routers.insights_router import insights_router
from app.routers.integrity_router import integrity_router
from app.routers.ledger_router import ledger_router
from app.routers.mutual_funds_router import mutual_funds_router
from app.routers.net_worth_router import net_worth_router
from app.routers.physical_assets_router import physical_assets_router
from app.routers.report_router import report_router
from app.routers.resolve_router import resolve_router
from app.routers.search_router import search_router
from app.routers.system_router import system_router
from app.routers.tag_router import tag_router
from app.routers.transaction_router import transaction_router
from app.routers.user_router import user_router
from app.scheduler import start_scheduler, stop_scheduler
from app.version import __version__


class RequestLoggingMiddleware(BaseHTTPMiddleware):
    async def dispatch(self, request: Request, call_next) -> Response:
        start = time.perf_counter()
        response = await call_next(request)
        duration_ms = round((time.perf_counter() - start) * 1000, 2)
        logger.info(
            "request_handled",
            method=request.method,
            path=request.url.path,
            status_code=response.status_code,
            duration_ms=duration_ms,
        )
        return response


@asynccontextmanager
async def lifespan(app: FastAPI):
    logger.info("app_startup")
    # Check only; the upgrade itself runs in the __main__ block below, before
    # uvicorn starts. Raises (and so refuses to serve) if the schema is not at
    # this code's head revision.
    revision = check_at_head()
    logger.info("schema_at_head", revision=revision)
    start_scheduler()
    yield
    stop_scheduler()
    logger.info("app_shutdown")


# unit_of_work commits or rolls back each request's transaction before the
# response is sent; that needs the function scope (see its docstring).
app = FastAPI(
    version=__version__,
    lifespan=lifespan,
    dependencies=[Depends(unit_of_work, scope="function")],
)

app.state.limiter = limiter
app.add_exception_handler(RateLimitExceeded, _rate_limit_exceeded_handler)

# The first added runs innermost: requests are logged with the path as sent, and
# the gate's 503s are logged and get CORS headers.
app.add_middleware(DryRunMiddleware)
app.add_middleware(MaintenanceGateMiddleware)
app.add_middleware(RequestLoggingMiddleware)
app.add_middleware(
    CORSMiddleware,
    allow_origins=settings.ALLOWED_ORIGINS,
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

app.add_exception_handler(IdempotentReplay, replay_handler)


@app.exception_handler(IntegrityError)
async def integrity_error_handler(request: Request, exc: IntegrityError):
    logger.error("db_integrity_error", detail=str(exc.orig))
    return JSONResponse(
        status_code=409,
        content={"detail": "Database constraint violation."},
    )


# lock_not_available (lock_timeout), deadlock_detected, serialization_failure
_CONFLICT_CODES = frozenset({"55P03", "40P01", "40001"})


@app.exception_handler(OperationalError)
async def operational_error_handler(request: Request, exc: OperationalError):
    if getattr(exc.orig, "pgcode", None) in _CONFLICT_CODES:
        logger.warning("db_lock_conflict", path=request.url.path, detail=str(exc.orig))
        return JSONResponse(
            status_code=503,
            content={
                "detail": (
                    "Another request is changing the same data. "
                    "Nothing was changed; try again."
                )
            },
            headers={"Retry-After": "1"},
        )
    logger.error("db_operational_error", detail=str(exc.orig))
    return JSONResponse(
        status_code=503,
        content={"detail": "Database is unavailable. Please try again later."},
    )


@app.exception_handler(ValueError)
async def value_error_handler(request: Request, exc: ValueError):
    logger.warning("value_error", detail=str(exc))
    return JSONResponse(
        status_code=400,
        content={"detail": str(exc)},
    )


app.include_router(user_router)
app.include_router(ledger_router)
app.include_router(account_router)
app.include_router(transaction_router)
app.include_router(tag_router)
app.include_router(category_router)
app.include_router(insights_router)
app.include_router(physical_assets_router)
app.include_router(mutual_funds_router)
app.include_router(net_worth_router)
app.include_router(budget_router)
app.include_router(search_router)
app.include_router(fund_flow_router)
app.include_router(report_router)
app.include_router(resolve_router)
app.include_router(integrity_router)
app.include_router(audit_router)
app.include_router(system_router)

if __name__ == "__main__":
    # Upgrade the database before listening. This runs once, in the process
    # that starts uvicorn (the reloader's parent), never on a code reload. On
    # failure the process exits, so the container restart-loops visibly
    # instead of serving a schema it does not match.
    try:
        upgrade_database()
    except MigrationError as exc:
        logger.error("database_upgrade_refused", error=str(exc))
        sys.exit(1)
    except Exception:
        logger.exception("database_upgrade_failed")
        sys.exit(1)
    uvicorn.run(
        "app.main:app",
        host="0.0.0.0",
        port=8000,
        reload=True,
    )
