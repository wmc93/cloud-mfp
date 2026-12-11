"""Outgoing webhooks, signed with HMAC-SHA256.

Header ``X-MFP-Signature: sha256=<hex>`` is the HMAC of the raw body with the webhook's secret;
``X-MFP-Event`` carries the event name. Receivers should verify the signature before trusting the body.
"""
from __future__ import annotations

import hashlib
import hmac
import json
import logging

import httpx

log = logging.getLogger(__name__)

EVENTS = ["job.updated", "scan.completed", "device.status", "ink.low", "device.online", "device.offline",
          "maintenance"]


def sign(secret: str, body: bytes) -> str:
    return "sha256=" + hmac.new(secret.encode(), body, hashlib.sha256).hexdigest()


def matches(subscribed: str, event: str) -> bool:
    wanted = [e.strip() for e in subscribed.split(",") if e.strip()]
    return "*" in wanted or event in wanted or any(event.startswith(w.rstrip("*")) for w in wanted if w.endswith("*"))


async def deliver(hooks: list[dict], event: str, payload: dict, client: httpx.AsyncClient | None = None) -> list[dict]:
    """POST the event to every matching hook. Returns one result per attempted hook."""
    body = json.dumps({"event": event, "data": payload}, ensure_ascii=False).encode()
    results = []
    own = client is None
    client = client or httpx.AsyncClient(timeout=10)
    try:
        for hook in hooks:
            if not matches(hook["events"], event):
                continue
            headers = {"Content-Type": "application/json", "X-MFP-Event": event,
                       "X-MFP-Signature": sign(hook["secret"], body)}
            try:
                resp = await client.post(hook["url"], content=body, headers=headers)
                results.append({"id": hook["id"], "status": resp.status_code})
            except httpx.HTTPError as exc:
                log.warning("webhook %s failed: %s", hook["url"], exc)
                results.append({"id": hook["id"], "error": str(exc)})
    finally:
        if own:
            await client.aclose()
    return results
