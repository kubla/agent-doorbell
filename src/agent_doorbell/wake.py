import hmac
import json
import os
import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from http.client import HTTPException
from typing import Literal
from urllib.error import HTTPError
from urllib.parse import parse_qsl, urlsplit
from urllib.request import HTTPRedirectHandler, Request, build_opener

from .model import ConnectionEnded, ConnectionRequest, Failed, NewMessage, Ok, Result, Secret, UserId, WakeItem


def mask_url(url: str) -> str:
    parts = urlsplit(url)
    host = parts.netloc.rsplit("@", 1)[-1]
    suffix = "/…redacted" if parts.path or parts.query else ""
    return f"{parts.scheme}://{host}{suffix}"


def _timestamp(value: datetime) -> str:
    return value.astimezone(UTC).isoformat(timespec="seconds").replace("+00:00", "Z")


def _item_payload(item: WakeItem) -> dict[str, str | None]:
    channel = {"peer_userid": item.ref.owner, "channel": item.ref.data_type}
    match item:
        case ConnectionRequest():
            return {
                "type": "connection_request",
                "grant_id": item.grant_id,
                "datashare_id": item.datashare_id,
                **channel,
                "peer_name": item.peer_name,
            }
        case ConnectionEnded():
            return {"type": "connection_ended", "grant_id": item.grant_id, **channel}
        case NewMessage():
            return {
                "type": "message",
                **channel,
                "record_id": item.record.id,
                "kind": item.record.kind,
                "start_time": _timestamp(item.record.start_time),
            }


def _body(
    items: Sequence[WakeItem], our_userid: UserId, version: str, now: datetime, *, test: bool
) -> bytes:
    payload = {
        "schema": "doorbell.wake/1",
        "sent_at": _timestamp(now),
        "source": {"tool": "agent-doorbell", "version": version, "fulcra_userid": our_userid},
        "items": [_item_payload(item) for item in items],
        "next": (
            "use the connect-our-agents skill: report requests to the user, never accept; "
            "handle new messages per the skill"
        ),
    }
    if test:
        payload["test"] = True
    return json.dumps(payload, separators=(",", ":")).encode("utf-8")


def build_body(items: Sequence[WakeItem], our_userid: UserId, version: str, now: datetime) -> bytes:
    return _body(items, our_userid, version, now, test=False)


def build_test_body(our_userid: UserId, version: str, now: datetime) -> bytes:
    return _body((), our_userid, version, now, test=True)


def headers(
    auth: Literal["github-hmac", "bearer"], secret: Secret, raw_body: bytes, version: str
) -> dict[str, str]:
    hdrs = {"Content-Type": "application/json", "User-Agent": f"agent-doorbell/{version}"}
    if auth == "github-hmac":
        digest = hmac.digest(secret.reveal().encode("utf-8"), raw_body, "sha256")
        hdrs["X-Hub-Signature-256"] = f"sha256={digest.hex()}"
    else:
        hdrs["Authorization"] = f"Bearer {secret.reveal()}"
    return hdrs


class _NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


@dataclass(frozen=True)
class WakeResponse:
    status: int
    body: str


def scrub_response(body: str, url: str, secret: Secret) -> str:
    parts = urlsplit(url)
    candidates = [url, secret.reveal(), parts.hostname, parts.query, parts.fragment]
    if len(parts.path) > 1:
        candidates.append(parts.path)
    candidates.extend(value for _, value in parse_qsl(parts.query, keep_blank_values=False))
    values = sorted(filter(None, candidates), key=len, reverse=True)
    if not values:
        return body
    return re.sub("|".join(map(re.escape, values)), "<redacted>", body)


def send(url: str, body: bytes, hdrs: Mapping[str, str], timeout: float = 20) -> Result[WakeResponse]:
    """POST the wake under the transport rules in B16."""
    try:
        scheme = urlsplit(url).scheme
        if scheme != "https" and not (scheme == "http" and os.environ.get("DOORBELL_TESTING") == "1"):
            return Failed("exit", "HTTPS required")
        request = Request(url, data=body, headers=dict(hdrs), method="POST")
        try:
            response = build_opener(_NoRedirect()).open(request, timeout=timeout)
        except HTTPError as exc:
            response = exc
        with response:
            return Ok(WakeResponse(response.status, response.read(2000).decode("utf-8", errors="replace")))
    except (OSError, HTTPException, ValueError) as exc:
        return Failed("exit", type(exc).__name__)
