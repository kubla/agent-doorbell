"""Allowlisted Fulcra calls."""

import json
import re
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import TypeVar

from . import parse
from . import proc
from .model import (
    ChannelRef,
    DataType,
    Failed,
    IncomingShare,
    Ok,
    OutgoingShare,
    OwnRecord,
    Record,
    Result,
    Secret,
    UserId,
    WebhookId,
    WebhookSub,
)


@dataclass(frozen=True)
class ListIncoming:
    pass


@dataclass(frozen=True)
class ListOutgoing:
    pass


@dataclass(frozen=True)
class UserInfo:
    pass


@dataclass(frozen=True)
class WebhookList:
    pass


@dataclass(frozen=True)
class GetRecords:
    data_type: DataType
    start: datetime
    end: datetime
    user_id: UserId | None


@dataclass(frozen=True)
class WebhookCreate:
    ref: ChannelRef | None
    url: str
    secret: Secret


FulcraCall = ListIncoming | ListOutgoing | UserInfo | WebhookList | GetRecords | WebhookCreate
WRITE_CALLS = (WebhookCreate,)
ATTEMPT_TIMEOUT_S = 8.0
T = TypeVar("T")


def _utc(value: datetime) -> str:
    return value.astimezone(UTC).isoformat(timespec="seconds").replace("+00:00", "Z")


def _stderr_tail(stderr: str, secret: str = "") -> str:
    if secret:
        stderr = stderr.replace(secret, "<redacted>")
    stderr = " ".join(stderr.split())
    stderr = re.sub(r"https?://\S+", "<url>", stderr, flags=re.IGNORECASE)
    stderr = re.sub(r"\bBearer \S+", "<redacted>", stderr, flags=re.IGNORECASE)
    stderr = re.sub(r"[A-Za-z0-9_.=+/\-]{24,}", "<redacted>", stderr)
    return stderr[-200:]


def _argv(call: FulcraCall) -> list[str]:
    match call:
        case ListIncoming():
            return ["share", "list-incoming"]
        case ListOutgoing():
            return ["share", "list-outgoing"]
        case UserInfo():
            return ["user-info"]
        case WebhookList():
            return ["webhook", "list"]
        case GetRecords(data_type, start, end, user_id):
            args = ["get-records", data_type, _utc(start), _utc(end)]
            if user_id is not None:
                args.extend(["--user-id", user_id])
            return args
        case WebhookCreate(None, url, secret):
            return ["webhook", "create", "--event", "share.received", "--url", url,
                    "--secret", secret.reveal(), "--arguments", "{}"]
        case WebhookCreate(ref, url, secret):
            return [
                "webhook", "create", "--event", "record.write", "--url", url,
                "--secret", secret.reveal(), "--arguments",
                json.dumps({"fulcra_userid": ref.owner, "data_types": [ref.data_type]}),
            ]
    raise TypeError("Unsupported Fulcra call")


class WriteForbidden(Exception):
    pass


class Fulcra:
    def __init__(
        self,
        cmd: tuple[str, ...],
        read_only: bool = False,
        grace_s: float = 5.0,
        attempt_timeout_s: float = ATTEMPT_TIMEOUT_S,
        *,
        log: Callable[..., None] = lambda event, **fields: None,
    ):
        self._cmd = cmd
        self._read_only = read_only
        self._grace_s = grace_s
        self._attempt_timeout_s = attempt_timeout_s
        self._log = log

    def run(self, call: FulcraCall) -> Result[str]:
        result = self._attempt(call)
        if not isinstance(call, WRITE_CALLS) and isinstance(result, Failed) and result.kind in ("exit", "timeout"):
            self._log("fulcra_retry", call=type(call).__name__, kind=result.kind)
            return self._attempt(call)
        return result

    def _attempt(self, call: FulcraCall) -> Result[str]:
        name = type(call).__name__
        if self._read_only and isinstance(call, WRITE_CALLS):
            raise WriteForbidden(name)
        result = proc.run_group(
            self._cmd + tuple(_argv(call)),
            self._attempt_timeout_s,
            self._grace_s,
        )
        if result.timed_out:
            return Failed("timeout", name)
        if result.returncode is None:
            return Failed("missing", name)
        if result.returncode:
            secret = call.secret.reveal() if isinstance(call, WebhookCreate) else ""
            return Failed("exit", f"{name} exit {result.returncode}", stderr=_stderr_tail(result.stderr, secret))
        return Ok(result.stdout)

    def _parse(self, call: FulcraCall, parser: Callable[[str], T]) -> Result[T]:
        result = self.run(call)
        if isinstance(result, Failed):
            return result
        try:
            return Ok(parser(result.value))
        except (ValueError, KeyError, TypeError):
            return Failed("parse", type(call).__name__)

    def list_incoming(self) -> Result[tuple[IncomingShare, ...]]:
        return self._parse(ListIncoming(), parse.parse_incoming)

    def list_outgoing(self) -> Result[tuple[OutgoingShare, ...]]:
        return self._parse(ListOutgoing(), parse.parse_outgoing)

    def user_info(self) -> Result[UserId]:
        return self._parse(UserInfo(), parse.parse_user_info)

    def webhook_list(self, wake_url: str) -> Result[tuple[WebhookSub, ...]]:
        return self._parse(WebhookList(), lambda stdout: parse.parse_webhooks(stdout, wake_url))

    def get_records(self, ref: ChannelRef, start: datetime, end: datetime) -> Result[tuple[Record, ...]]:
        return self._parse(GetRecords(ref.data_type, start, end, ref.owner), parse.parse_records)

    def get_own_records(self, data_type: DataType, start: datetime, end: datetime) -> Result[tuple[OwnRecord, ...]]:
        return self._parse(GetRecords(data_type, start, end, None), parse.parse_own_records)

    def webhook_create(self, ref: ChannelRef | None, url: str, secret: Secret) -> Result[WebhookId]:
        return self._parse(WebhookCreate(ref, url, secret), parse.parse_webhook_id)
