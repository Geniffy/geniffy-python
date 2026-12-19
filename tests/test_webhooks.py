"""Webhooks: made, listed, pinged and deleted through the API, and a delivery checked where it lands."""
from __future__ import annotations

import asyncio
import json

import httpx
import pytest

import geniffy
from geniffy import (AsyncGeniffy, AuthenticationError, BadRequestError, Geniffy, Webhook, WebhookDelivery,
                     WebhookEvent, WebhookSignatureError, verify_webhook)

KEY = "gnf_live_" + "k" * 43

# The server signs with this exactly (its tests check the same vector), and so does the TypeScript SDK's verifyWebhook.
VECTOR = {
    "secret": "whsec_test_0123456789",
    "t": 1797650400,
    "body": '{"id":"evt_0123456789abcdef01234567","type":"source.learned","created_at":"2026-12-19T03:20:00Z",'
            '"data":{"space":null,"source":{"id":"src_1","status":"learned"}}}',
    "signature": "t=1797650400,v1=335157aae34d06cb3c2201655cf0cb68beff20fbddaca4c11efa174d6cd2424b",
}
HOOK = {"id": 7, "url": "https://example.com/geniffy", "events": ["source.learned", "source.failed"],
        "description": "", "created_at": "2026-12-19T03:20:00Z", "delivered_at": None, "failing_since": None,
        "last_error": None, "disabled_at": None}


@pytest.fixture(autouse=True)
def no_sleep(monkeypatch):
    monkeypatch.setattr(geniffy._client.time, "sleep", lambda s: None)
    monkeypatch.delenv("GENIFFY_BASE_URL", raising=False)


def api():
    """A fake API with the five webhook routes, and every request it was sent."""
    seen = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        path, method = request.url.path, request.method
        if (method, path) == ("POST", "/v1/webhooks"):
            sent = json.loads(request.content)
            if not sent["url"].startswith("https://"):
                return httpx.Response(422, json={"error": {"code": "bad_url", "message": "Use an https address."}})
            return httpx.Response(201, json={**HOOK, "url": sent["url"], "events": sent.get("events", HOOK["events"]),
                                             "description": sent.get("description", ""), "secret": "whsec_abc"})
        if (method, path) == ("GET", "/v1/webhooks"):
            return httpx.Response(200, json={"webhooks": [HOOK]})
        if (method, path) == ("DELETE", "/v1/webhooks/7"):
            return httpx.Response(200, json={"id": 7, "deleted": True})
        if (method, path) == ("POST", "/v1/webhooks/7/test"):
            return httpx.Response(200, json={"id": "evt_1", "delivered": True, "status": 204, "error": None, "ms": 80})
        if (method, path) == ("GET", "/v1/webhooks/7/deliveries"):
            return httpx.Response(200, json={"deliveries": [
                {"id": "evt_2", "event": "source.failed", "source_id": "src_9", "space": "customer_1042",
                 "created_at": "2026-12-19T03:21:00Z", "attempts": 2, "status": 503, "error": "Answered 503.", "ms": 30,
                 "delivered_at": None, "gave_up_at": None, "next_at": "2026-12-19T03:26:00Z"}]})
        return httpx.Response(404, json={"error": {"code": "not_found", "message": "No webhook of yours has that id."}})
    return handler, seen


def test_a_webhook_is_made_listed_pinged_and_deleted_with_its_secret_shown_once():
    handler, seen = api()
    g = Geniffy(api_key=KEY, http_client=httpx.Client(transport=httpx.MockTransport(handler)))
    hook = g.webhooks.create("https://example.com/geniffy", events="source.learned", description="Pipeline")
    assert isinstance(hook, Webhook) and hook.secret == "whsec_abc" and hook.events == ["source.learned"]
    assert json.loads(seen[-1].content) == {"url": "https://example.com/geniffy", "events": ["source.learned"],
                                            "description": "Pipeline"}
    g.webhooks.create("https://example.com/both")
    assert json.loads(seen[-1].content) == {"url": "https://example.com/both"}, "both events unless told"
    (listed,) = g.webhooks.list()
    assert (listed.id, listed.secret, listed.disabled_at) == (7, None, None)
    assert g.webhooks.test(7) == {"id": "evt_1", "delivered": True, "status": 204, "error": None, "ms": 80}
    (d,) = g.webhooks.deliveries(7, limit=5)
    assert isinstance(d, WebhookDelivery) and (d.event, d.attempts, d.status, d.space) == (
        "source.failed", 2, 503, "customer_1042")
    assert seen[-1].url.params["limit"] == "5"
    assert g.webhooks.delete(7) is None and seen[-1].method == "DELETE"
    with pytest.raises(BadRequestError, match="https"):
        g.webhooks.create("http://example.com/geniffy")
    posts = [r for r in seen if r.method == "POST" and r.url.path == "/v1/webhooks"]
    assert len(posts) == 3, "making a webhook is never sent twice by a retry"


def test_a_key_limited_to_one_user_is_told_why_it_reaches_no_webhooks():
    def handler(request):
        return httpx.Response(403, json={"error": {"code": "out_of_scope", "message": "A key limited to one user "
                                                   "can't see or make webhooks: they tell about every space of your "
                                                   "account."}})
    g = Geniffy(api_key=KEY, http_client=httpx.Client(transport=httpx.MockTransport(handler)))
    with pytest.raises(AuthenticationError, match="every space") as e:
        g.webhooks.list()
    assert e.value.code == "out_of_scope"


def test_the_async_client_has_the_same_webhooks():
    handler, seen = api()

    async def go():
        async with AsyncGeniffy(api_key=KEY, http_client=httpx.AsyncClient(transport=httpx.MockTransport(handler))) as g:
            hook = await g.webhooks.create("https://example.com/geniffy")
            listed = await g.webhooks.list()
            ping = await g.webhooks.test(hook.id)
            got = await g.webhooks.deliveries(hook.id)
            await g.webhooks.delete(hook.id)
            return hook, listed, ping, got
    hook, listed, ping, got = asyncio.run(go())
    assert hook.secret == "whsec_abc" and [w.id for w in listed] == [7] and ping["delivered"] is True
    assert [d.id for d in got] == ["evt_2"] and [r.method for r in seen][-1] == "DELETE"


# ── where a delivery lands ────────────────────────────────────────────────────
def test_a_delivery_signed_by_geniffy_is_read_and_its_source_comes_with_it():
    event = verify_webhook(VECTOR["body"].encode(), VECTOR["signature"], VECTOR["secret"], now=VECTOR["t"] + 30)
    assert isinstance(event, WebhookEvent)
    assert (event.id, event.type, event.created_at, event.space) == (
        "evt_0123456789abcdef01234567", "source.learned", "2026-12-19T03:20:00Z", None)
    assert event.source is not None and (event.source.id, event.source.status, event.source.done) == (
        "src_1", "learned", True)
    assert verify_webhook(VECTOR["body"], VECTOR["signature"], f"  {VECTOR['secret']}\n", now=VECTOR["t"]).id, \
        "a str body, and a secret read from a file with its newline"
    both = f"t={VECTOR['t']},v1={'0' * 64},{VECTOR['signature'].split(',')[1]}"
    assert verify_webhook(VECTOR["body"], both, VECTOR["secret"], now=VECTOR["t"]).type == "source.learned", \
        "any one v1 that matches will do"
    assert verify_webhook(VECTOR["body"], VECTOR["signature"], VECTOR["secret"], tolerance=0).id, "0: no time check"


@pytest.mark.parametrize("body, signature, secret, said", [
    (VECTOR["body"], VECTOR["signature"], "whsec_someone_else", "doesn't match"),
    (VECTOR["body"].replace("learned", "failed"), VECTOR["signature"], VECTOR["secret"], "doesn't match"),
    (json.dumps(json.loads(VECTOR["body"])), VECTOR["signature"], VECTOR["secret"], "doesn't match"),
    (VECTOR["body"], None, VECTOR["secret"], "No Geniffy-Signature"),
    (VECTOR["body"], "", VECTOR["secret"], "No Geniffy-Signature"),
    (VECTOR["body"], "v1=" + "a" * 64, VECTOR["secret"], "No Geniffy-Signature"),
    (VECTOR["body"], f"t={VECTOR['t']}", VECTOR["secret"], "No Geniffy-Signature"),
    (VECTOR["body"], f"t=²,v1={'a' * 64}", VECTOR["secret"], "No Geniffy-Signature"),
    (VECTOR["body"], f"t={VECTOR['t']},v1=ünïcode", VECTOR["secret"], "No Geniffy-Signature"),
    (VECTOR["body"], VECTOR["signature"], "", "No secret"),
])
def test_a_delivery_geniffy_did_not_sign_with_this_secret_is_refused(body, signature, secret, said):
    with pytest.raises(WebhookSignatureError, match=said):
        verify_webhook(body, signature, secret, now=VECTOR["t"])


def test_an_old_delivery_sent_again_is_refused_after_five_minutes():
    verify_webhook(VECTOR["body"], VECTOR["signature"], VECTOR["secret"], now=VECTOR["t"] + 299)
    with pytest.raises(WebhookSignatureError, match="300 seconds ago"):
        verify_webhook(VECTOR["body"], VECTOR["signature"], VECTOR["secret"], now=VECTOR["t"] + 301)
    with pytest.raises(WebhookSignatureError, match="clock"):
        verify_webhook(VECTOR["body"], VECTOR["signature"], VECTOR["secret"], now=VECTOR["t"] - 400)
    with pytest.raises(WebhookSignatureError, match="60 seconds ago"):
        verify_webhook(VECTOR["body"], VECTOR["signature"], VECTOR["secret"], now=VECTOR["t"] + 61, tolerance=60)


def test_a_signed_body_that_is_not_an_event_is_refused():
    import hashlib
    import hmac
    for body in ("not json", "[1, 2]", '{"id": "evt_1"}'):
        mac = hmac.new(b"whsec_x", f"{VECTOR['t']}.{body}".encode(), hashlib.sha256).hexdigest()
        with pytest.raises(WebhookSignatureError, match="JSON|event"):
            verify_webhook(body, f"t={VECTOR['t']},v1={mac}", "whsec_x", now=VECTOR["t"])
