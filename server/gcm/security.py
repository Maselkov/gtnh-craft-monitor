"""Request-level security: which proxies may set X-Forwarded-* headers,
cross-origin checks on session writes, and browser security headers.

The cross-origin check is decided from the request method, not from
lists of endpoint names. NO_STORE_ENDPOINTS is by name;
tests/test_security_endpoints.py checks each one exists."""

import base64
import functools
import hashlib
import ipaddress
import logging
import threading
from urllib.parse import urlsplit

from flask import Blueprint, current_app, jsonify, request
from werkzeug.middleware.proxy_fix import ProxyFix

from gcm import auth, config


log = logging.getLogger(__name__)

bp = Blueprint("security", __name__)

# The headers ProxyFix reads for a trusted proxy (init_app()).
_FORWARDED_HEADERS = ("HTTP_X_FORWARDED_FOR", "HTTP_X_FORWARDED_PROTO", "HTTP_X_FORWARDED_HOST")
# Addresses warned about, at most this many: on a server open to the
# internet anyone can send these headers.
_MAX_WARNED_PEERS = 20
_warned_peers = set()
_warned_lock = threading.Lock()


def init_app(app):
    """Installs the trusted-proxy WSGI wrapper and the request hooks below."""
    direct_wsgi_app = app.wsgi_app
    proxy_wsgi_app = ProxyFix(direct_wsgi_app, x_for=1, x_proto=1, x_host=1)

    def trusted_proxy_wsgi_app(environ, start_response):
        if _is_trusted_proxy_address(environ.get("REMOTE_ADDR", "")):
            environ["gtnh.trusted_proxy"] = True
            return proxy_wsgi_app(environ, start_response)
        if any(environ.get(header) for header in _FORWARDED_HEADERS):
            _warn_untrusted_proxy(environ.get("REMOTE_ADDR", ""))
        return direct_wsgi_app(environ, start_response)

    app.wsgi_app = trusted_proxy_wsgi_app
    app.register_blueprint(bp)


def _is_trusted_proxy_address(address):
    try:
        ip_address = ipaddress.ip_address(address)
    except ValueError:
        return False
    return any(ip_address in network for network in config.TRUSTED_PROXY_NETWORKS)


def reset():
    with _warned_lock:
        _warned_peers.clear()


def _warn_untrusted_proxy(address):
    """Says once per address that its X-Forwarded-* headers are ignored:
    behind a proxy that isn't in TRUSTED_PROXIES the server takes itself
    for plain HTTP. Only the socket's address is logged, never what the
    headers say."""
    with _warned_lock:
        if address in _warned_peers or len(_warned_peers) >= _MAX_WARNED_PEERS:
            return
        _warned_peers.add(address)
    log.warning(
        "ignoring X-Forwarded-* headers from %s, which isn't in TRUSTED_PROXIES. "
        "If that is your reverse proxy's address, add it there; if not, ignore this.",
        address,
    )


@functools.lru_cache(maxsize=4)
def _origin_of(url):
    """A URL's origin the way browsers write it in an Origin header (lower
    case, punycode, no default port), or None if it isn't an http(s) URL."""
    try:
        parts = urlsplit(url)
        scheme, host, port = parts.scheme, parts.hostname, parts.port
        if scheme not in ("http", "https") or not host:
            return None
        if ":" in host:
            host = f"[{host}]"
        elif not host.isascii():
            host = host.encode("idna").decode("ascii")
    except ValueError:  # UnicodeError too
        return None
    if port is None or port == {"http": 80, "https": 443}[scheme]:
        return f"{scheme}://{host}"
    return f"{scheme}://{host}:{port}"


def public_origin():
    """PUBLIC_URL's origin; None when it's unset or isn't an http(s) URL."""
    return _origin_of(config.PUBLIC_URL)


def is_own_origin(origin):
    """Whether an Origin header names this server: the address the request
    came in on, or PUBLIC_URL's, which still holds when a proxy doesn't
    pass on the scheme, host or port the browser used."""
    if not origin:
        return False
    # Not request.host_url: it decodes punycode, which Origin keeps.
    return origin in (f"{request.scheme}://{request.host}".lower(), public_origin())


SAFE_METHODS = {"GET", "HEAD", "OPTIONS"}


# Responses that carry session or token state; never cached.
NO_STORE_ENDPOINTS = {
    "users.auth_session_get",
    "users.auth_login_post",
    "users.auth_logout_post",
    "users.auth_setup_post",
    "users.admin_user_post",
    "users.admin_token_revoke_post",
    "users.admin_user_history_get",
    "users.admin_user_delete",
    "users.admin_user_token_regenerate",
    "agent.admin_connect_get",
    "mcp.mcp_post",
    "oauth.register",
    "oauth.authorize_get",
    "oauth.authorize_post",
    "oauth.token",
    "users.admin_app_revoke_post",
}


@bp.before_app_request
def reject_cross_origin_session_writes():
    # Every state-changing request that carries a live session must come
    # from this origin - whichever route it is, so none can be forgotten.
    # Requests without a session (the game's API-key calls, login) have
    # no ambient credentials to abuse.
    if request.method in SAFE_METHODS:
        return None
    if not auth.session_user():
        return None
    origin = request.headers.get("Origin")
    if origin and not is_own_origin(origin):
        return jsonify({"error": "cross-origin request rejected"}), 403
    return None


@bp.after_app_request
def add_browser_security_headers(response):
    response.headers.setdefault("X-Content-Type-Options", "nosniff")
    response.headers.setdefault("X-Frame-Options", "DENY")
    response.headers.setdefault("Referrer-Policy", "same-origin")
    response.headers.setdefault(
        "Permissions-Policy", "camera=(), microphone=(), geolocation=()"
    )
    if request.endpoint == "static":
        # JS modules import each other by plain path, without the ?v=
        # hash index.html puts on main.js - so every static file must be
        # revalidated (a cheap 304) rather than reused stale from cache.
        response.headers["Cache-Control"] = "no-cache"
        if request.path.startswith("/static/vendor/"):
            # Version is in the filename, so it never changes in place.
            response.headers["Cache-Control"] = "public, max-age=31536000, immutable"
    if request.endpoint in NO_STORE_ENDPOINTS:
        response.headers["Cache-Control"] = "no-store"
    view = current_app.view_functions.get(request.endpoint)
    if "viewer" in getattr(view, "auth_policies", ()) and auth.is_private():
        # Only the signed-in browser may keep it, not a cache in between.
        response.cache_control.public = False
        response.cache_control.private = True
    return response


def content_security_policy(external_scripts, inline_style_values):
    """The page's Content-Security-Policy. Scripts only from this origin
    plus the exact external script URLs index.html loads (not the whole
    CDN, which would let an injected tag pull any package from it); no
    inline script or event handlers at all. The only inline styles
    allowed are the exact style="..." attribute values index.html itself
    uses, by hash - they're listed under style-src rather than
    style-src-attr so a browser without style-src-attr support falls
    back to the same rule instead of hiding nothing."""
    style_hashes = " ".join(
        "'sha256-%s'" % base64.b64encode(hashlib.sha256(value.encode("utf-8")).digest()).decode()
        for value in sorted(set(inline_style_values))
    )
    directives = [
        "default-src 'self'",
        "script-src 'self' " + " ".join(sorted(set(external_scripts))),
        "style-src 'self'" + (f" 'unsafe-hashes' {style_hashes}" if style_hashes else ""),
        "img-src 'self'",
        "connect-src 'self'",
        "object-src 'none'",
        "base-uri 'none'",
        "form-action 'self'",
        "frame-ancestors 'none'",
    ]
    return "; ".join(directives)

