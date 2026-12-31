"""One shared mobile key and address behind all routes that show or change them."""

import pytest

from app.config import settings
from app.services.workspace.mobile_connection import (
    MOBILE_API_KEY_KEY,
    get_mobile_key,
    mask_mobile_key,
    mobile_base_url,
    mobile_key_matches,
)
from app.services.workspace.system_settings import set_setting_value

LONG_KEY = "abcdefgh" + "x" * 52 + "wxyz"


@pytest.fixture
def keys(monkeypatch):
    def configure(mobile="", openclaw=""):
        monkeypatch.setattr(settings, "MOBILE_GATEWAY_API_KEY", mobile)
        monkeypatch.setattr(settings, "OPENCLAW_API_KEY", openclaw)

    configure()
    return configure


def test_key_sources_have_a_fixed_order(db_session, keys):
    assert get_mobile_key(db_session) == (None, None)
    keys(openclaw="o")
    assert get_mobile_key(db_session) == ("o", "OPENCLAW_API_KEY")
    keys(mobile="m", openclaw="o")
    assert get_mobile_key(db_session) == ("m", "MOBILE_GATEWAY_API_KEY")
    set_setting_value(db_session, MOBILE_API_KEY_KEY, "stored")
    assert get_mobile_key(db_session) == ("stored", MOBILE_API_KEY_KEY)


def test_a_short_key_is_not_revealed_by_its_preview():
    assert mask_mobile_key(None) is None
    for length in (1, 9, 12, 31):
        assert mask_mobile_key("k" * length) == "********"
    assert mask_mobile_key(LONG_KEY) == "abcdefgh...wxyz"


def test_no_key_matches_nothing():
    assert mobile_key_matches("key", "key")
    for configured, presented in ((None, None), ("", ""), ("key", None), ("key", "é")):
        assert not mobile_key_matches(configured, presented)


@pytest.mark.parametrize(
    "configured, expected",
    [
        ("", "http://request:8080/api/v1/mobile"),
        ("https://box/", "https://box/api/v1/mobile"),
        ("https://box/api/v1", "https://box/api/v1/mobile"),
        ("https://box/api/v1/mobile/", "https://box/api/v1/mobile"),
        ("https://box/proxy/mobile", "https://box/proxy/mobile"),
    ],
)
def test_mobile_address(monkeypatch, configured, expected):
    monkeypatch.setattr(settings, "MOBILE_BASE_URL", configured)
    assert mobile_base_url("http://request:8080/") == expected


def test_all_routes_report_the_same_connection_without_the_key(
    authenticated_client, monkeypatch, keys
):
    keys(mobile=LONG_KEY)
    monkeypatch.setattr(settings, "MOBILE_BASE_URL", "https://box/proxy/mobile")
    get = authenticated_client.get
    system = get("/api/v1/settings")
    secret = get("/api/v1/settings/mobile-secret")
    info = get("/api/v1/mobile-admin/connection-info")
    admin_secret = get("/api/v1/mobile-admin/connection-secret")

    expected = {
        "api_key_configured": True,
        "api_key_preview": "abcdefgh...wxyz",
        "api_key_source": "MOBILE_GATEWAY_API_KEY",
    }
    for response in (system, secret, info, admin_secret):
        assert response.status_code == 200
        assert LONG_KEY not in response.text
    for body in (secret.json(), info.json(), admin_secret.json()):
        assert {name: body[name] for name in expected} == expected
    shown = system.json()["system"]
    assert {name: shown[f"mobile_{name}"] for name in expected} == expected
    assert shown["mobile_base_url"] == info.json()["mobile_base_url"]
    assert shown["mobile_base_url"] == "https://box/proxy/mobile"


def test_rotation_replaces_the_accepted_key(authenticated_client, db_session, keys):
    keys(mobile="old-key")

    def status_with(key):
        return authenticated_client.get(
            "/api/v1/mobile/projects", headers={"X-OpenClaw-API-Key": key}
        ).status_code

    assert status_with("old-key") == 200
    for change, expected in (
        ({"rotate_mobile_api_key": True}, None),
        ({"mobile_api_key": "  chosen  "}, "chosen"),
    ):
        response = authenticated_client.patch("/api/v1/settings/system", json=change)
        assert response.status_code == 200
        db_session.expire_all()
        key, _ = get_mobile_key(db_session)
        assert expected in (None, key)
        assert key not in response.text
        assert status_with("old-key") == 401
        assert status_with(key) == 200
    blank = authenticated_client.patch(
        "/api/v1/settings/system", json={"mobile_api_key": " "}
    )
    assert blank.status_code == 400
