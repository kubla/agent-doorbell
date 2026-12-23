import random
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field, replace
from datetime import datetime, timedelta
from typing import Literal

from . import core, wake
from .fulcra import Fulcra, GetRecords, ListIncoming, ListOutgoing, UserInfo
from .model import ChannelRef, ChannelState, Config, Failed, NewMessage, Ok, OwnRecord, Result, State, Status, WakeItem, WebhookId
from .ledger import Ledger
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
    read_clock: Callable[[], datetime] | None = field(default=None, kw_only=True)
    clock: Callable[[], float] = field(default=time.monotonic, kw_only=True)


@dataclass(frozen=True)
class CycleReport:
    outcome: Literal["skipped_locked", "failed", "ok"]
    channels: Mapping[ChannelRef, ChannelState] = field(default_factory=dict)
    planned_creates: tuple[ChannelRef, ...] = ()
    wake_body: bytes | None = None
    wake_status: int | None = None
    create_share: bool = False
    list_failed: bool = False
    unmanaged: tuple[str, ...] = ()


@dataclass(frozen=True)
class Subscriptions:
    channels: dict[ChannelRef, ChannelState]
    last_reconcile: datetime
    share_id: WebhookId | None
    planned_creates: tuple[ChannelRef, ...]
    create_share: bool
    list_failed: bool
    unmanaged: tuple[str, ...]


def _stderr_field(failure: Failed) -> dict[str, str]:
    return {"stderr": failure.stderr} if failure.stderr else {}


def _sweep(
    deps: Deps, channels: Mapping[ChannelRef, ChannelState], cursor: datetime, now: datetime
) -> tuple[tuple[WakeItem, ...], datetime]:
    started = deps.clock()
    start, end = core.sweep_window(cursor, now)
    items: list[WakeItem] = []
    failed = False
    channels_read = 0
    records_read = 0
    for ref, channel in channels.items():
        if channel.status != Status.CONNECTED:
            continue
        read_from = start
        if channel.catch_up_from:
            read_from = min(start, channel.catch_up_from - timedelta(minutes=1))
        records = deps.fulcra.get_records(ref, read_from, end)
        if isinstance(records, Failed):
            deps.log("sweep_failed", call=GetRecords.__name__, kind=records.kind, **_stderr_field(records))
            failed = True
            continue
        channels_read += 1
        records_read += len(records.value)
        messages = core.new_messages(ref, records.value, deps.cfg.agent_names, deps.cfg.include_unaddressed)
        if not messages:
            continue
        own_records: list[OwnRecord] = []
        for our_channel in channel.our_channels:
            own = deps.fulcra.get_own_records(our_channel, read_from, end)
            if isinstance(own, Failed):
                deps.log("sweep_failed", call=GetRecords.__name__, kind=own.kind, **_stderr_field(own))
                failed = True
                break
            own_records.extend(own.value)
        else:
            items.extend(core.drop_answered(messages, own_records))
    if failed:
        return tuple(items), cursor
    elapsed_ms = int((deps.clock() - started) * 1000)
    deps.log("sweep_ok", channels=channels_read, records=records_read, ms=elapsed_ms)
    return tuple(items), now


def _subscriptions(
    deps: Deps, state: State | None, channels: dict[ChannelRef, ChannelState],
    now: datetime, reconcile: bool, dry_run: bool,
) -> Subscriptions:
    fulcra, cfg, log = deps.fulcra, deps.cfg, deps.log
    reconcile_interval = timedelta(seconds=RECONCILE_S)
    last_reconcile = state.last_reconcile if state is not None else now - reconcile_interval
    share_id = state.share_webhook_id if state else None
    create_share = list_failed = False
    unmanaged = ()
    planned_creates = ()
    if (state is None or reconcile or now - last_reconcile >= reconcile_interval
            or core.needs_webhook(channels) or (cfg.share_events and not share_id)):
        subs = fulcra.webhook_list(cfg.wake_url)
        if isinstance(subs, Failed):
            # Creating an existing subscription can replace its signing secret.
            log("webhook_list_failed", kind=subs.kind)
            list_failed = True
            last_reconcile = now - reconcile_interval
        else:
            live = [sub for sub in subs.value if not sub.expires_at or sub.expires_at > now]
            by_ref = {sub.owned_channel: sub for sub in live if sub.owned_channel}
            channels = {
                ref: replace(ch, has_webhook=ref in by_ref,
                             webhook_id=by_ref[ref].id if ref in by_ref else None)
                for ref, ch in channels.items()
            }
            unmanaged = tuple(
                sub.id for sub in live
                if (sub.share_received and not cfg.share_events)
                or (sub.owned_channel and (sub.owned_channel not in channels
                    or channels[sub.owned_channel].status != Status.CONNECTED))
            )
            if unmanaged:
                log("review_subscriptions", count=len(unmanaged))
            planned_creates = core.needs_webhook(channels)
            share_id = next((sub.id for sub in live if sub.share_received), None)
            create_share = cfg.share_events and not share_id
            last_reconcile = now
    if not dry_run:
        if create_share:
            result = fulcra.webhook_create(None, cfg.wake_url, cfg.secret)
            if isinstance(result, Failed):
                log("share_webhook_create_failed", kind=result.kind)
            else:
                share_id = result.value
                log("share_webhook_created")
        for ref in planned_creates:
            created = fulcra.webhook_create(ref, cfg.wake_url, cfg.secret)
            if isinstance(created, Failed):
                log("webhook_create_failed", kind=created.kind)
            else:
                channels[ref] = replace(channels[ref], has_webhook=True, webhook_id=created.value)
                log("webhook_created")

    return Subscriptions(channels, last_reconcile, share_id, planned_creates,
                         create_share, list_failed, unmanaged)


def _partition_pending(
    deps: Deps, state: State, now: datetime,
) -> tuple[list[WakeItem], list[WakeItem]]:
    cfg, channels = deps.cfg, state.channels
    # A live claim defers the wake without losing it if the worker crashes.
    claims = Ledger(deps.store).active(now)
    ready, deferred = [], []
    for item in state.pending:
        if cfg.peers_only and item.ref not in cfg.pins:
            continue
        if isinstance(item, NewMessage):
            if (item.ref not in channels or channels[item.ref].status != Status.CONNECTED
                    or not core.new_messages(item.ref, [item.record], cfg.agent_names, cfg.include_unaddressed)):
                continue
            if item.key in claims:
                if claims[item.key]["token"]:
                    deferred.append(item)
                continue
            sent = state.seen.get(item.key)
            if sent and cfg.require_completion and now - sent < timedelta(minutes=10):
                deferred.append(item)
                continue
            if sent and not cfg.require_completion:
                continue
        ready.append(item)
    return ready, deferred


def run_cycle(deps: Deps, now: datetime, dry_run: bool = False, *, reconcile: bool = False) -> CycleReport:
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
        candidates = core.candidates(incoming.value, cfg.pins)
        if cfg.peers_only:
            candidates = tuple(c for c in candidates if c.ref in cfg.pins)
            prev = {ref: ch for ref, ch in prev.items() if ref in cfg.pins}
        channels = core.derive_channels(prev, candidates, outgoing.value, cfg.pins)
        items = core.poll_items(prev, channels)
        if first:
            # Initial installation is a baseline, not an invitation to scan history.
            channels = {ref: replace(ch, catch_up_from=None) for ref, ch in channels.items()}
        else:
            for ref, ch in channels.items():
                prior = prev.get(ref)
                if ch.status != Status.ENDED and (not prior or prior.status == Status.ENDED
                                                 or prior.grant_id != ch.grant_id):
                    # An existing grant newly pinned by the user should not replay years of history.
                    start = max(state.sweep_cursor, ch.catch_up_from or now)
                    channels[ref] = replace(ch, catch_up_from=start)

        subs = _subscriptions(deps, state, channels, now, reconcile, dry_run)
        channels = subs.channels
        if state is None:
            assert isinstance(user, Ok)
            state = core.initial_state(user.value, channels, now)
        else:
            cursor = state.sweep_cursor
            due = now - cursor >= timedelta(seconds=cfg.sweep_interval_s)
            fresh = {ref: ch for ref, ch in channels.items()
                     if ch.catch_up_from and ch.status == Status.CONNECTED}
            if due or fresh:
                scope = channels if due else fresh
                # A greeting can land while list/create is in flight.
                end = max(now, deps.read_clock()) if fresh and deps.read_clock else now
                sweep_items, covered = _sweep(deps, scope, cursor, end)
                items += sweep_items
                if covered == end and end > cursor:
                    for ref in fresh:
                        channels[ref] = replace(channels[ref], catch_up_from=None)
                    if due:
                        cursor = covered
            state = replace(state, channels=channels, sweep_cursor=cursor)
            state = core.add_pending(state, items)
        state = replace(state, last_reconcile=subs.last_reconcile, share_webhook_id=subs.share_id)

        ready, deferred = _partition_pending(deps, state, now)
        state = replace(state, pending=tuple(ready))
        wake_body = None
        wake_status = None
        if state.pending:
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
                        if cfg.require_completion:
                            deferred.extend(item for item in state.pending if isinstance(item, NewMessage))
                        state = core.mark_delivered(state, now)
                        log("wake_sent", items=count, status=wake_status)
                    else:
                        log("wake_failed", status=wake_status)

        if not dry_run:
            state = replace(state, pending=state.pending + tuple(deferred))
            state = core.prune_seen(state, now)
            store.save(state)
            store.write_heartbeat(now, ok=True)
        return CycleReport("ok", channels, subs.planned_creates, wake_body, wake_status,
                           subs.create_share, subs.list_failed, subs.unmanaged)


def run_daemon(deps: Deps, now: Callable[[], datetime], sleep: Callable[[float], None]) -> None:
    first_cycle = True
    while True:
        run_cycle(deps, now(), reconcile=first_cycle)
        first_cycle = False
        sleep(POLL_S * random.uniform(0.9, 1.1))
