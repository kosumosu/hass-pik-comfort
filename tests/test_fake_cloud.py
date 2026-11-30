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
