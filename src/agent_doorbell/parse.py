"""Fulcra JSON parsing."""

import json
import re
from datetime import datetime
from typing import Iterator
from unicodedata import category

from .model import (
    ChannelRef,
    DataType,
    DataUpdatesResult,
    GrantId,
    IncomingShare,
    Kind,
    OutgoingShare,
    OwnRecord,
    Record,
    RecordId,
    UserId,
    WebhookId,
    WebhookSub,
)


def _object(stdout: str) -> dict:
    try:
        value = json.loads(stdout)
    except ValueError:
        pass
    else:
        if isinstance(value, dict):
            return value
    raise ValueError("Expected a JSON object")


def _objects(stdout: str) -> Iterator[dict]:
    for line in stdout.split("\n"):
        if line.strip():
            yield _object(line)


def is_event_type(s: str) -> bool:
    return re.fullmatch(r"Event/[0-9a-f-]{36}", s) is not None


def parse_incoming(stdout: str) -> tuple[IncomingShare, ...]:
    """Parse user Event channels (B1, B3)."""
    shares = []
    for grant in _objects(stdout):
        if grant["grant_type"] != "user":
            continue
        for data_type in grant["fulcra_data_types"]:
            if is_event_type(data_type):
                peer_name = "".join(
                    char for char in grant["sharing_fulcra_user_name"]
                    if category(char) != "Cc"
                )[:80]
                shares.append(IncomingShare(
                    ChannelRef(UserId(grant["sharing_fulcra_userid"]), DataType(data_type)),
                    GrantId(grant["grant_id"]),
                    grant["datashare_id"],
                    peer_name,
                    grant["datashare_name"],
                ))
    return tuple(shares)


def parse_outgoing(stdout: str) -> tuple[OutgoingShare, ...]:
    return tuple(
        OutgoingShare(
            DataType(data_type),
            frozenset(UserId(p["allowed_fulcra_userid"]) for p in share["permissions"]),
        )
        for share in _objects(stdout)
        for data_type in share["fulcra_data_types"]
        if is_event_type(data_type)
    )


def parse_data_updates(stdout: str) -> DataUpdatesResult:
    updates = {}
    skipped = []
    for user_id, peer in _object(stdout)["shared"].items():
        owner = UserId(user_id)
        if isinstance(peer, dict) and "data_types" not in peer and "error" in peer:
            error = peer["error"]
            skipped.append((owner, error if isinstance(error, str) else "unknown"))
            continue
        updates[owner] = frozenset(
            DataType(data_type) for data_type, count in peer["data_types"].items()
            if count > 0
        )
    return DataUpdatesResult(updates, tuple(skipped))


def parse_records(stdout: str) -> tuple[Record, ...]:
    records = []
    for item in _objects(stdout):
        try:
            kind = Kind(item.get("kind"))
        except ValueError:
            kind = None
        recipients = item.get("recipients")
        records.append(Record(
            RecordId(item["id"]),
            datetime.fromisoformat(item["start_time"]),
            kind,
            tuple(recipients) if recipients is not None else None,
        ))
    return tuple(records)


def parse_own_records(stdout: str) -> tuple[OwnRecord, ...]:
    records = []
    for item in _objects(stdout):
        reply_to = item.get("in_reply_to")
        records.append(OwnRecord(
            RecordId(item["id"]),
            RecordId(reply_to) if reply_to is not None else None,
        ))
    return tuple(records)


def parse_webhooks(stdout: str, wake_url: str) -> tuple[WebhookSub, ...]:
    subscriptions = []
    for item in _objects(stdout):
        arguments = item["arguments"]
        owned_channel = None
        if (
            item["url"] == wake_url
            and item["event"] == "record.write"
            and isinstance(arguments, dict)
            and arguments.keys() == {"fulcra_userid", "data_types"}
        ):
            data_types = arguments["data_types"]
            if (
                isinstance(data_types, list)
                and len(data_types) == 1
                and isinstance(data_types[0], str)
                and is_event_type(data_types[0])
            ):
                owned_channel = ChannelRef(UserId(arguments["fulcra_userid"]), DataType(data_types[0]))
        subscriptions.append(WebhookSub(WebhookId(item["id"]), item["url"], owned_channel))
    return tuple(subscriptions)


def parse_user_info(stdout: str) -> UserId:
    return UserId(_object(stdout)["userid"])


def parse_webhook_id(stdout: str) -> WebhookId:
    webhook_id = _object(stdout)["id"]
    if not isinstance(webhook_id, str):
        raise TypeError("Expected a webhook ID string")
    return WebhookId(webhook_id)
