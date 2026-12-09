import json
import unittest
from datetime import datetime, timezone
from pathlib import Path

from agent_doorbell.model import ChannelRef, DataUpdatesResult, Kind
from agent_doorbell.parse import (
    is_event_type,
    parse_data_updates,
    parse_incoming,
    parse_outgoing,
    parse_own_records,
    parse_records,
    parse_user_info,
    parse_webhooks,
)


def fixture(name):
    return (Path(__file__).with_name("fixtures") / name).read_text(encoding="utf-8")


def fake_id(n):
    return f"00000000-0000-4000-8000-{n:012d}"


class ParseTest(unittest.TestCase):
    def test_incoming(self):
        stdout = fixture("incoming.jsonl")
        self.assertEqual(len(stdout.splitlines()), 32)
        shares = parse_incoming(stdout)
        self.assertEqual(
            [share.ref for share in shares],
            [ChannelRef(fake_id(101), f"Event/{fake_id(n)}") for n in range(1, 6)],
        )
        first = shares[0]
        self.assertEqual(first.grant_id, fake_id(201))
        self.assertEqual(first.datashare_id, fake_id(301))
        self.assertEqual(first.share_name, "connect-our-agents invitation")
        self.assertEqual(first.peer_name, "Alice" + "x" * 75)

    def test_incoming_ignores_group_event_grants(self):
        grant = json.loads(fixture("incoming.jsonl").splitlines()[0])
        grant["grant_type"] = "group"
        self.assertEqual(parse_incoming(json.dumps(grant)), ())

    def test_outgoing(self):
        shares = parse_outgoing(fixture("outgoing.jsonl"))
        self.assertEqual([share.data_type for share in shares], [
            f"Event/{fake_id(6)}", f"Event/{fake_id(7)}",
        ])
        for share in shares:
            self.assertEqual(share.allowed, frozenset({fake_id(101), fake_id(103)}))

    def test_data_updates(self):
        self.assertEqual(parse_data_updates(fixture("data_updates.json")), DataUpdatesResult({
            fake_id(101): frozenset({f"Event/{fake_id(1)}", "FileChange"}),
            fake_id(103): frozenset({f"NumericAnnotation/{fake_id(10)}"}),
        }, ()))

    def test_data_updates_skips_peer_error(self):
        owner_a, owner_b = fake_id(101), fake_id(102)
        event = f"Event/{fake_id(1)}"
        shared = {
            owner_a: {"name": "X", "data_types": {event: 2}},
            owner_b: {"error": "timeout", "name": "Y"},
        }
        result = parse_data_updates(json.dumps({"shared": shared}))
        self.assertEqual(result.updates, {owner_a: frozenset({event})})
        self.assertEqual(result.skipped, ((owner_b, "timeout"),))

        shared[owner_b]["error"] = {"reason": "timeout"}
        result = parse_data_updates(json.dumps({"shared": shared}))
        self.assertEqual(result.skipped, ((owner_b, "unknown"),))

    def test_data_updates_rejects_malformed_peers(self):
        for peer, exception in (
            ({"name": "Y"}, KeyError),
            (["error"], TypeError),
            ({"error": "timeout", "data_types": None}, AttributeError),
        ):
            with self.subTest(peer=peer), self.assertRaises(exception):
                parse_data_updates(json.dumps({"shared": {fake_id(102): peer}}))

    def test_records(self):
        records = parse_records(fixture("records.jsonl"))
        self.assertEqual([record.kind for record in records], [Kind.MESSAGE, Kind.REPLY, Kind.ACK, None])
        self.assertEqual([record.recipients for record in records], [("agent",), None, (), None])
        self.assertEqual(records[0].id, fake_id(401))
        self.assertEqual(records[0].start_time, datetime(2026, 12, 8, 12, tzinfo=timezone.utc))
        self.assertEqual(records[1].start_time, datetime(2026, 12, 8, 12, 1, tzinfo=timezone.utc))

    def test_own_records(self):
        records = parse_own_records(fixture("records.jsonl"))
        self.assertEqual([record.id for record in records], [fake_id(n) for n in range(401, 405)])
        self.assertEqual([record.in_reply_to for record in records], [None, fake_id(401), None, None])

    def test_webhooks(self):
        subs = parse_webhooks(fixture("webhooks.jsonl"), "https://wake.example")
        self.assertEqual([sub.owned_channel for sub in subs], [
            ChannelRef(fake_id(101), f"Event/{fake_id(1)}"), None, None,
        ])
        self.assertEqual(subs[0].id, fake_id(501))
        self.assertEqual(subs[2].url, "https://other.example")

    def test_user_info(self):
        self.assertEqual(parse_user_info(json.dumps({"userid": fake_id(100)})), fake_id(100))

    def test_event_type(self):
        self.assertTrue(is_event_type(f"Event/{fake_id(1)}"))
        for value in ("Event", f"MomentAnnotation/{fake_id(1)}", "Event/" + "F" * 36):
            with self.subTest(value=value):
                self.assertFalse(is_event_type(value))

    def test_malformed_json(self):
        for parse in (
            parse_incoming, parse_outgoing, parse_data_updates, parse_records,
            parse_own_records, parse_user_info,
            lambda stdout: parse_webhooks(stdout, "https://wake.example"),
        ):
            for stdout in ("{", "[]"):
                with self.subTest(parse=parse, stdout=stdout), self.assertRaises(ValueError):
                    parse(stdout)
