"""Stream Chat calls. The bridge uses message_text, which only GETs."""

import base64
import hashlib
import hmac
import json
import os
import urllib.error
import urllib.parse
import urllib.request


def message_text(message_id: str) -> str | None:
    """Return the message text, or None when Stream has no such message."""
    try:
        payload = call("GET", f"messages/{urllib.parse.quote(message_id, safe='')}")
    except urllib.error.HTTPError as error:
        if error.code == 404:
            return None
        raise
    message = payload.get("message") if isinstance(payload, dict) else None
    if not isinstance(message, dict):
        return None
    if message.get("type") == "deleted" or message.get("deleted_at"):
        return None
    text = message.get("text")
    if not isinstance(text, str):
        return None
    return text


def call(method: str, path: str, body: dict | None = None) -> dict:
    key = os.environ.get("STREAM_API_KEY", "")
    secret = os.environ.get("STREAM_API_SECRET", "")
    if not key or not secret:
        raise RuntimeError("STREAM_API_KEY and STREAM_API_SECRET are required")
    base = os.environ.get("STREAM_API_URL", "https://chat.stream-io-api.com").rstrip("/")
    query = urllib.parse.urlencode({"api_key": key})
    data = None if body is None else json.dumps(body).encode()
    request = urllib.request.Request(
        f"{base}/{path}?{query}",
        data=data,
        headers={
            "Authorization": server_token(secret),
            "stream-auth-type": "jwt",
            "Content-Type": "application/json",
        },
        method=method,
    )
    with urllib.request.urlopen(request, timeout=30) as response:
        payload = json.loads(response.read().decode() or "null")
    if not isinstance(payload, dict):
        raise RuntimeError("stream response")
    return payload


def server_token(secret: str) -> str:
    """Server JWT, the same claim the Stream Chat server SDK signs."""
    header = _b64(json.dumps({"typ": "JWT", "alg": "HS256"}, separators=(",", ":")).encode())
    body = _b64(json.dumps({"server": True}, separators=(",", ":")).encode())
    signing = header + b"." + body
    signature = _b64(hmac.new(secret.encode(), signing, hashlib.sha256).digest())
    return (signing + b"." + signature).decode()


def _b64(data: bytes) -> bytes:
    return base64.urlsafe_b64encode(data).rstrip(b"=")
