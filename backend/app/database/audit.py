"""Who and what is behind a change, for the audit log.

A trigger on every table with the user's data (revision 0006) writes a row to
``audit_log`` for each row inserted, updated or deleted, in the same
transaction. So nothing can change without an entry: not a bulk delete, a
cascade, a migration or SQL typed by hand.

The trigger cannot know about the request. This module tells it, through
transaction-local settings (``cashio.request_id`` and so on): ``unit_of_work``
calls ``describe_request`` for a write, and the login check adds the caller
with ``identify``. Reads set nothing.
"""

from uuid import uuid4

from fastapi import Request
from sqlalchemy import event, text
from sqlalchemy.orm import Session

from app.database.connection import SessionLocal

_FIELDS = ("request_id", "actor", "user_id", "api_token_id", "ledger_id", "operation")
_SET = text("SELECT " + ", ".join(f"set_config('cashio.{f}', :{f}, true)" for f in _FIELDS))


def _apply(executor, context: dict[str, str]) -> None:
    executor.execute(_SET, {field: context.get(field, "") for field in _FIELDS})


@event.listens_for(SessionLocal, "after_begin")
def _describe_transaction(session, transaction, connection) -> None:
    """The settings end with their transaction, and a request can have two:
    ``verify_api_token`` commits on its own."""
    if context := session.info.get("audit"):
        _apply(connection, context)


def describe_request(db: Session, request: Request) -> None:
    try:
        ledger_id = str(int(request.path_params.get("ledger_id", "")))
    except ValueError:
        ledger_id = ""  # no such parameter, or one the endpoint will refuse
    db.info["audit"] = {
        "request_id": str(uuid4()),
        "actor": "anonymous",
        "ledger_id": ledger_id,
        "operation": f"{request.method} {request.scope['route'].path}",
    }


def identify(db: Session, actor: str, user_id: int, api_token_id: int | None = None) -> None:
    """Called by the login check. Does nothing for a read."""
    context = db.info.get("audit")
    if context is None:
        return
    context.update(actor=actor, user_id=str(user_id), api_token_id=str(api_token_id or ""))
    _apply(db, context)
