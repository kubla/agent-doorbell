import fcntl
import json
import os
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import asdict
from datetime import UTC, datetime
from pathlib import Path
from tempfile import NamedTemporaryFile
from typing import TypeVar, cast

from .model import (
    ChannelRef,
    ChannelState,
    ConnectionEnded,
    ConnectionRequest,
    DataType,
    GrantId,
    Kind,
    NewMessage,
    Record,
    RecordId,
    State,
    Status,
    UserId,
    WakeItem,
)


class StateError(Exception):
    pass


T = TypeVar("T")


def _require(value: object, expected: type[T]) -> T:
    if type(value) is not expected:
        raise ValueError
    return cast(T, value)


def _datetime(value: str) -> datetime:
    timestamp = datetime.fromisoformat(value)
    if timestamp.utcoffset() is None:
        raise ValueError
    return timestamp


def _load_item(item: dict) -> WakeItem:
    ref = ChannelRef(
        UserId(_require(item["owner"], str)),
        DataType(_require(item["data_type"], str)),
    )
    match item["type"]:
        case "connection_request":
            return ConnectionRequest(
                GrantId(_require(item["grant_id"], str)),
                _require(item["datashare_id"], str),
                ref,
                _require(item["peer_name"], str),
            )
        case "connection_ended":
            return ConnectionEnded(GrantId(_require(item["grant_id"], str)), ref)
        case "message":
            record = item["record"]
            recipients = record["recipients"]
            return NewMessage(
                ref,
                Record(
                    RecordId(_require(record["id"], str)),
                    _datetime(record["start_time"]),
                    None if record["kind"] is None else Kind(record["kind"]),
                    None if recipients is None else tuple(
                        _require(name, str) for name in _require(recipients, list)
                    ),
                ),
            )
        case _:
            raise ValueError


def _dump_item(item: WakeItem) -> dict:
    fields = asdict(item)
    fields.update(fields.pop("ref"))
    match item:
        case ConnectionRequest():
            fields["type"] = "connection_request"
        case ConnectionEnded():
            fields["type"] = "connection_ended"
        case NewMessage(record=record):
            fields["type"] = "message"
            fields["record"]["start_time"] = record.start_time.isoformat()
    return fields


class Store:
    def __init__(self, state_dir: Path):
        self.state_dir = state_dir
        self.state_path = state_dir / "state.json"
        self.lock_path = state_dir / "lock"
        self.heartbeat_path = state_dir / "heartbeat"

    def load(self) -> State | None:
        """Load schema v1 or report unreadable state (B15)."""
        try:
            raw = json.loads(self.state_path.read_text(encoding="utf-8"))
            if _require(raw["v"], int) != 1:
                raise ValueError
            channels = {}
            for key, channel in _require(raw["channels"], dict).items():
                owner, data_type = key.split("|")
                our_channels = _require(channel["our_channels"], list)
                snapshot = channel.get("our_outboxes_at_request")
                channels[ChannelRef(UserId(owner), DataType(data_type))] = ChannelState(
                    Status(channel["status"]),
                    GrantId(_require(channel["grant_id"], str)),
                    _require(channel["datashare_id"], str),
                    _require(channel["peer_name"], str),
                    tuple(DataType(_require(value, str)) for value in our_channels),
                    _require(channel["has_webhook"], bool),
                    catch_up_from=_datetime(channel["catch_up_from"]) if channel.get("catch_up_from") else None,
                    webhook_id=None if channel.get("webhook_id") is None else _require(channel["webhook_id"], str),
                    our_outboxes_at_request=None if snapshot is None else tuple(
                        DataType(_require(value, str)) for value in _require(snapshot, list)
                    ),
                )
            return State(
                UserId(_require(raw["our_userid"], str)),
                _require(raw["baselined"], bool),
                _datetime(raw["sweep_cursor"]),
                _datetime(raw["last_reconcile"]),
                channels,
                tuple(_load_item(item) for item in _require(raw["pending"], list)),
                {key: _datetime(value) for key, value in _require(raw["seen"], dict).items()},
                raw.get("share_webhook_id"),
            )
        except FileNotFoundError:
            return None
        except (OSError, ValueError, KeyError, TypeError, RecursionError):
            pass
        raise StateError("state.json is unreadable; move it aside to start over")

    def save(self, state: State) -> None:
        raw = {
            "v": 1,
            "our_userid": state.our_userid,
            "baselined": state.baselined,
            "share_webhook_id": state.share_webhook_id,
            "sweep_cursor": state.sweep_cursor.isoformat(),
            "last_reconcile": state.last_reconcile.isoformat(),
            "channels": {
                f"{ref.owner}|{ref.data_type}": {
                    **asdict(channel),
                    "catch_up_from": channel.catch_up_from.isoformat() if channel.catch_up_from else None,
                }
                for ref, channel in state.channels.items()
            },
            "pending": [_dump_item(item) for item in state.pending],
            "seen": {key: timestamp.isoformat() for key, timestamp in state.seen.items()},
        }
        self._write_atomic(self.state_path, json.dumps(raw))

    def _write_atomic(self, path: Path, content: str) -> None:
        self.state_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
        file = NamedTemporaryFile(
            mode="w", encoding="utf-8", dir=self.state_dir, delete=False
        )
        temp_path = Path(file.name)
        try:
            with file:
                file.write(content)
                file.flush()
                os.fsync(file.fileno())
            os.replace(temp_path, path)
        finally:
            temp_path.unlink(missing_ok=True)

    @contextmanager
    def lock(self) -> Iterator[bool]:
        self.state_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
        with os.fdopen(os.open(self.lock_path, os.O_WRONLY | os.O_CREAT, 0o600), "w") as file:
            try:
                fcntl.flock(file, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                yield False
                return
            try:
                yield True
            finally:
                fcntl.flock(file, fcntl.LOCK_UN)

    def write_heartbeat(self, now: datetime, ok: bool) -> None:
        timestamp = now.astimezone(UTC).isoformat().replace("+00:00", "Z")
        status = "ok" if ok else "failed"
        self._write_atomic(self.heartbeat_path, f"{timestamp} {status}\n")

    def heartbeat_age(self, now: datetime) -> float | None:
        try:
            content = self.heartbeat_path.read_text(encoding="utf-8")
        except FileNotFoundError:
            return None
        timestamp, _ = content.split()
        return (now - _datetime(timestamp)).total_seconds()
