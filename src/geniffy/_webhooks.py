"""Checking a webhook delivery: that Geniffy sent it, signed with your webhook's secret, a moment ago."""
from __future__ import annotations

import hashlib
import hmac
import json
import re
import time
from typing import Optional, Union

from ._errors import WebhookSignatureError
from ._types import WebhookEvent

TOLERANCE = 300                     # seconds a delivery's signature stays good: an old one sent again is refused
_STAMP = re.compile(r"[0-9]{1,12}")
_HEX = re.compile(r"[0-9a-fA-F]{64}")


def verify_webhook(payload: Union[str, bytes, bytearray, memoryview], signature: Optional[str], secret: str, *,
                   tolerance: float = TOLERANCE, now: Optional[float] = None) -> WebhookEvent:
    """The event a delivery carries, once its Geniffy-Signature header proves Geniffy sent it, signed with this
    webhook's secret, at most `tolerance` seconds ago (5 minutes; 0 skips that check). Pass the body exactly as it
    arrived, before any JSON parsing: a body parsed and written out again no longer matches. Anything else raises
    WebhookSignatureError: answer it 400 and do nothing with it.

        @app.post("/geniffy")
        async def geniffy(request: Request):
            event = verify_webhook(await request.body(), request.headers.get("Geniffy-Signature"), SECRET)
            if event.type == "source.learned":
                ...                                 # event.source, event.space
            return Response(status_code=204)
    """
    key = str(secret or "").strip()
    if not key:
        raise WebhookSignatureError("No secret given: pass the whsec_ secret shown when the webhook was made.")
    raw = payload.encode("utf-8") if isinstance(payload, str) else bytes(payload)
    stamp, signed = "", []
    for part in str(signature or "").split(","):
        name, _, value = part.strip().partition("=")
        if name == "t" and not stamp:
            stamp = value
        elif name == "v1" and _HEX.fullmatch(value):
            signed.append(value.lower())
    if not _STAMP.fullmatch(stamp) or not signed:
        raise WebhookSignatureError("No Geniffy-Signature header, or not one Geniffy wrote (t=...,v1=...).")
    want = hmac.new(key.encode("utf-8"), stamp.encode("ascii") + b"." + raw, hashlib.sha256).hexdigest()
    if not any(hmac.compare_digest(want, one) for one in signed):
        raise WebhookSignatureError("The signature doesn't match. Check the secret is this webhook's, and pass the body "
                                    "exactly as it arrived, before parsing it.")
    if tolerance and abs((time.time() if now is None else now) - int(stamp)) > tolerance:
        raise WebhookSignatureError(f"Signed more than {int(tolerance)} seconds ago: an old delivery sent again, or a "
                                    "clock that is off.")
    try:
        data = json.loads(raw.decode("utf-8"))
    except ValueError:
        raise WebhookSignatureError("The body isn't JSON.") from None
    if not isinstance(data, dict) or not isinstance(data.get("type"), str):
        raise WebhookSignatureError("The body isn't a Geniffy event.")
    return WebhookEvent.from_json(data)
