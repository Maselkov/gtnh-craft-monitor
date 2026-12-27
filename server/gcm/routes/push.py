"""Web Push subscriptions (the browser side of gcm/push.py), and a
test post to the webhooks (gcm/webhooks.py)."""

from flask import Blueprint, g, jsonify, request

from gcm import auth, config, push, request_body, security, store, webhooks


bp = Blueprint("push", __name__)

# Real subscriptions are far shorter; this only bounds what gets stored.
_MAX_FIELD_LENGTH = 2048


@bp.route("/api/push/key", methods=["GET"])
@auth.login_required
def push_key_get():
    return jsonify({"publicKey": push.public_key()})


@bp.route("/api/push/subscribe", methods=["POST"])
@auth.login_required
def push_subscribe():
    """Body: the browser's PushSubscription.toJSON()."""
    payload = request_body.json_object()
    endpoint = payload.get("endpoint")
    keys = payload.get("keys") if isinstance(payload.get("keys"), dict) else {}
    fields = (endpoint, keys.get("p256dh"), keys.get("auth"))
    if not all(isinstance(f, str) and 0 < len(f) <= _MAX_FIELD_LENGTH for f in fields):
        return jsonify({"error": "invalid subscription"}), 400
    if not push.endpoint_allowed(endpoint):
        return jsonify({"error": "unsupported push service"}), 400
    # The contact given to the push service (VAPID), which has to be https:.
    # Behind a proxy that isn't trusted the request looks like plain HTTP.
    origin = request.host_url.rstrip("/")
    if not origin.startswith("https://"):
        origin = security.public_origin() or origin
    store.push.save_subscription(g.user["id"], endpoint, keys["p256dh"], keys["auth"], origin)
    return jsonify({"ok": True})


@bp.route("/api/push/unsubscribe", methods=["POST"])
@auth.login_required
def push_unsubscribe():
    payload = request_body.json_object()
    endpoint = payload.get("endpoint")
    if not isinstance(endpoint, str) or not endpoint:
        return jsonify({"error": "missing endpoint"}), 400
    store.push.delete_subscription(g.user["id"], endpoint)
    return jsonify({"ok": True})


@bp.route("/api/admin/webhooks", methods=["GET"])
@auth.admin_required
def admin_webhooks_get():
    """{urls, events, environment, hosts}. Set in the environment, the
    URLs aren't shown: only how many there are."""
    current = webhooks.settings()
    if current["environment"]:
        current = {**current, "urls": [], "count": len(current["urls"])}
    return jsonify({**current, "hosts": sorted(config.WEBHOOK_HOSTS)})


@bp.route("/api/admin/webhooks", methods=["PUT"])
@auth.admin_required
def admin_webhooks_put():
    """Body: {urls: [...], events: [...]}, either or both."""
    error = webhooks.save_settings(request.get_json(silent=True))
    if error:
        return jsonify({"error": error}), 400
    return admin_webhooks_get()


@bp.route("/api/admin/webhooks/test", methods=["POST"])
@auth.admin_required
def admin_webhooks_test():
    """Posts a test message to every webhook now, and says how each went."""
    current = webhooks.settings()
    if not current["urls"]:
        return jsonify({"error": "No webhooks set."}), 400
    ev = webhooks.event(
        "test", "Test", f"Webhooks work. Events sent: {', '.join(current['events']) or 'none'}.", "good",
    )
    results = webhooks.send(ev)
    return jsonify({"results": [{"host": host, "error": error} for host, error in results]})
