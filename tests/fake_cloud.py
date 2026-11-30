"""In-process fake PIK Comfort cloud used by the test suite.

The fake server speaks the same HTTP endpoints as the real cloud, so the
integration is exercised end-to-end over a real aiohttp connection. No real
account data or credentials are involved.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from aiohttp import web

FIXTURES = Path(__file__).parent / "fixtures"


def load_fixture(name: str) -> Any:
    """Load a JSON fixture from ``tests/fixtures``."""
    return json.loads((FIXTURES / name).read_text(encoding="utf-8"))


class FakePikCloud:
    """Small stateful fake of the PIK Comfort API."""

    PHONE = "79990000000"
    PASSWORD = "test-password-not-a-secret"
    TOKEN = "test-token-not-a-secret"
    USER_ID = "test-user-0001"
    DEVICE_NAME = "pytest-device"

    def __init__(self) -> None:
        self.dashboard_data = load_fixture("dashboard.json")
        self.account_data = load_fixture("account.json")
        self.classifiers_data = load_fixture("classifiers.json")
        self.requests: list[dict[str, Any]] = []
        self.dashboard_error: dict[str, Any] | None = None

    # ------------------------------------------------------------------
    # Request helpers
    # ------------------------------------------------------------------
    def _record(self, request: web.Request) -> None:
        self.requests.append(
            {
                "method": request.method,
                "path": request.path,
                "authorization": request.headers.get("Authorization"),
            }
        )

    def _unauthorized(self) -> web.Response:
        return web.json_response(
            {"code": "auth_invalid", "message": "Invalid or expired token"},
            status=401,
        )

    def _check_token(self, request: web.Request) -> web.Response | None:
        if request.headers.get("Authorization") != f"Token {self.TOKEN}":
            return self._unauthorized()
        return None

    # ------------------------------------------------------------------
    # Endpoints
    # ------------------------------------------------------------------
    async def request_sms_password(self, request: web.Request) -> web.Response:
        self._record(request)
        await request.post()
        return web.json_response({"ttl": 300})

    async def api_token_auth(self, request: web.Request) -> web.Response:
        self._record(request)
        form = await request.post()
        if (
            form.get("username") != self.PHONE
            or form.get("password") != self.PASSWORD
        ):
            return web.json_response(
                {"code": "invalid", "message": "Invalid credentials"},
                status=400,
            )

        return web.json_response({"user": self.USER_ID, "token": self.TOKEN})

    async def dashboard(self, request: web.Request) -> web.Response:
        self._record(request)
        unauthorized = self._check_token(request)
        if unauthorized is not None:
            return unauthorized

        if self.dashboard_error is not None:
            return web.json_response(self.dashboard_error, status=500)

        return web.json_response(self.dashboard_data)

    async def account_details(self, request: web.Request) -> web.Response:
        self._record(request)
        unauthorized = self._check_token(request)
        if unauthorized is not None:
            return unauthorized

        if request.match_info["account_uid"] != self.account_data["_uid"]:
            return web.json_response(
                {"code": "not_found", "message": "Account not found"},
                status=404,
            )

        return web.json_response(self.account_data)

    async def classifier_list(self, request: web.Request) -> web.Response:
        self._record(request)
        unauthorized = self._check_token(request)
        if unauthorized is not None:
            return unauthorized

        return web.json_response(self.classifiers_data)

    def create_app(self) -> web.Application:
        app = web.Application()
        app.router.add_post("/request-sms-password/", self.request_sms_password)
        app.router.add_post("/api-token-auth/", self.api_token_auth)
        app.router.add_get("/api/v20/aggregate/dashboard/", self.dashboard)
        app.router.add_get(
            "/api/v20/aggregate/accounts/{account_uid}", self.account_details
        )
        app.router.add_get("/api/v3/classifier-list/", self.classifier_list)
        return app
