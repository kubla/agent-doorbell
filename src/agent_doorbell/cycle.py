import random
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field, replace
from datetime import datetime, timedelta
from typing import Literal

from . import core, wake
from .fulcra import DataUpdates, Fulcra, GetRecords, ListIncoming, ListOutgoing, UserInfo
from .model import ChannelRef, ChannelState, Config, Failed, Ok, OwnRecord, Result, WakeItem
from .store import Store

POLL_S = 60
RECONCILE_S = 3600


@dataclass(frozen=True)
class Deps:
    fulcra: Fulcra
    cfg: Config
    store: Store
    send: Callable[[str, bytes, Mapping[str, str]], Result[wake.WakeResponse]] = field(
        default=wake.send, kw_only=True
    )
    log: Callable[..., None]
    version: str


@dataclass(frozen=True)
class CycleReport:
    outcome: Literal["skipped_locked", "failed", "ok"]
    channels: Mapping[ChannelRef, ChannelState] = field(default_factory=dict)
    planned_creates: tuple[ChannelRef, ...] = ()
    wake_body: bytes | None = None
    wake_status: int | None = None


def _stderr_field(failure: Failed) -> dict[str, str]:
    return {"stderr": failure.stderr} if failure.stderr else {}


def _sweep(
    deps: Deps, channels: Mapping[ChannelRef, ChannelState], cursor: datetime, now: datetime
) -> tuple[tuple[WakeItem, ...], datetime]:
    start, end = core.sweep_window(cursor, now)
    result = deps.fulcra.data_updates(start, end)
    if isinstance(result, Failed):
        deps.log("sweep_failed", call=DataUpdates.__name__, kind=result.kind, **_stderr_field(result))
        return (), cursor

    for owner, error in result.value.skipped:
        deps.log("sweep_peer_skipped", owner=owner, reason=error)

    items: list[WakeItem] = []
    for ref in core.channels_to_read(result.value.updates, channels):
        records = deps.fulcra.get_records(ref, start, end)
        if isinstance(records, Failed):
            deps.log("sweep_failed", call=GetRecords.__name__, kind=records.kind, **_stderr_field(records))
            return (), cursor
        messages = core.new_messages(ref, records.value, deps.cfg.agent_names)
        if messages:
            own_records: list[OwnRecord] = []
            for our_channel in channels[ref].our_channels:
                own = deps.fulcra.get_own_records(our_channel, start, end)
                if isinstance(own, Failed):
                    deps.log("sweep_failed", call=GetRecords.__name__, kind=own.kind, **_stderr_field(own))
                    return (), cursor
                own_records.extend(own.value)
            messages = core.drop_answered(messages, own_records)
        items.extend(messages)
    return tuple(items), now


def run_cycle(deps: Deps, now: datetime, dry_run: bool = False) -> CycleReport:
    fulcra, cfg, store, log = deps.fulcra, deps.cfg, deps.store, deps.log
    with store.lock() as got:
        if not got:
            log("skip_locked")
            return CycleReport("skipped_locked")

        state = store.load()
        first = state is None
        incoming = fulcra.list_incoming()
        outgoing = fulcra.list_outgoing()
        user = fulcra.user_info() if first else None
        for call, result in ((ListIncoming, incoming), (ListOutgoing, outgoing), (UserInfo, user)):
            if isinstance(result, Failed):
                log("poll_failed", call=call.__name__, kind=result.kind, **_stderr_field(result))
                if not dry_run:
                    store.write_heartbeat(now, ok=False)
                return CycleReport("failed")

        assert isinstance(incoming, Ok) and isinstance(outgoing, Ok)
        prev = state.channels if state is not None else {}
        channels = core.derive_channels(
            prev, core.candidates(incoming.value, cfg.pins), outgoing.value, cfg.pins
        )
        items = () if first else core.poll_items(prev, channels)

        reconcile_interval = timedelta(seconds=RECONCILE_S)
        last_reconcile = state.last_reconcile if state is not None else now - reconcile_interval
        if first or now - last_reconcile >= reconcile_interval:
            subs = fulcra.webhook_list(cfg.wake_url)
            if isinstance(subs, Failed):
                log("webhook_list_failed", kind=subs.kind)
                planned_creates = core.needs_webhook(channels)
            else:
                planned_creates = core.webhooks_to_create(channels, subs.value)
                owned = (sub.owned_channel for sub in subs.value if sub.owned_channel is not None)
                channels = core.set_webhook(channels, owned, True)
                channels = core.set_webhook(channels, planned_creates, False)
                last_reconcile = now
        else:
            planned_creates = core.needs_webhook(channels)

        if not dry_run:
            for ref in planned_creates:
                created = fulcra.webhook_create(ref, cfg.wake_url, cfg.secret)
                if isinstance(created, Failed):
                    log("webhook_create_failed", kind=created.kind)
                else:
                    channels[ref] = replace(channels[ref], has_webhook=True)
                    log("webhook_created")

        if state is None:
            assert isinstance(user, Ok)
            state = replace(core.initial_state(user.value, channels, now), last_reconcile=last_reconcile)
        else:
            cursor = state.sweep_cursor
            if now - cursor >= timedelta(seconds=cfg.sweep_interval_s):
                sweep_items, cursor = _sweep(deps, channels, cursor, now)
                items += sweep_items
            state = replace(state, channels=channels, last_reconcile=last_reconcile, sweep_cursor=cursor)
            state = core.add_pending(state, items)

        wake_body = None
        wake_status = None
        if not first and state.pending:
            body = wake.build_body(state.pending, state.our_userid, deps.version, now)
            if dry_run:
                wake_body = body
            else:
                result = deps.send(
                    cfg.wake_url, body, wake.headers(cfg.auth, cfg.secret, body, deps.version)
                )
                if isinstance(result, Failed):
                    log("wake_failed", kind=result.kind)
                else:
                    wake_status = result.value.status
                    if 200 <= wake_status < 300:
                        count = len(state.pending)
                        state = core.mark_delivered(state, now)
                        log("wake_sent", items=count, status=wake_status)
                    else:
                        log("wake_failed", status=wake_status)

        if not dry_run:
            store.save(state)
            store.write_heartbeat(now, ok=True)
        return CycleReport("ok", channels, planned_creates, wake_body, wake_status)


def run_daemon(deps: Deps, now: Callable[[], datetime], sleep: Callable[[float], None]) -> None:
    while True:
        run_cycle(deps, now())
        sleep(POLL_S * random.uniform(0.9, 1.1))
