"""Fulcra JSON parsing."""

import json
import re
from datetime import datetime
from typing import Iterator
from unicodedata import category

from .model import (
    ChannelRef,
    DataType,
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


def _timestamp(value: str | None) -> datetime | None:
    if value is None:
        return None
    stamp = datetime.fromisoformat(value)
    if stamp.utcoffset() is None:
        raise ValueError("missing timezone")
    return stamp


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
                    _timestamp(grant.get("created_at")),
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


def parse_records(stdout: str) -> tuple[Record, ...]:
    records = []
    for item in _objects(stdout):
        record_id = item.get("id")
        raw_time = item.get("start_time")
        if not isinstance(record_id, str) or not record_id or not isinstance(raw_time, str):
            continue
        try:
            start_time = datetime.fromisoformat(raw_time)
        except ValueError:
            continue
        if start_time.utcoffset() is None:
            continue
        recipients = item.get("recipients")
        if recipients is not None and (
            not isinstance(recipients, list) or not all(isinstance(r, str) for r in recipients)
        ):
            continue
        try:
            kind = Kind(item.get("kind"))
        except ValueError:
            kind = None
        records.append(Record(
            RecordId(record_id),
            start_time,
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
        arguments = item.get("arguments", {}) if item["event"] == "share.received" else item["arguments"]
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
        share_received = (item["url"] == wake_url and item["event"] == "share.received"
                          and arguments in ({}, None))
        subscriptions.append(WebhookSub(
            WebhookId(item["id"]), item["url"], owned_channel, share_received,
            _timestamp(item.get("expires_at")),
        ))
    return tuple(subscriptions)


def parse_user_info(stdout: str) -> UserId:
    return UserId(_object(stdout)["userid"])


def parse_webhook_id(stdout: str) -> WebhookId:
    webhook_id = _object(stdout)["id"]
    if not isinstance(webhook_id, str):
        raise TypeError("Expected a webhook ID string")
    return WebhookId(webhook_id)
