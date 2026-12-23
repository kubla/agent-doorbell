"""Domain types."""

from dataclasses import dataclass
from datetime import datetime
from enum import StrEnum
from pathlib import Path
from typing import Generic, Literal, Mapping, NewType, TypeVar

UserId = NewType("UserId", str)
DataType = NewType("DataType", str)
GrantId = NewType("GrantId", str)
RecordId = NewType("RecordId", str)
WebhookId = NewType("WebhookId", str)


class Kind(StrEnum):
    MESSAGE = "message"
    REPLY = "reply"
    ACK = "ack"


class Status(StrEnum):
    WANTS_TO_CONNECT = "wants_to_connect"
    CONNECTED = "connected"
    ENDED = "ended"


@dataclass(frozen=True)
class ChannelRef:
    owner: UserId
    data_type: DataType


@dataclass(frozen=True)
class IncomingShare:
    ref: ChannelRef
    grant_id: GrantId
    datashare_id: str
    peer_name: str
    share_name: str
    created_at: datetime | None = None


@dataclass(frozen=True)
class OutgoingShare:
    data_type: DataType
    allowed: frozenset[UserId]


@dataclass(frozen=True)
class OwnRecord:
    id: RecordId
    in_reply_to: RecordId | None


@dataclass(frozen=True)
class Record:
    id: RecordId
    start_time: datetime
    kind: Kind | None
    recipients: tuple[str, ...] | None


@dataclass(frozen=True)
class WebhookSub:
    id: WebhookId
    url: str
    owned_channel: ChannelRef | None
    share_received: bool = False
    expires_at: datetime | None = None


@dataclass(frozen=True)
class ChannelState:
    status: Status
    grant_id: GrantId
    datashare_id: str
    peer_name: str
    our_channels: tuple[DataType, ...]
    has_webhook: bool
    our_outboxes_at_request: tuple[DataType, ...] | None = None
    catch_up_from: datetime | None = None
    webhook_id: WebhookId | None = None


@dataclass(frozen=True)
class ConnectionRequest:
    grant_id: GrantId
    datashare_id: str
    ref: ChannelRef
    peer_name: str

    @property
    def key(self) -> str:
        return f"request:{self.grant_id}"


@dataclass(frozen=True)
class ConnectionEnded:
    grant_id: GrantId
    ref: ChannelRef

    @property
    def key(self) -> str:
        return f"ended:{self.grant_id}"


@dataclass(frozen=True)
class NewMessage:
    ref: ChannelRef
    record: Record

    @property
    def key(self) -> str:
        return message_key(self.ref, self.record.id)


def message_key(ref: ChannelRef, record_id: str) -> str:
    return f"message:{ref.owner}|{ref.data_type}|{record_id}"


WakeItem = ConnectionRequest | ConnectionEnded | NewMessage


@dataclass(frozen=True)
class State:
    our_userid: UserId
    baselined: bool
    sweep_cursor: datetime
    last_reconcile: datetime
    channels: Mapping[ChannelRef, ChannelState]
    pending: tuple[WakeItem, ...]
    seen: Mapping[str, datetime]
    share_webhook_id: WebhookId | None = None


class Secret:
    __slots__ = ("_value",)

    def __init__(self, value: str):
        self._value = value

    def __repr__(self) -> str:
        return "<redacted>"

    __str__ = __repr__

    def reveal(self) -> str:
        return self._value


@dataclass(frozen=True)
class Config:
    wake_url: str
    auth: Literal["github-hmac", "bearer"]
    secret: Secret
    agent_names: tuple[str, ...]
    pins: frozenset[ChannelRef]
    fulcra_cmd: tuple[str, ...]
    state_dir: Path
    sweep_interval_s: int
    require_completion: bool = False
    share_events: bool = False
    peers_only: bool = False
    include_unaddressed: bool = True


T = TypeVar("T")


@dataclass(frozen=True)
class Ok(Generic[T]):
    value: T


@dataclass(frozen=True)
class Failed:
    kind: Literal["timeout", "exit", "parse", "missing"]
    detail: str
    stderr: str = ""


Result = Ok[T] | Failed
