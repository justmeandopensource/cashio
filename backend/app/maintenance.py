"""
Maintenance gate used while a database restore runs.

While a restore is active, every HTTP request gets 503 except
``GET /api/system/restore-status``, so no write can land after the
pre-restore dump is taken. During the database swap itself nothing passes.

The state is in-process: this relies on the backend running as a single
process (``python -m app.main``), which the restore lock already assumes.
"""

import threading

from starlette.responses import JSONResponse

STATUS_PATH = "/api/system/restore-status"


class MaintenanceState:
    def __init__(self) -> None:
        self._cond = threading.Condition()
        self._active = False  # restore running: only GET STATUS_PATH passes
        self._exclusive = False  # swap window: nothing passes
        self._in_flight = 0

    @property
    def active(self) -> bool:
        return self._active

    def begin(self) -> None:
        with self._cond:
            self._active = True

    def end(self) -> None:
        with self._cond:
            self._active = False
            self._exclusive = False

    def set_exclusive(self, on: bool) -> None:
        with self._cond:
            self._exclusive = on

    def try_enter(self, method: str, path: str) -> bool:
        with self._cond:
            if self._exclusive:
                return False
            if self._active and not (method == "GET" and path == STATUS_PATH):
                return False
            self._in_flight += 1
            return True

    def leave(self) -> None:
        with self._cond:
            self._in_flight -= 1
            self._cond.notify_all()

    def wait_idle(self, timeout: float) -> bool:
        """Wait until no admitted request is still running. False on timeout."""
        with self._cond:
            return self._cond.wait_for(lambda: self._in_flight == 0, timeout)


maintenance = MaintenanceState()


class MaintenanceGateMiddleware:
    """Pure ASGI middleware: 503 while a restore is in progress."""

    def __init__(self, app) -> None:
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            return await self.app(scope, receive, send)
        if not maintenance.try_enter(scope["method"], scope["path"]):
            response = JSONResponse(
                {"detail": "Database restore in progress. Try again shortly."},
                status_code=503,
                headers={"Retry-After": "5"},
            )
            return await response(scope, receive, send)
        try:
            await self.app(scope, receive, send)
        finally:
            maintenance.leave()
