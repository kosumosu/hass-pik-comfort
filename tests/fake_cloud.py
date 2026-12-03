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
    PASSWORD = "password"
    TOKEN = "test-token-not-a-secret"
    USER_ID = "test-user-0001"
    DEVICE_NAME = "pytest-device"

    # Identifiers that describe the account in the fixtures. Every phone number
    # gets its own copy of them, otherwise Home Assistant would merge accounts
    # from different test numbers into a single device.
    ACCOUNT_IDENTIFIERS = (
        "dashboard-0001",
        "account-0001",
        "premise-0001",
        "building-0001",
        "payment-0000",
        "payment-0001",
        "receipt-0001",
        "turnover-0001",
        "record-0001",
        "meter-0001",
        "ticket-0001",
        "notification-0001",
        "insurance-0001",
    )

    def __init__(self) -> None:
        self.dashboard_data = load_fixture("dashboard.json")
        self.account_data = load_fixture("account.json")
        self.classifiers_data = load_fixture("classifiers.json")
        self.requests: list[dict[str, Any]] = []
        self.token_auth_requests: list[dict[str, Any]] = []
        self.readings_requests: list[list[dict[str, Any]]] = []
        self.dashboard_error: dict[str, Any] | None = None
        # Simulates an expired token: while set, every authorized request
        # returns 401 until the client logs in again.
        self.token_invalidated = False

    # ------------------------------------------------------------------
    # Request helpers
    # ------------------------------------------------------------------
    def _record(self, request: web.Request) -> None:
        self.requests.append(
            {
                "method": request.method,
                "path": request.path,
                "authorization": request.headers.get("Authorization"),
                "headers": dict(request.headers),
            }
        )

    def _unauthorized(self) -> web.Response:
        return web.json_response(
            {"code": "authentication_failed", "message": "Invalid token"},
            status=401,
        )

    @classmethod
    def token_for_phone(cls, phone: str) -> str:
        """Return the token issued for a phone number.

        The default phone keeps the historical token so existing tests and
        fixtures stay valid; every other number gets its own token.
        """
        if phone == cls.PHONE:
            return cls.TOKEN
        return f"{cls.TOKEN}-{phone}"

    @classmethod
    def phone_from_token(cls, token: str) -> str | None:
        """Return the phone number a token was issued for, if any."""
        if token == cls.TOKEN:
            return cls.PHONE
        prefix = f"{cls.TOKEN}-"
        if token.startswith(prefix) and token[len(prefix) :]:
            return token[len(prefix) :]
        return None

    def _authorized_phone(self, request: web.Request) -> str | None:
        """Return the phone behind the request token, or None if unauthorized."""
        if self.token_invalidated:
            return None

        prefix = "Token "
        authorization = request.headers.get("Authorization", "")
        if not authorization.startswith(prefix):
            return None

        return self.phone_from_token(authorization[len(prefix) :])

    @classmethod
    def _personalize(cls, data: Any, phone: str) -> Any:
        """Rewrite account-scoped identifiers so every phone gets its own account."""
        if phone == cls.PHONE:
            return data

        replacements: dict[str, str] = {
            identifier: f"{identifier}-{phone}" for identifier in cls.ACCOUNT_IDENTIFIERS
        }
        replacements.update(
            {
                "000000001": phone,  # account number
                "00000001": phone[-8:],  # meter factory number
                "T-1": f"T-{phone}",  # ticket number
            }
        )
        return cls._replace_strings(data, replacements)

    @classmethod
    def _replace_strings(cls, data: Any, replacements: dict[str, str]) -> Any:
        """Replace fixture identifiers by exact match, keys included."""
        if isinstance(data, dict):
            return {
                replacements.get(key, key): cls._replace_strings(value, replacements)
                for key, value in data.items()
            }
        if isinstance(data, list):
            return [cls._replace_strings(item, replacements) for item in data]
        if isinstance(data, str):
            return replacements.get(data, data)
        return data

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
        self.token_auth_requests.append(dict(form))
        phone = str(form.get("username") or "")
        if not phone or form.get("password") != self.PASSWORD:
            return web.json_response(
                {"code": "invalid", "message": "Invalid credentials"},
                status=400,
            )

        # A fresh login issues a token that is valid again.
        self.token_invalidated = False
        return web.json_response(
            {"user": self.USER_ID, "token": self.token_for_phone(phone)}
        )

    async def dashboard(self, request: web.Request) -> web.Response:
        self._record(request)
        phone = self._authorized_phone(request)
        if phone is None:
            return self._unauthorized()

        if self.dashboard_error is not None:
            return web.json_response(self.dashboard_error, status=500)

        return web.json_response(self._personalize(self.dashboard_data, phone))

    async def account_details(self, request: web.Request) -> web.Response:
        self._record(request)
        phone = self._authorized_phone(request)
        if phone is None:
            return self._unauthorized()

        account_data = self._personalize(self.account_data, phone)
        if request.match_info["account_uid"] != account_data["_uid"]:
            return web.json_response(
                {"code": "not_found", "message": "Account not found"},
                status=404,
            )

        return web.json_response(account_data)

    async def classifier_list(self, request: web.Request) -> web.Response:
        self._record(request)
        if self._authorized_phone(request) is None:
            return self._unauthorized()

        return web.json_response(self.classifiers_data)

    async def usermeterreading_list(self, request: web.Request) -> web.Response:
        self._record(request)
        if self._authorized_phone(request) is None:
            return self._unauthorized()

        payload = await request.json()
        self.readings_requests.append(payload)
        self._apply_readings(payload)
        return web.json_response([], status=201)

    def _apply_readings(self, payload: list[dict[str, Any]]) -> None:
        """Store submitted readings so the next account request returns them."""
        for reading in payload:
            meter = next(
                (
                    meter
                    for meter in self.account_data["meters"]
                    if meter["_uid"] == reading["meter"]
                ),
                None,
            )
            if meter is None:
                continue

            for tariff in meter["tariffs"]:
                if tariff["type"] == reading["tariff_type"]:
                    tariff["value"] = reading["value"]
                    tariff["user_value"] = reading["value"]
                    break

    # ------------------------------------------------------------------
    # Developer helpers (not part of the real API)
    # ------------------------------------------------------------------
    def _dev_phone(self, request: web.Request) -> str:
        """Return the phone whose token the developer endpoints report."""
        return request.query.get("phone") or self.PHONE

    async def dev_status(self, request: web.Request) -> web.Response:
        self._record(request)
        return web.json_response(
            {
                "token_invalidated": self.token_invalidated,
                "token": (
                    None
                    if self.token_invalidated
                    else self.token_for_phone(self._dev_phone(request))
                ),
                "requests": len(self.requests),
            }
        )

    async def dev_invalidate_token(self, request: web.Request) -> web.Response:
        self._record(request)
        self.token_invalidated = True
        return web.json_response(
            {
                "token_invalidated": True,
                "message": "All requests with the current token now return 401",
            }
        )

    async def dev_restore_token(self, request: web.Request) -> web.Response:
        self._record(request)
        self.token_invalidated = False
        return web.json_response(
            {
                "token_invalidated": False,
                "token": self.token_for_phone(self._dev_phone(request)),
                "message": "The original token is accepted again",
            }
        )

    async def dev_html_error(self, request: web.Request) -> web.Response:
        """Return a non-JSON body with the requested status code."""
        self._record(request)
        return web.Response(
            status=int(request.match_info["status"]),
            text="<html><body>not json</body></html>",
            content_type="text/html",
        )

    def create_app(self) -> web.Application:
        app = web.Application()
        app.router.add_post("/request-sms-password/", self.request_sms_password)
        app.router.add_post("/api-token-auth/", self.api_token_auth)
        app.router.add_get("/api/v20/aggregate/dashboard/", self.dashboard)
        app.router.add_get(
            "/api/v20/aggregate/accounts/{account_uid}", self.account_details
        )
        app.router.add_get("/api/v3/classifier-list/", self.classifier_list)
        app.router.add_post(
            "/api/v2/mobile/usermeterreading-list/", self.usermeterreading_list
        )
        app.router.add_get("/dev/status/", self.dev_status)
        app.router.add_get("/dev/invalidate-token/", self.dev_invalidate_token)
        app.router.add_get("/dev/restore-token/", self.dev_restore_token)
        app.router.add_get("/dev/html-error/{status}", self.dev_html_error)
        return app
