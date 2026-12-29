"""Idempotency keys: sending the same write twice saves it once.

A client puts ``Idempotency-Key: <random text>`` on a POST, PUT, PATCH or
DELETE and reuses it when it retries. The first request saves its answer in
the same transaction as its change, so both exist or neither does. A repeat
within ``KEY_LIFETIME`` gets that answer back, with ``Idempotency-Replayed:
true``, and writes nothing.

- A key belongs to one user and one request (method, path, query and body).
  Using it for another request is refused with 422.
- Two requests with one key at the same time: the second waits for the first,
  then replays its answer, or runs if the first one failed.
- A dry run saves nothing, so it ignores the key and leaves it unused.
- An error answer is not stored, because nothing was changed: the same key
  can be tried again.

It takes two parts, so build a router with ``idempotent_router``, which sets
both: ``claim`` (a dependency, which knows the user and the session) and
``IdempotentRoute`` (which sees the request body and the answer).
"""

import hashlib
import re
from datetime import timedelta
from typing import Any, Callable, NamedTuple

import structlog
from fastapi import APIRouter, Depends, HTTPException, Request, Response, status
from fastapi.concurrency import run_in_threadpool
from fastapi.routing import APIRoute
from sqlalchemy import delete, func, select, update
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.orm import Session

from app.database.connection import get_db
from app.database.dry_run import is_dry_run, outcome
from app.database.unit_of_work import SAFE_METHODS
from app.models.model import IdempotencyKey
from app.schemas import user_schema
from app.security.user_security import get_current_user

logger = structlog.get_logger()

HEADER = "Idempotency-Key"
KEY_LIFETIME = timedelta(hours=24)
# POSTs that save nothing: no key (they would only hold it during slow lookups)
# and no dry run.
NOT_KEYED = frozenset({"bulk_fetch_nav"})

_KEYS = IdempotencyKey.__table__


class _Claim(NamedTuple):
    db: Session
    id: int


class IdempotentReplay(Exception):
    """The request was already done; carries the answer it got then."""

    def __init__(self, status_code: int, body: bytes, content_type: str | None) -> None:
        self.status_code = status_code
        self.body = body
        self.content_type = content_type


async def replay_handler(request: Request, exc: IdempotentReplay) -> Response:
    logger.info("idempotent_replay", method=request.method, path=request.url.path)
    headers = {"Idempotency-Replayed": "true"}
    if exc.content_type:
        headers["Content-Type"] = exc.content_type
    return Response(content=exc.body, status_code=exc.status_code, headers=headers)


def _claim(db: Session, user_id: int, key: str, request_hash: str) -> _Claim:
    # Tidy up here instead of in a job. SKIP LOCKED: two requests never wait
    # for each other over it.
    expired = (
        select(_KEYS.c.id)
        .where(_KEYS.c.created_at < func.now() - KEY_LIFETIME)
        .with_for_update(skip_locked=True)
    )
    db.execute(delete(_KEYS).where(_KEYS.c.id.in_(expired)))
    # Waits here while another request with the same key is still running.
    claimed = db.execute(
        insert(_KEYS)
        .values(user_id=user_id, key=key, request_hash=request_hash)
        .on_conflict_do_nothing(constraint="uq_idempotency_keys_user_key")
        .returning(_KEYS.c.id)
    ).scalar()
    if claimed is not None:
        return _Claim(db, claimed)
    done = db.execute(select(_KEYS).where(_KEYS.c.user_id == user_id, _KEYS.c.key == key)).one()
    if done.request_hash != request_hash:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail=f"This {HEADER} was already used for a different request. Nothing was changed.",
        )
    raise IdempotentReplay(done.response_status, done.response_body, done.response_content_type)


async def claim(
    request: Request,
    user: user_schema.User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> None:
    """Runs after the login check and before the endpoint's own checks, so it
    comes before any row lock."""
    request_hash = getattr(request.state, "idempotency_hash", None)
    if request_hash is None:
        return
    key = request.headers[HEADER]
    if not re.fullmatch(r"[!-~]{1,255}", key):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"{HEADER} must be 1 to 255 visible ASCII characters without spaces. "
            "Nothing was changed.",
        )
    request.state.idempotency_claim = await run_in_threadpool(
        _claim, db, user.user_id, key, request_hash
    )


def _store(claimed: _Claim, response: Response) -> None:
    claimed.db.execute(
        update(_KEYS)
        .where(_KEYS.c.id == claimed.id)
        .values(
            response_status=response.status_code,
            response_body=bytes(response.body),
            response_content_type=response.headers.get("content-type"),
        )
    )


class IdempotentRoute(APIRoute):
    @property
    def saves(self) -> bool:
        return self.name not in NOT_KEYED and not self.methods <= SAFE_METHODS

    def get_route_handler(self) -> Callable[[Request], Any]:
        handler = super().get_route_handler()
        if not self.saves:
            return handler

        async def keyed(request: Request) -> Response:
            if is_dry_run(request):
                response = await handler(request)
                return await run_in_threadpool(outcome, request.state.dry_run_db, response)
            if HEADER not in request.headers:
                return await handler(request)
            target = f"{request.method} {request.url.path}?{request.url.query}\n"
            request.state.idempotency_hash = hashlib.sha256(
                target.encode() + await request.body()
            ).hexdigest()
            response = await handler(request)
            # unit_of_work commits after this, so the answer is saved together
            # with the change or not at all.
            await run_in_threadpool(_store, request.state.idempotency_claim, response)
            return response

        return keyed


def idempotent_router(**kwargs: Any) -> APIRouter:
    """An ``APIRouter`` whose writes honour ``Idempotency-Key``. Every route on
    it requires a login."""
    return APIRouter(route_class=IdempotentRoute, dependencies=[Depends(claim)], **kwargs)
