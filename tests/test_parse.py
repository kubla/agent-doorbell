import json
import unittest
from datetime import datetime, timezone
from pathlib import Path

from agent_doorbell.model import ChannelRef, Kind
from agent_doorbell.parse import (
    is_event_type,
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

    def test_records(self):
        records = parse_records(fixture("records.jsonl"))
        self.assertEqual([record.kind for record in records], [Kind.MESSAGE, Kind.REPLY, Kind.ACK, None])
        self.assertEqual([record.recipients for record in records], [("agent",), None, (), None])
        self.assertEqual(records[0].id, fake_id(401))
        self.assertEqual(records[0].start_time, datetime(2026, 12, 8, 12, tzinfo=timezone.utc))
        self.assertEqual(records[1].start_time, datetime(2026, 12, 8, 12, 1, tzinfo=timezone.utc))

    def test_records_skip_malformed_fields(self):
        timestamp = "2026-12-08T12:00:00+02:00"
        valid = {"id": "neighbor", "start_time": timestamp}
        base = {"id": "bad", "start_time": timestamp}
        for malformed in (
            {**base, "recipients": [{"name": "me"}]},
            {**base, "recipients": 5},
            {**base, "recipients": ["me", 3]},
            {**base, "recipients": "me"},
            {**base, "start_time": "2026-12-08T12:00:00"},
            {**base, "start_time": "invalid"},
            {**base, "start_time": 5},
            {"id": "bad"},
            {**base, "id": 7},
            {**base, "id": ""},
            {"start_time": timestamp},
        ):
            with self.subTest(malformed=malformed):
                [record] = parse_records(json.dumps(malformed) + "\n" + json.dumps(valid))
                self.assertEqual(record.id, "neighbor")
                self.assertIsNone(record.recipients)
                self.assertIsNone(record.kind)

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

    def test_webhook_with_extra_argument_is_not_owned(self):
        url = "https://wake.example"
        line = json.dumps({
            "id": fake_id(501), "fulcra_userid": fake_id(100), "url": url, "event": "record.write",
            "arguments": {"fulcra_userid": fake_id(101), "data_types": [f"Event/{fake_id(1)}"],
                          "sources": ["fixture"]},
            "delivery_format": "json",
        })
        [subscription] = parse_webhooks(line, url)
        self.assertIsNone(subscription.owned_channel)

    def test_user_info(self):
        self.assertEqual(parse_user_info(json.dumps({"userid": fake_id(100)})), fake_id(100))

    def test_event_type(self):
        self.assertTrue(is_event_type(f"Event/{fake_id(1)}"))
        for value in ("Event", f"MomentAnnotation/{fake_id(1)}", "Event/" + "F" * 36):
            with self.subTest(value=value):
                self.assertFalse(is_event_type(value))

    def test_malformed_json(self):
        for parse in (
            parse_incoming, parse_outgoing, parse_records,
            parse_own_records, parse_user_info,
            lambda stdout: parse_webhooks(stdout, "https://wake.example"),
        ):
            for stdout in ("{", "[]"):
                with self.subTest(parse=parse, stdout=stdout), self.assertRaises(ValueError):
                    parse(stdout)
