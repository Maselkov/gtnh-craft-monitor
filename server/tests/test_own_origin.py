"""Which Origin headers count as this server's own (gcm/security.py
is_own_origin(), used by session writes, the OAuth consent form and /mcp),
and the warning about a proxy missing from TRUSTED_PROXIES."""

import ipaddress
import logging

import pytest
from conftest import login_as

from gcm import config, db, security, store

PUBLIC = "https://gtnh.example.com"
PROXY = "172.18.0.5"
PROXIED = {
    "REMOTE_ADDR": PROXY,
    "HTTP_HOST": "gtnh.example.com",
    "HTTP_X_FORWARDED_PROTO": "https",
    "HTTP_X_FORWARDED_HOST": "gtnh.example.com",
}


def sign_in(client):
    """login_as(), with the session cookie on the proxied host too."""
    login_as(client, "sam")
    client.set_cookie("gcm_session", client.get_cookie("gcm_session").value, domain="gtnh.example.com")


def session_write(client, origin, environ=PROXIED):
    return client.post("/api/completions/ack-all", headers={"Origin": origin}, environ_overrides=environ).status_code


def consent(client, origin, environ=PROXIED, site="same-origin"):
    """An unregistered client: 400 once past the origin check, 403 at it."""
    return client.post("/oauth/authorize", data={"action": "allow"},
                       headers={"Origin": origin, "Sec-Fetch-Site": site}, environ_overrides=environ).status_code


def mcp_ping(client, token, origin, environ=PROXIED):
    return client.post("/mcp", json={"jsonrpc": "2.0", "id": 1, "method": "ping"},
                       headers={"Origin": origin, "Authorization": f"Bearer {token}"},
                       environ_overrides=environ).status_code


@pytest.fixture()
def token():
    conn = db.app_db()
    try:
        conn.execute("INSERT INTO users (id, display_name, role, created_at) VALUES ('mia', 'mia', 'viewer', 0)")
        token = store.users.create_access_token(conn, "mia")
        conn.commit()
        return token
    finally:
        conn.close()


@pytest.mark.parametrize("public_url", [
    PUBLIC, PUBLIC + "/gtnh", "https://GTNH.Example.com", PUBLIC + ":443",
])
def test_public_url_is_accepted_behind_an_untrusted_proxy(client, token, monkeypatch, public_url):
    monkeypatch.setattr(config, "PUBLIC_URL", public_url)
    assert consent(client, PUBLIC) == 400
    assert mcp_ping(client, token, PUBLIC) == 200
    sign_in(client)
    assert session_write(client, PUBLIC) == 200


@pytest.mark.parametrize("origin", [
    "https://gtnh.example.com.evil.com", "https://evil.example", "https://sub.gtnh.example.com",
    PUBLIC + ":444", PUBLIC + "/", "null",
])
def test_other_origins_are_refused_with_public_url_set(client, token, monkeypatch, origin):
    monkeypatch.setattr(config, "PUBLIC_URL", PUBLIC)
    assert consent(client, origin) == 403
    assert mcp_ping(client, token, origin) == 403
    sign_in(client)
    assert session_write(client, origin) == 403


def test_public_url_origin_does_not_excuse_a_cross_site_consent_post(client, monkeypatch):
    monkeypatch.setattr(config, "PUBLIC_URL", PUBLIC)
    assert consent(client, PUBLIC, site="cross-site") == 403


@pytest.mark.parametrize("public_url", ["", "gtnh.example.com", "https://gtnh.example.com:port", "https://[bad", "null"])
def test_a_missing_or_malformed_public_url_allows_nothing_more(client, token, monkeypatch, public_url):
    monkeypatch.setattr(config, "PUBLIC_URL", public_url)
    sign_in(client)
    for origin in (PUBLIC, "null", public_url or "None"):
        assert session_write(client, origin) == 403
        assert mcp_ping(client, token, origin) == 403
    assert mcp_ping(client, token, "") == 403
    assert session_write(client, "http://localhost", {}) == 200


def test_punycode_host_matches_its_own_origin(client, token, monkeypatch):
    # request.host_url would say https://bücher.example.
    monkeypatch.setattr(config, "TRUSTED_PROXY_NETWORKS", [ipaddress.ip_network("172.18.0.0/16")])
    host = "xn--bcher-kva.example"
    environ = {**PROXIED, "HTTP_HOST": host, "HTTP_X_FORWARDED_HOST": host}
    assert mcp_ping(client, token, "https://" + host, environ) == 200


def test_push_subscription_keeps_the_public_address(client, monkeypatch):
    # Push services refuse a VAPID contact that isn't mailto: or https:.
    monkeypatch.setattr(config, "PUBLIC_URL", PUBLIC)
    sign_in(client)
    body = {"endpoint": "https://fcm.googleapis.com/fcm/send/x", "keys": {"p256dh": "a", "auth": "b"}}
    res = client.post("/api/push/subscribe", json=body, headers={"Origin": PUBLIC}, environ_overrides=PROXIED)
    assert res.status_code == 200
    conn = db.app_db()
    try:
        assert [r[0] for r in conn.execute("SELECT origin FROM push_subscriptions")] == [PUBLIC]
    finally:
        conn.close()


def test_push_subscription_keeps_an_https_request_address(client, monkeypatch):
    monkeypatch.setattr(config, "TRUSTED_PROXY_NETWORKS", [ipaddress.ip_network("172.18.0.0/16")])
    monkeypatch.setattr(config, "PUBLIC_URL", "http://10.0.0.2:8420")
    sign_in(client)
    body = {"endpoint": "https://fcm.googleapis.com/fcm/send/x", "keys": {"p256dh": "a", "auth": "b"}}
    res = client.post("/api/push/subscribe", json=body, headers={"Origin": PUBLIC}, environ_overrides=PROXIED)
    assert res.status_code == 200
    conn = db.app_db()
    try:
        assert [r[0] for r in conn.execute("SELECT origin FROM push_subscriptions")] == [PUBLIC]
    finally:
        conn.close()


def test_link_previews_use_the_public_address(client, monkeypatch):
    monkeypatch.setattr(config, "PUBLIC_URL", PUBLIC)
    html = client.get("/crafts", environ_overrides=PROXIED).get_data(as_text=True)
    assert f'og:url" content="{PUBLIC}/crafts"' in html


@pytest.mark.parametrize("public_url, warned", [
    ("gtnh.example.com", True), ("https://gtnh.example.com:port", True), ("", False), (PUBLIC, False),
])
def test_a_malformed_public_url_is_warned_about_at_startup(flask_app, monkeypatch, caplog, public_url, warned):
    import app

    monkeypatch.setattr(config, "PUBLIC_URL", public_url)
    with caplog.at_level(logging.WARNING):
        app._log_setup_status(logging.getLogger("gcm"))
    assert any("isn't a web address" in r.getMessage() for r in caplog.records) == warned


def warnings(caplog):
    return [r.getMessage() for r in caplog.records if "TRUSTED_PROXIES" in r.getMessage()]


def test_untrusted_proxy_is_named_once(client, caplog):
    with caplog.at_level(logging.WARNING, logger="gcm.security"):
        for _ in range(3):
            client.get("/api/auth/session", environ_overrides=PROXIED)
    assert len(warnings(caplog)) == 1 and PROXY in warnings(caplog)[0]
    assert "gtnh.example.com" not in warnings(caplog)[0]


def test_no_proxy_warning_for_a_trusted_proxy_or_a_direct_request(client, monkeypatch, caplog):
    monkeypatch.setattr(config, "TRUSTED_PROXY_NETWORKS", [ipaddress.ip_network("172.18.0.0/16")])
    with caplog.at_level(logging.WARNING, logger="gcm.security"):
        client.get("/api/auth/session", environ_overrides=PROXIED)
        client.get("/api/auth/session", environ_overrides={"REMOTE_ADDR": "192.168.1.9"})
    assert warnings(caplog) == []


def test_proxy_warnings_are_bounded(client, caplog):
    with caplog.at_level(logging.WARNING, logger="gcm.security"):
        for n in range(security._MAX_WARNED_PEERS + 30):
            client.get("/api/auth/session", environ_overrides={**PROXIED, "REMOTE_ADDR": f"203.0.113.{n}"})
    assert len(warnings(caplog)) == security._MAX_WARNED_PEERS
    assert len(security._warned_peers) == security._MAX_WARNED_PEERS
