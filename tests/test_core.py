import ast
import json
import unittest
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from itertools import product
from pathlib import Path
from tempfile import TemporaryDirectory

from agent_doorbell import core
from agent_doorbell.model import (
    ChannelRef,
    ConnectionEnded,
    ConnectionRequest,
    DataType,
    GrantId,
    IncomingShare,
    Kind,
    NewMessage,
    OutgoingShare,
    OwnRecord,
    Record,
    RecordId,
    Status,
    UserId,
    WebhookId,
    WebhookSub,
)
from agent_doorbell.store import Store

NOW = datetime(2026, 12, 8, tzinfo=UTC)
PEER = ChannelRef(UserId("peer"), DataType("Event/shared"))
OTHER = ChannelRef(UserId("other"), PEER.data_type)
SHARE = IncomingShare(PEER, GrantId("grant"), "share", "Peer", "connect-our-agents-peer")
OUTGOING = OutgoingShare(DataType("Event/ours"), frozenset({PEER.owner, OTHER.owner}))
REQUEST = ConnectionRequest(SHARE.grant_id, SHARE.datashare_id, PEER, SHARE.peer_name)
SECOND = replace(
    SHARE, ref=ChannelRef(PEER.owner, DataType("Event/second")),
    grant_id=GrantId("second-grant"), datashare_id="second-share",
)


class CoreTests(unittest.TestCase):
    def test_candidates(self):
        cases = (
            ("connect-our-agents-peer", frozenset(), True),
            ("connect-agents-with-anyone-peer", frozenset(), True),
            ("unrelated", frozenset(), False),
            ("unrelated", frozenset({PEER}), True),
        )
        for name, pins, kept in cases:
            with self.subTest(name=name, pins=pins):
                share = replace(SHARE, share_name=name)
                self.assertEqual(core.candidates((share,), pins), (share,) if kept else ())

    def test_poll_transitions(self):
        new_share = replace(SHARE, grant_id=GrantId("new-grant"))
        cases = (
            ((SHARE,), (), Status.WANTS_TO_CONNECT, (REQUEST,), ()),
            ((SHARE,), (), Status.WANTS_TO_CONNECT, (), ()),
            ((SHARE,), (OUTGOING,), Status.CONNECTED, (), (PEER,)),
            ((), (), Status.ENDED, (ConnectionEnded(SHARE.grant_id, PEER),), ()),
            ((), (), Status.ENDED, (), ()),
            ((new_share,), (), Status.WANTS_TO_CONNECT, (replace(REQUEST, grant_id=new_share.grant_id),), ()),
        )
        prev = {}
        for step, (shares, outgoing, status, items, missing) in enumerate(cases):
            with self.subTest(step=step):
                nxt = core.derive_channels(prev, shares, outgoing, frozenset())
                self.assertEqual(nxt[PEER].status, status)
                self.assertEqual(core.poll_items(prev, nxt), items)
                self.assertEqual(core.needs_webhook(nxt), missing)
                prev = nxt

    def test_new_channel_from_connected_owner_connects_after_new_outbox(self):
        outgoing = (OUTGOING,)
        pins = frozenset()
        prev = core.set_webhook(core.derive_channels({}, (SHARE,), outgoing, pins), (PEER,), True)
        shares = (SECOND, SHARE)
        nxt = core.derive_channels(prev, shares, outgoing, pins)

        self.assertEqual(nxt[PEER], prev[PEER])
        self.assertEqual(nxt[SECOND.ref].status, Status.WANTS_TO_CONNECT)
        self.assertEqual(nxt[SECOND.ref].our_outboxes_at_request, (OUTGOING.data_type,))
        self.assertEqual(core.poll_items(prev, nxt), (
            ConnectionRequest(SECOND.grant_id, SECOND.datashare_id, SECOND.ref, SECOND.peer_name),
        ))
        self.assertEqual(core.needs_webhook(nxt), ())
        subs = (WebhookSub(WebhookId("owned"), "https://example.invalid/wake", PEER),)
        self.assertEqual(core.webhooks_to_create(nxt, subs), ())

        repeated = core.derive_channels(nxt, shares, outgoing, pins)
        self.assertEqual(repeated, nxt)
        self.assertEqual(core.poll_items(nxt, repeated), ())

        new_outgoing = replace(OUTGOING, data_type=DataType("Event/ours-second"))
        connected = core.derive_channels(repeated, shares, (*outgoing, new_outgoing), pins)
        self.assertEqual(connected[SECOND.ref].status, Status.CONNECTED)
        self.assertEqual(connected[SECOND.ref].our_outboxes_at_request, (OUTGOING.data_type,))
        self.assertEqual(connected[PEER], replace(
            prev[PEER], our_channels=(OUTGOING.data_type, new_outgoing.data_type),
        ))
        self.assertEqual(core.poll_items(repeated, connected), ())
        self.assertEqual(core.needs_webhook(connected), (SECOND.ref,))

    def test_legacy_request_snapshots_current_outboxes_on_next_poll(self):
        pins = frozenset()
        outgoing = (OUTGOING,)
        shares = (SHARE, SECOND)
        prev = core.derive_channels({}, (SHARE,), outgoing, pins)
        waiting = core.derive_channels(prev, shares, outgoing, pins)
        store = Store(Path(self.enterContext(TemporaryDirectory())))
        store.save(core.initial_state(UserId("me"), waiting, NOW))
        self.assertEqual(store.load().channels, waiting)
        raw = json.loads(store.state_path.read_text())
        for channel in raw["channels"].values():
            del channel["our_outboxes_at_request"]
        store.state_path.write_text(json.dumps(raw))

        legacy = store.load().channels
        self.assertIsNone(legacy[SECOND.ref].our_outboxes_at_request)
        nxt = core.derive_channels(legacy, shares, outgoing, pins)
        self.assertEqual(nxt, waiting)
        self.assertEqual(core.poll_items(legacy, nxt), ())

    def test_reappearing_channel_snapshots_current_outboxes(self):
        pins = frozenset()
        prev = core.derive_channels({}, (SHARE,), (OUTGOING,), pins)
        waiting = core.derive_channels(prev, (SHARE, SECOND), (OUTGOING,), pins)
        ended = core.derive_channels(waiting, (SHARE,), (OUTGOING,), pins)
        new_outgoing = replace(OUTGOING, data_type=DataType("Event/ours-second"))

        nxt = core.derive_channels(ended, (SHARE, SECOND), (OUTGOING, new_outgoing), pins)
        self.assertEqual(nxt[SECOND.ref].status, Status.WANTS_TO_CONNECT)
        self.assertEqual(
            nxt[SECOND.ref].our_outboxes_at_request, (OUTGOING.data_type, new_outgoing.data_type)
        )

    def test_two_pinned_channels_from_same_owner_connect(self):
        channels = core.derive_channels(
            {}, (SHARE, SECOND), (OUTGOING,), frozenset({PEER, SECOND.ref})
        )
        self.assertEqual(channels[PEER].status, Status.CONNECTED)
        self.assertEqual(channels[SECOND.ref].status, Status.CONNECTED)

    def test_two_first_contact_channels_from_same_owner_connect(self):
        channels = core.derive_channels({}, (SHARE, SECOND), (OUTGOING,), frozenset())
        self.assertEqual(channels[PEER].status, Status.CONNECTED)
        self.assertEqual(channels[SECOND.ref].status, Status.CONNECTED)

    def test_same_data_type_for_two_owners(self):
        other = replace(SHARE, ref=OTHER, grant_id=GrantId("other-grant"))
        channels = core.derive_channels({}, (SHARE, other), (), frozenset())
        self.assertEqual(set(channels), {PEER, OTHER})
        self.assertEqual(
            core.poll_items({}, channels),
            (replace(REQUEST, grant_id=other.grant_id, ref=OTHER), REQUEST),
        )

    def test_outgoing_selection_and_webhook_carryover(self):
        later = replace(OUTGOING, data_type=DataType("Event/z"))
        unrelated = OutgoingShare(DataType("Event/other"), frozenset({OTHER.owner}))
        outgoing = (later, unrelated, OUTGOING)
        channels = core.derive_channels({}, (SHARE,), outgoing, frozenset())
        self.assertEqual(channels[PEER].our_channels, (OUTGOING.data_type, later.data_type))
        subscribed = core.set_webhook(channels, (PEER,), True)
        self.assertFalse(channels[PEER].has_webhook)
        self.assertEqual(core.needs_webhook(subscribed), ())
        for grant, expected in ((SHARE.grant_id, True), (GrantId("replacement"), False)):
            with self.subTest(grant=grant):
                nxt = core.derive_channels(subscribed, (replace(SHARE, grant_id=grant),), outgoing, frozenset())
                self.assertEqual(nxt[PEER].has_webhook, expected)
        self.assertEqual(core.set_webhook(subscribed, (PEER,), False), channels)

    def test_webhooks_to_create(self):
        other = replace(SHARE, ref=OTHER)
        waiting = replace(SHARE, ref=ChannelRef(UserId("waiting"), PEER.data_type))
        channels = core.derive_channels({}, (SHARE, other, waiting), (OUTGOING,), frozenset())
        channels = core.set_webhook(channels, (OTHER,), True)
        subs = (
            WebhookSub(WebhookId("owned"), "https://example.invalid/wake", PEER),
            WebhookSub(WebhookId("foreign"), "https://example.invalid/wake", None),
        )
        self.assertEqual(core.webhooks_to_create(channels, subs), (OTHER,))

    def test_channels_to_read(self):
        unrelated = ChannelRef(PEER.owner, DataType("Event/unrelated"))
        waiting = ChannelRef(UserId("waiting"), PEER.data_type)
        ended = ChannelRef(UserId("ended"), PEER.data_type)
        connected = core.derive_channels({}, (SHARE,), (OUTGOING,), frozenset())[PEER]
        channels = {
            PEER: connected,
            OTHER: connected,
            unrelated: connected,
            waiting: replace(connected, status=Status.WANTS_TO_CONNECT),
            ended: replace(connected, status=Status.ENDED),
        }
        updates = {
            PEER.owner: frozenset({PEER.data_type, DataType("Event/noise")}),
            waiting.owner: frozenset({waiting.data_type}),
            ended.owner: frozenset({ended.data_type}),
        }
        self.assertEqual(core.channels_to_read(updates, channels), (PEER,))

    def test_sweep_window(self):
        cursor = NOW - timedelta(days=2)
        self.assertEqual(core.sweep_window(cursor, NOW), (cursor - timedelta(minutes=30), NOW))

    def test_new_messages(self):
        kinds = ((Kind.MESSAGE, True), (Kind.REPLY, True), (Kind.ACK, False), (None, False))
        recipients = ((None, True), (("me",), True), (("other",), False), (("all",), True))
        for (kind, accepted), (addresses, addressed) in product(kinds, recipients):
            with self.subTest(kind=kind, recipients=addresses):
                record = Record(RecordId("record"), NOW, kind, addresses)
                expected = (NewMessage(PEER, record),) if accepted and addressed else ()
                self.assertEqual(core.new_messages(PEER, (record,), ("me",)), expected)

    def test_drop_answered(self):
        answered = Record(RecordId("answered"), NOW, Kind.MESSAGE, None)
        unanswered = replace(answered, id=RecordId("unanswered"))
        messages = (NewMessage(PEER, answered), NewMessage(PEER, unanswered))
        own = (OwnRecord(RecordId("reply"), answered.id), OwnRecord(RecordId("new"), None))
        self.assertEqual(core.drop_answered(messages, own), (messages[1],))

    def test_initial_state_is_silent(self):
        channels = core.derive_channels({}, (SHARE,), (), frozenset())
        state = core.initial_state(UserId("me"), channels, NOW)
        self.assertEqual(state.our_userid, UserId("me"))
        self.assertTrue(state.baselined)
        self.assertEqual(state.channels, channels)
        self.assertEqual((state.sweep_cursor, state.last_reconcile), (NOW, NOW))
        self.assertEqual(state.pending, ())
        self.assertEqual(state.seen, {})

    def test_pending_and_delivered(self):
        old = NOW - timedelta(days=31)
        cutoff = NOW - timedelta(days=30)
        initial = replace(
            core.initial_state(UserId("me"), {}, NOW),
            seen={"msg:old": old, "msg:boundary": cutoff},
        )
        already_seen = NewMessage(PEER, Record(RecordId("boundary"), NOW, Kind.MESSAGE, None))
        queued = core.add_pending(initial, (already_seen, REQUEST, REQUEST))
        self.assertEqual(initial.pending, ())
        self.assertEqual(queued.pending, (REQUEST,))
        self.assertEqual(core.add_pending(queued, (REQUEST,)), queued)

        delivered = core.mark_delivered(queued, NOW)
        self.assertEqual(queued.pending, (REQUEST,))
        self.assertEqual(queued.seen, {"msg:old": old, "msg:boundary": cutoff})
        self.assertEqual(delivered.pending, ())
        self.assertEqual(delivered.seen, {"msg:boundary": cutoff, REQUEST.key: NOW})
        self.assertEqual(core.add_pending(delivered, (REQUEST,)), delivered)

    def test_core_has_no_effectful_imports(self):
        tree = ast.parse(Path(core.__file__).read_text(encoding="utf-8"))
        forbidden = {"os", "subprocess", "urllib", "time", "socket"}
        imported = set()
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                imported.update(alias.name.split(".")[0] for alias in node.names)
            elif isinstance(node, ast.ImportFrom) and node.level == 0 and node.module:
                imported.add(node.module.split(".")[0])
        self.assertEqual(imported & forbidden, set())
