"""A thin wrapper over the TestClient: one caller's credentials plus a status
check on every call, so a test reads as a list of requests and expectations."""

from decimal import Decimal
from typing import Any

from fastapi.testclient import TestClient


def D(value: Any) -> Decimal:
    """Money from a JSON number or a string, as an exact Decimal.

    The API serialises decimals as JSON floats; ``str`` gives their shortest
    repr, so ``D(1755.5) == Decimal("1755.50")``. Never compare money as float.
    """
    return Decimal(str(value))


class Api:
    """HTTP calls as one caller. ``expect`` is the required status code."""

    def __init__(
        self,
        client: TestClient,
        headers: dict[str, str] | None = None,
        *,
        username: str | None = None,
        user_id: int | None = None,
    ) -> None:
        self.client = client
        self.headers = dict(headers or {})
        self.username = username
        self.user_id = user_id

    def with_headers(self, headers: dict[str, str]) -> "Api":
        """The same user with different credentials (API key, bad token, none)."""
        return Api(self.client, headers, username=self.username, user_id=self.user_id)

    def request(self, method: str, path: str, *, expect: int | None = 200, raw: bool = False, **kwargs):
        headers = {**self.headers, **kwargs.pop("headers", {})}
        response = self.client.request(method, path, headers=headers, **kwargs)
        if expect is not None:
            assert response.status_code == expect, (
                f"{method} {path}: expected {expect}, got {response.status_code}: "
                f"{response.text[:600]}"
            )
        if raw:
            return response
        try:
            return response.json()
        except ValueError:
            return response.text

    def get(self, path: str, **kwargs):
        return self.request("GET", path, **kwargs)

    def post(self, path: str, json: Any = None, **kwargs):
        return self.request("POST", path, json=json, **kwargs)

    def put(self, path: str, json: Any = None, **kwargs):
        return self.request("PUT", path, json=json, **kwargs)

    def patch(self, path: str, json: Any = None, **kwargs):
        return self.request("PATCH", path, json=json, **kwargs)

    def delete(self, path: str, **kwargs):
        return self.request("DELETE", path, **kwargs)


def detail(body: Any) -> str:
    """The ``detail`` of an error response as text (400s give a string, 422s a list)."""
    if isinstance(body, dict):
        return str(body.get("detail", ""))
    return str(body)
