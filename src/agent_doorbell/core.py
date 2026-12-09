from collections.abc import Iterable, Mapping, Sequence
from dataclasses import replace
from datetime import datetime, timedelta

from .model import (
    ChannelRef,
    ChannelState,
    ConnectionEnded,
    ConnectionRequest,
    DataType,
    IncomingShare,
    Kind,
    NewMessage,
    OutgoingShare,
    OwnRecord,
    Record,
    State,
    Status,
    UserId,
    WakeItem,
    WebhookSub,
)

PREFIXES = ("connect-our-agents", "connect-agents-with-anyone")


def candidates(
    shares: Sequence[IncomingShare], pins: frozenset[ChannelRef]
) -> tuple[IncomingShare, ...]:
    return tuple(
        share for share in shares
        if share.share_name.startswith(PREFIXES) or share.ref in pins
    )


def derive_channels(
    prev: Mapping[ChannelRef, ChannelState],
    cands: Iterable[IncomingShare],
    outgoing: Sequence[OutgoingShare],
    pins: frozenset[ChannelRef],
) -> dict[ChannelRef, ChannelState]:
    cands = tuple(cands)
    established = pins | {ref for ref, prior in prev.items() if prior.status == Status.CONNECTED}
    established_owners = {cand.ref.owner for cand in cands if cand.ref in established}
    channels = {}
    for cand in cands:
        our_channels = tuple(sorted(
            share.data_type for share in outgoing if cand.ref.owner in share.allowed
        ))
        prior = prev.get(cand.ref)
        current = set(our_channels)
        snapshot = tuple(sorted(current))
        if (
            prior is not None
            and prior.status != Status.ENDED
            and prior.our_outboxes_at_request is not None
        ):
            snapshot = prior.our_outboxes_at_request
        new_outbox = current.difference(snapshot)
        connected = bool(current) and (
            cand.ref in established or cand.ref.owner not in established_owners or bool(new_outbox)
        )
        channels[cand.ref] = ChannelState(
            status=Status.CONNECTED if connected else Status.WANTS_TO_CONNECT,
            grant_id=cand.grant_id,
            datashare_id=cand.datashare_id,
            peer_name=cand.peer_name,
            our_channels=our_channels,
            has_webhook=prior is not None and prior.grant_id == cand.grant_id and prior.has_webhook,
            our_outboxes_at_request=snapshot,
        )
    for ref, prior in prev.items():
        if ref not in channels:
            channels[ref] = prior if prior.status == Status.ENDED else replace(prior, status=Status.ENDED)
    return channels


def poll_items(
    prev: Mapping[ChannelRef, ChannelState], nxt: Mapping[ChannelRef, ChannelState]
) -> tuple[WakeItem, ...]:
    items: list[WakeItem] = []
    for ref in sorted(nxt, key=lambda ref: (ref.owner, ref.data_type)):
        channel = nxt[ref]
        prior = prev.get(ref)
        if channel.status == Status.WANTS_TO_CONNECT and (
            prior is None or prior.status == Status.ENDED or prior.grant_id != channel.grant_id
        ):
            items.append(ConnectionRequest(channel.grant_id, channel.datashare_id, ref, channel.peer_name))
        elif (
            channel.status == Status.ENDED
            and prior is not None
            and prior.status in (Status.WANTS_TO_CONNECT, Status.CONNECTED)
        ):
            items.append(ConnectionEnded(channel.grant_id, ref))
    return tuple(items)


def needs_webhook(channels: Mapping[ChannelRef, ChannelState]) -> tuple[ChannelRef, ...]:
    return tuple(
        ref for ref, channel in channels.items()
        if channel.status == Status.CONNECTED and not channel.has_webhook
    )


def webhooks_to_create(
    channels: Mapping[ChannelRef, ChannelState], subs: Sequence[WebhookSub]
) -> tuple[ChannelRef, ...]:
    owned = {sub.owned_channel for sub in subs}
    return tuple(
        ref for ref, channel in channels.items()
        if channel.status == Status.CONNECTED and ref not in owned
    )


def set_webhook(
    channels: Mapping[ChannelRef, ChannelState], refs: Iterable[ChannelRef], value: bool
) -> dict[ChannelRef, ChannelState]:
    selected = set(refs)
    return {
        ref: replace(channel, has_webhook=value) if ref in selected else channel
        for ref, channel in channels.items()
    }


def sweep_window(cursor: datetime, now: datetime) -> tuple[datetime, datetime]:
    return cursor - timedelta(minutes=30), now


def channels_to_read(
    updates: Mapping[UserId, frozenset[DataType]], channels: Mapping[ChannelRef, ChannelState]
) -> tuple[ChannelRef, ...]:
    return tuple(
        ref for ref, channel in channels.items()
        if channel.status == Status.CONNECTED and ref.data_type in updates.get(ref.owner, ())
    )


def new_messages(
    ref: ChannelRef, records: Iterable[Record], names: tuple[str, ...]
) -> tuple[NewMessage, ...]:
    recipients = set(names) | {"all"}
    return tuple(
        NewMessage(ref, record) for record in records
        if record.kind in (Kind.MESSAGE, Kind.REPLY)
        and (record.recipients is None or recipients.intersection(record.recipients))
    )


def drop_answered(
    msgs: Iterable[NewMessage], own: Sequence[OwnRecord]
) -> tuple[NewMessage, ...]:
    answered = {record.in_reply_to for record in own}
    return tuple(msg for msg in msgs if msg.record.id not in answered)


def initial_state(
    our_userid: UserId, channels: Mapping[ChannelRef, ChannelState], now: datetime
) -> State:
    return State(
        our_userid=our_userid,
        baselined=True,
        sweep_cursor=now,
        last_reconcile=now,
        channels=dict(channels),
        pending=(),
        seen={},
    )


def add_pending(state: State, items: Iterable[WakeItem]) -> State:
    pending = list(state.pending)
    known_keys = set(state.seen) | {item.key for item in pending}
    for item in items:
        if item.key not in known_keys:
            pending.append(item)
            known_keys.add(item.key)
    return replace(state, pending=tuple(pending))


def mark_delivered(state: State, now: datetime) -> State:
    cutoff = now - timedelta(days=30)
    seen = {key: delivered for key, delivered in state.seen.items() if delivered >= cutoff}
    seen.update((item.key, now) for item in state.pending)
    return replace(state, pending=(), seen=seen)
