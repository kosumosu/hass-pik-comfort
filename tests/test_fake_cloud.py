"""Tests for the fake PIK Comfort cloud itself."""

from __future__ import annotations

import pytest

from .fake_cloud import FakePikCloud

pytestmark = pytest.mark.fake_cloud


def _auth_header() -> dict[str, str]:
    return {"Authorization": f"Token {FakePikCloud.TOKEN}"}


async def test_invalidate_token_endpoint_returns_401(pik_cloud):
    """The dev endpoint makes authorized requests fail until the next login."""
    client = pik_cloud.client

    response = await client.get("/dev/status/")
    assert (await response.json())["token_invalidated"] is False

    response = await client.get("/dev/invalidate-token/")
    assert response.status == 200
    assert (await response.json())["token_invalidated"] is True

    response = await client.get(
        "/api/v20/aggregate/dashboard/", headers=_auth_header()
    )
    assert response.status == 401
    assert (await response.json())["code"] == "authentication_failed"

    response = await client.get("/dev/restore-token/")
    assert (await response.json())["token_invalidated"] is False

    response = await client.get(
        "/api/v20/aggregate/dashboard/", headers=_auth_header()
    )
    assert response.status == 200


async def test_login_restores_an_invalidated_token(pik_cloud):
    """Authenticating again issues a token that is accepted again."""
    client = pik_cloud.client

    await client.get("/dev/invalidate-token/")

    response = await client.post(
        "/api-token-auth/",
        data={
            "username": FakePikCloud.PHONE,
            "password": FakePikCloud.PASSWORD,
        },
    )

    assert response.status == 200
    assert (await response.json())["token"] == FakePikCloud.TOKEN
    assert pik_cloud.token_invalidated is False

    response = await client.get(
        "/api/v20/aggregate/dashboard/", headers=_auth_header()
    )
    assert response.status == 200


async def test_different_phones_get_separate_accounts(pik_cloud):
    """Every phone number authenticates into its own account."""
    client = pik_cloud.client
    other_phone = "79991112233"

    response = await client.post(
        "/api-token-auth/",
        data={"username": other_phone, "password": FakePikCloud.PASSWORD},
    )
    assert response.status == 200
    other_token = (await response.json())["token"]
    assert other_token == FakePikCloud.token_for_phone(other_phone)
    assert other_token != FakePikCloud.TOKEN

    other_headers = {"Authorization": f"Token {other_token}"}
    dashboard = await (
        await client.get(
            "/api/v20/aggregate/dashboard/", headers=other_headers
        )
    ).json()
    other_uid = dashboard["accounts"][0]["_uid"]
    assert other_uid != "account-0001"

    # The default account belongs to the default phone only.
    response = await client.get(
        "/api/v20/aggregate/accounts/account-0001", headers=other_headers
    )
    assert response.status == 404

    response = await client.get(
        f"/api/v20/aggregate/accounts/{other_uid}", headers=other_headers
    )
    assert response.status == 200
    account = await response.json()
    assert account["_uid"] == other_uid
    assert account["number"] == other_phone


async def test_dev_status_reports_the_requested_phone_token(pik_cloud):
    """Developer helpers can return the token of a specific phone."""
    client = pik_cloud.client
    other_phone = "79991112233"

    response = await client.get(f"/dev/status/?phone={other_phone}")
    assert (await response.json())["token"] == FakePikCloud.token_for_phone(
        other_phone
    )

    response = await client.get(f"/dev/restore-token/?phone={other_phone}")
    assert (await response.json())["token"] == FakePikCloud.token_for_phone(
        other_phone
    )
