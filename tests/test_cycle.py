import hmac
import json
import os
import subprocess
import sys
import unittest
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import Mock, patch

from agent_doorbell.cycle import Deps, run_cycle, run_daemon
from agent_doorbell.fulcra import Fulcra
from agent_doorbell.model import ChannelRef, Config, Ok, Secret, Status
from agent_doorbell.store import Store
from agent_doorbell.wake import WakeResponse
from tests.fakes.allowlist import assert_allowlisted
from tests.fakes.receiver import Receiver

ROOT = Path(__file__).resolve().parents[1]
FAKE = Path(__file__).with_name("fakes") / "fake_fulcra.py"
NOW = datetime(2026, 12, 8, 14, tzinfo=UTC)
CANARY = "0123456789abcdef0123456789abcdef"


def event(number):
    return f"Event/00000000-0000-4000-8000-{number:012d}"


class CycleTests(unittest.TestCase):
    def setUp(self):
        self.scenario = Path(self.enterContext(TemporaryDirectory(dir=ROOT)))
        self.store = Store(self.scenario / "state")
        self.logs = []
        self.enterContext(patch.dict(os.environ, {
            "FAKE_FULCRA_DIR": str(self.scenario),
            "DOORBELL_TESTING": "1",
            "no_proxy": "127.0.0.1",
        }))
        self.addCleanup(self.check_canary)
        self.addCleanup(lambda: assert_allowlisted(self, self.calls()))
        self.jsonl("outgoing.jsonl", *(
            {"fulcra_data_types": [event(10 + n)], "permissions": [
                {"allowed_fulcra_userid": f"peer-{n}"},
            ]}
            for n in (1, 2, 3)
        ))
        self.incoming(1, 2, 3, 4)

    def deps(self, url, *, read_only=False, sweep_interval_s=60):
        cfg = Config(url, "github-hmac", Secret(CANARY), ("me",), frozenset(),
                     (sys.executable, str(FAKE)), self.store.state_dir,
                     sweep_interval_s=sweep_interval_s)
        return Deps(
            Fulcra(cfg.fulcra_cmd, read_only=read_only), cfg, self.store,
            log=lambda event, **fields: self.logs.append((event, fields)), version="0.1.0",
        )

    def receiver(self, statuses=(200,)):
        receiver = self.enterContext(Receiver(statuses))
        self.addCleanup(self.check_requests, receiver)
        return receiver

    def check_requests(self, receiver):
        for headers, body in receiver.requests:
            self.assertTrue(CANARY.encode() not in body, "Canary leaked to wake body")
            for name, value in headers.items():
                if name.lower() != "x-hub-signature-256":
                    self.assertTrue(CANARY not in name and CANARY not in value,
                                    "Canary leaked to wake headers")

    def check_canary(self):
        for path in (self.store.state_path, self.store.heartbeat_path):
            if path.exists():
                self.assertTrue(CANARY not in path.read_text(), f"Canary leaked to {path.name}")
        self.assertTrue(CANARY not in repr(self.logs), "Canary leaked to cycle logs")

    def jsonl(self, name, *rows):
        path = self.scenario / name
        path.parent.mkdir(exist_ok=True)
        path.write_text("".join(json.dumps(row) + "\n" for row in rows))

    def incoming(self, *numbers, owners=None):
        owners = owners or {}
        self.jsonl("incoming.jsonl", *(
            {
                "grant_type": "user", "grant_id": f"grant-{n}", "datashare_id": f"share-{n}",
                "datashare_name": "connect-our-agents invitation",
                "sharing_fulcra_userid": owners.get(n, f"peer-{n}"),
                "sharing_fulcra_user_name": f"Peer {n}",
                "fulcra_data_types": [event(n)],
            }
            for n in numbers
        ))

    def records(self, channel, *rows):
        self.jsonl(f"records/{channel.replace('/', '_')}.jsonl", *(
            {"start_time": "2026-12-08T13:45:00Z", **row} for row in rows
        ))

    def calls(self):
        path = self.scenario / "calls.jsonl"
        return [json.loads(line) for line in path.read_text().splitlines()] if path.exists() else []

    def owned_webhooks(self, url, *numbers):
        self.jsonl("webhooks.jsonl", *(
            {"id": f"wh-{n}", "fulcra_userid": "u-self", "url": url, "event": "record.write",
             "arguments": {"fulcra_userid": f"peer-{n}", "data_types": [event(n)]},
             "delivery_format": "json"}
            for n in numbers
        ))

    def baseline(self, deps):
        return self.run_checked_cycle(deps, NOW)

    def run_checked_cycle(self, deps, now, *, dry_run=False):
        report = run_cycle(deps, now, dry_run=dry_run)
        self.assertTrue(CANARY not in repr(report), "Canary leaked to CycleReport")
        return report

    def test_silent_baseline(self):
        receiver = self.receiver()
        self.records(event(1), {"id": "old", "kind": "message"})
        result = self.baseline(self.deps(receiver.url))

        self.assertEqual(result.outcome, "ok")
        self.assertEqual(receiver.requests, [])
        self.assertEqual(len([call for call in self.calls() if call[:2] == ["webhook", "create"]]), 3)
        self.assertTrue(any(
            CANARY in call for call in self.calls() if call[:2] == ["webhook", "create"]
        ), "Canary missing from fake CLI webhook create argv")
        self.assertFalse(any(call[0] == "get-records" for call in self.calls()))
        state = self.store.load()
        self.assertTrue(state.baselined)
        self.assertEqual(state.sweep_cursor, NOW)
        self.assertEqual(state.last_reconcile, NOW)
        self.assertEqual(state.pending, ())
        self.assertEqual(
            [state.channels[ChannelRef(f"peer-{n}", event(n))].status for n in range(1, 5)],
            [Status.CONNECTED] * 3 + [Status.WANTS_TO_CONNECT],
        )

    def test_quiet_cycle_prunes_seen_on_save(self):
        send = Mock()
        deps = replace(self.deps("https://example.invalid/wake", sweep_interval_s=900), send=send)
        self.baseline(deps)
        seen = {"ancient": NOW - timedelta(days=45), "recent": NOW}
        self.store.save(replace(self.store.load(), seen=seen))

        self.run_checked_cycle(deps, NOW + timedelta(minutes=1))

        send.assert_not_called()
        self.assertEqual(json.loads(self.store.state_path.read_text())["seen"], {"recent": NOW.isoformat()})

    def test_daemon_reconciles_only_on_startup_with_fresh_state(self):
        deps = self.deps("https://wake.example", sweep_interval_s=7200)
        self.baseline(deps)
        restart_time = NOW + timedelta(minutes=1)
        call_count = len(self.calls())
        self.run_checked_cycle(deps, restart_time)
        self.assertNotIn(["webhook", "list"], self.calls()[call_count:])

        call_count = len(self.calls())
        list_counts = []

        def sleep(_delay):
            list_counts.append(self.calls()[call_count:].count(["webhook", "list"]))
            if len(list_counts) == 2:
                raise StopIteration

        with self.assertRaises(StopIteration):
            run_daemon(deps, lambda: restart_time, sleep)
        self.assertEqual(list_counts, [1, 1])

    def test_hourly_reconcile_recreates_missing_webhook(self):
        deps = replace(self.deps("https://wake.example", sweep_interval_s=7200), send=Mock())
        self.baseline(deps)
        self.owned_webhooks(deps.cfg.wake_url, 1, 2)

        call_count = len(self.calls())
        self.run_checked_cycle(deps, NOW + timedelta(minutes=59))
        calls = self.calls()[call_count:]
        self.assertFalse(any(call[:2] in (["webhook", "list"], ["webhook", "create"]) for call in calls))

        call_count = len(self.calls())
        self.run_checked_cycle(deps, NOW + timedelta(minutes=60))
        calls = self.calls()[call_count:]
        self.assertEqual(calls.count(["webhook", "list"]), 1)
        creates = [json.loads(call[-1]) for call in calls if call[:2] == ["webhook", "create"]]
        self.assertEqual(creates, [{"fulcra_userid": "peer-3", "data_types": [event(3)]}])
        channels = self.store.load().channels
        for n in (1, 2, 3):
            self.assertTrue(channels[ChannelRef(f"peer-{n}", event(n))].has_webhook)

    def test_reconcile_adopts_existing_owned_webhook(self):
        deps = replace(self.deps("https://wake.example", sweep_interval_s=7200), send=Mock())
        self.baseline(deps)
        state = self.store.load()
        peer = ChannelRef("peer-1", event(1))
        channels = dict(state.channels)
        channels[peer] = replace(channels[peer], has_webhook=False)
        self.store.save(replace(state, channels=channels))
        self.owned_webhooks(deps.cfg.wake_url, 1, 2, 3)

        call_count = len(self.calls())
        self.run_checked_cycle(deps, NOW + timedelta(minutes=60))
        self.assertTrue(self.store.load().channels[peer].has_webhook)
        self.run_checked_cycle(deps, NOW + timedelta(minutes=61))
        self.assertFalse(any(call[:2] == ["webhook", "create"] for call in self.calls()[call_count:]))

    def test_new_request_wakes_once_with_signature(self):
        receiver = self.receiver()
        deps = self.deps(receiver.url, sweep_interval_s=900)
        self.baseline(deps)
        self.incoming(1, 2, 3, 4, 5)
        result = self.run_checked_cycle(deps, NOW + timedelta(minutes=1))
        self.assertEqual(result.wake_status, 200)
        [(headers, body)] = receiver.requests
        [item] = json.loads(body)["items"]
        self.assertEqual((item["type"], item["grant_id"]), ("connection_request", "grant-5"))
        signature = hmac.new(CANARY.encode(), body, "sha256").hexdigest()
        self.assertTrue(hmac.compare_digest(headers["X-Hub-Signature-256"], f"sha256={signature}"))

        call_count = len(self.calls())
        self.run_checked_cycle(deps, NOW + timedelta(minutes=2))
        self.assertEqual(len(receiver.requests), 1)
        self.assertCountEqual(self.calls()[call_count:], [["share", "list-incoming"], ["share", "list-outgoing"]])

    def test_new_channel_from_connected_owner_subscribes_after_share_back(self):
        self.check_new_channel_from_connected_owner(pin=False)

    def test_new_channel_from_connected_owner_subscribes_after_pinning(self):
        self.check_new_channel_from_connected_owner(pin=True)

    def check_new_channel_from_connected_owner(self, *, pin):
        send = Mock(return_value=Ok(WakeResponse(200, "")))
        deps = replace(self.deps("https://example.invalid/wake"), send=send)
        self.baseline(deps)
        previous = self.store.load().channels
        established = ChannelRef("peer-1", event(1))
        new = ChannelRef("peer-1", event(5))
        self.incoming(1, 2, 3, 4, 5, owners={5: "peer-1"})
        call_count = len(self.calls())

        self.run_checked_cycle(deps, NOW + timedelta(minutes=1))
        self.run_checked_cycle(deps, NOW + timedelta(minutes=2))
        send.assert_called_once()
        _, body, _ = send.call_args.args
        [item] = json.loads(body)["items"]
        self.assertEqual((item["type"], item["grant_id"]), ("connection_request", "grant-5"))
        channels = self.store.load().channels
        self.assertEqual(channels[established], previous[established])
        self.assertEqual(channels[new].status, Status.WANTS_TO_CONNECT)
        self.assertEqual(channels[new].our_outboxes_at_request, (event(11),))
        self.assertFalse(any(call[:2] == ["webhook", "create"] for call in self.calls()[call_count:]))

        expected = previous[established]
        if pin:
            deps = replace(deps, cfg=replace(deps.cfg, pins=frozenset({new})))
        else:
            with (self.scenario / "outgoing.jsonl").open("a") as file:
                file.write(json.dumps({
                    "fulcra_data_types": [event(21)],
                    "permissions": [{"allowed_fulcra_userid": "peer-1"}],
                }) + "\n")
            expected = replace(expected, our_channels=(event(11), event(21)))
        self.run_checked_cycle(deps, NOW + timedelta(minutes=3))
        channels = self.store.load().channels
        self.assertEqual(channels[established], expected)
        self.assertEqual(channels[new].status, Status.CONNECTED)
        self.assertTrue(channels[new].has_webhook)
        send.assert_called_once()

    def test_disappearing_share_wakes_once(self):
        send = Mock(return_value=Ok(WakeResponse(200, "")))
        deps = replace(self.deps("https://example.invalid/wake"), send=send)
        self.baseline(deps)
        self.incoming(3, 4, 2)
        call_count = len(self.calls())
        self.run_checked_cycle(deps, NOW + timedelta(minutes=1))
        window = ["2026-12-08T13:30:00Z", "2026-12-08T14:01:00Z"]
        self.assertCountEqual(self.calls()[call_count:], [
            ["share", "list-incoming"], ["share", "list-outgoing"],
            ["get-records", event(3), *window, "--user-id", "peer-3"],
            ["get-records", event(2), *window, "--user-id", "peer-2"],
        ])
        self.run_checked_cycle(deps, NOW + timedelta(minutes=2))
        send.assert_called_once()
        _, body, _ = send.call_args.args
        [item] = json.loads(body)["items"]
        self.assertEqual((item["type"], item["grant_id"]), ("connection_ended", "grant-1"))

    def prepare_sweep(self, deps):
        cursor = NOW - timedelta(minutes=20)
        self.run_checked_cycle(deps, cursor)
        return cursor

    def test_sweep_finds_message_without_webhook_at_60_seconds(self):
        receiver = self.receiver()
        deps = self.deps(receiver.url, sweep_interval_s=60)
        self.baseline(deps)
        self.records(event(1), {
            "id": "batch-message", "kind": "message", "start_time": "2026-12-08T14:00:05Z",
        })

        self.run_checked_cycle(deps, NOW + timedelta(seconds=60))

        [(_, body)] = receiver.requests
        [item] = json.loads(body)["items"]
        self.assertEqual(item["record_id"], "batch-message")

    def test_sweep_waits_for_900_second_interval(self):
        receiver = self.receiver()
        deps = self.deps(receiver.url, sweep_interval_s=900)
        self.baseline(deps)
        self.records(event(1), {
            "id": "batch-message", "kind": "message", "start_time": "2026-12-08T14:00:05Z",
        })

        self.run_checked_cycle(deps, NOW + timedelta(seconds=60))
        self.assertFalse(any(call[0] == "get-records" for call in self.calls()))
        self.assertFalse(any(event == "sweep_ok" for event, _ in self.logs))
        self.assertEqual(receiver.requests, [])

        self.run_checked_cycle(deps, NOW + timedelta(seconds=900))
        [(_, body)] = receiver.requests
        [item] = json.loads(body)["items"]
        self.assertEqual(item["record_id"], "batch-message")

    def test_sweep_skips_malformed_peer_records(self):
        deps = self.deps("https://example.invalid/wake")
        self.incoming(1, 2)
        self.prepare_sweep(deps)
        self.records(event(1),
                     {"id": "bad-recipients", "kind": "message", "recipients": [{"name": "me"}]},
                     {"id": "naive-time", "kind": "message", "start_time": "2026-12-08T13:45:00"})
        self.records(event(2), {"id": "valid", "kind": "message", "recipients": ["me"]})

        for now, status in ((NOW, 503), (NOW + timedelta(minutes=1), 200)):
            with self.subTest(status=status):
                send = Mock(return_value=Ok(WakeResponse(status, "")))
                result = self.run_checked_cycle(replace(deps, send=send), now)
                self.assertEqual(result.outcome, "ok")
                self.assertEqual(result.wake_status, status)
                send.assert_called_once()
                [item] = json.loads(send.call_args.args[1])["items"]
                self.assertEqual((item["type"], item["peer_userid"], item["record_id"]),
                                 ("message", "peer-2", "valid"))
                state = self.store.load()
                self.assertEqual(state.sweep_cursor, now)
                self.assertEqual([item.record.id for item in state.pending],
                                 ["valid"] if status == 503 else [])

    def test_sweep_continues_after_peer_read_failure(self):
        self.check_partial_sweep("fail_on", event(2), "exit")

    def test_sweep_continues_after_peer_read_timeout(self):
        self.check_partial_sweep("hang_on", event(2), "timeout")

    def test_sweep_continues_after_own_read_failure(self):
        self.check_partial_sweep("fail_on", event(12), "exit")

    def check_partial_sweep(self, control, data_type, kind):
        send = Mock(return_value=Ok(WakeResponse(200, "")))
        deps = replace(self.deps("https://example.invalid/wake"), send=send)
        if kind == "timeout":
            deps = replace(deps, fulcra=Fulcra(deps.cfg.fulcra_cmd, attempt_timeout_s=1.0))
        cursor = self.prepare_sweep(deps)
        for n in (1, 2, 3):
            self.records(event(n), {"id": f"message-{n}", "kind": "message"})
        (self.scenario / control).write_text(f"get-records {data_type}")
        fields = {"call": "GetRecords", "kind": kind}
        if kind == "exit":
            (self.scenario / "stderr").write_text("service unavailable")
            fields["stderr"] = "service unavailable"

        self.run_checked_cycle(deps, NOW)

        send.assert_called_once()
        _, body, _ = send.call_args.args
        self.assertCountEqual(
            [item["record_id"] for item in json.loads(body)["items"]], ["message-1", "message-3"]
        )
        self.assertEqual([log for log in self.logs if log[0] == "sweep_failed"], [("sweep_failed", fields)])
        self.assertFalse(any(event == "sweep_ok" for event, _ in self.logs))
        self.assertEqual(self.store.load().sweep_cursor, cursor)

        (self.scenario / control).unlink()
        send.reset_mock()
        retry = NOW + timedelta(minutes=1)
        self.run_checked_cycle(deps, retry)
        send.assert_called_once()
        _, body, _ = send.call_args.args
        [item] = json.loads(body)["items"]
        self.assertEqual(item["record_id"], "message-2")
        self.assertEqual(self.store.load().sweep_cursor, retry)

    def test_sweep_checks_both_own_channels_for_answers(self):
        send = Mock(return_value=Ok(WakeResponse(200, "")))
        deps = replace(self.deps("https://example.invalid/wake"), send=send,
                       clock=iter((10.0, 13.125)).__next__)
        outgoing = self.scenario / "outgoing.jsonl"
        with outgoing.open("a") as file:
            file.write(json.dumps({
                "fulcra_data_types": [event(21)],
                "permissions": [{"allowed_fulcra_userid": "peer-1"}],
            }) + "\n")
        self.prepare_sweep(deps)
        self.records(event(1),
                     {"id": "unanswered", "kind": "message", "recipients": ["me"]},
                     {"id": "acked", "kind": "reply", "recipients": ["all"]},
                     {"id": "answered", "kind": "message"},
                     {"id": "ack", "kind": "ack"},
                     {"id": "other", "kind": "message", "recipients": ["other"]})
        self.records(event(2), {"id": "peer-ack", "kind": "ack"})
        self.records(event(11), {"id": "our-ack", "kind": "ack", "in_reply_to": "acked"})
        self.records(event(21), {"id": "our-reply", "kind": "reply", "in_reply_to": "answered"})
        call_count = len(self.calls())

        self.run_checked_cycle(deps, NOW)

        send.assert_called_once()
        _, body, _ = send.call_args.args
        [item] = json.loads(body)["items"]
        self.assertEqual((item["type"], item["record_id"]), ("message", "unanswered"))
        self.assertEqual([fields for event, fields in self.logs if event == "sweep_ok"],
                         [{"channels": 3, "records": 6, "ms": 3125}])
        window = ["2026-12-08T13:10:00Z", "2026-12-08T14:00:00Z"]
        self.assertCountEqual(self.calls()[call_count:], [
            ["share", "list-incoming"], ["share", "list-outgoing"],
            ["get-records", event(1), *window, "--user-id", "peer-1"],
            ["get-records", event(11), *window],
            ["get-records", event(21), *window],
            ["get-records", event(2), *window, "--user-id", "peer-2"],
            ["get-records", event(3), *window, "--user-id", "peer-3"],
        ])
        self.assertEqual(self.store.load().sweep_cursor, NOW)

    def test_sweep_with_no_messages_skips_own_channel(self):
        deps = self.deps("http://127.0.0.1:1/wake")
        self.prepare_sweep(deps)
        self.records(event(1), {"id": "ack", "kind": "ack"})

        result = self.run_checked_cycle(deps, NOW)

        self.assertIsNone(result.wake_status)
        self.assertCountEqual(
            [call[1] for call in self.calls() if call[0] == "get-records"],
            [event(1), event(2), event(3)],
        )
        self.assertEqual(self.store.load().sweep_cursor, NOW)

    def test_sweep_with_no_connected_channels_advances_cursor(self):
        deps = replace(self.deps("https://example.invalid/wake"), clock=iter((1.0, 1.25)).__next__)
        self.incoming(4)
        self.prepare_sweep(deps)
        call_count = len(self.calls())
        self.run_checked_cycle(deps, NOW)
        self.assertCountEqual(self.calls()[call_count:], [["share", "list-incoming"], ["share", "list-outgoing"]])
        self.assertEqual([fields for event, fields in self.logs if event == "sweep_ok"],
                         [{"channels": 0, "records": 0, "ms": 250}])
        self.assertEqual(self.store.load().sweep_cursor, NOW)

    def test_pending_survives_500_then_delivers(self):
        receiver = self.receiver((500, 200))
        deps = self.deps(receiver.url)
        self.baseline(deps)
        self.incoming(1, 2, 3, 4, 5)

        first = self.run_checked_cycle(deps, NOW + timedelta(minutes=1))
        self.assertEqual(first.wake_status, 500)
        self.assertEqual([item.key for item in self.store.load().pending], ["request:grant-5"])
        second = self.run_checked_cycle(deps, NOW + timedelta(minutes=2))
        self.assertEqual(second.wake_status, 200)
        self.assertEqual(self.store.load().pending, ())
        self.assertIn("request:grant-5", self.store.load().seen)
        self.run_checked_cycle(deps, NOW + timedelta(minutes=3))
        self.assertEqual(len(receiver.requests), 2)
        self.assertEqual(
            json.loads(receiver.requests[0][1])["items"], json.loads(receiver.requests[1][1])["items"]
        )

    def test_poll_failure_preserves_state_and_writes_failed_heartbeat(self):
        receiver = self.receiver()
        deps = self.deps(receiver.url)
        self.baseline(deps)
        before = self.store.state_path.read_bytes()
        (self.scenario / "fail_on").write_text("share list-incoming\n")
        (self.scenario / "stderr").write_text("service unavailable")
        result = self.run_checked_cycle(deps, NOW + timedelta(minutes=1))

        self.assertEqual(result.outcome, "failed")
        self.assertEqual(self.store.state_path.read_bytes(), before)
        self.assertEqual(self.store.heartbeat_path.read_text(), "2026-12-08T14:01:00Z failed\n")
        self.assertEqual(receiver.requests, [])
        self.assertIn(("poll_failed", {
            "call": "ListIncoming", "kind": "exit", "stderr": "service unavailable",
        }), self.logs)

    def test_lock_held_by_another_process(self):
        script = """
import sys
from pathlib import Path
from agent_doorbell.store import Store

with Store(Path(sys.argv[1])).lock() as acquired:
    print(acquired, flush=True)
    sys.stdin.read()
"""
        with subprocess.Popen(
            [sys.executable, "-c", script, str(self.store.state_dir)],
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True,
            env={**os.environ, "PYTHONPATH": str(ROOT / "src")},
        ) as child:
            try:
                self.assertEqual(child.stdout.readline(), "True\n")
                result = self.baseline(self.deps("http://127.0.0.1:1/wake"))
                self.assertEqual(result.outcome, "skipped_locked")
                self.assertEqual(self.calls(), [])
                self.assertEqual(self.logs, [("skip_locked", {})])
            finally:
                child.stdin.close()
                child.wait(timeout=5)

    def test_dry_run_previews_creates_and_wake(self):
        receiver = self.receiver()
        self.baseline(self.deps(receiver.url))
        state = self.store.load()
        missing = ChannelRef("peer-1", event(1))
        channels = dict(state.channels)
        channels[missing] = replace(channels[missing], has_webhook=False)
        self.store.save(replace(state, channels=channels))
        self.owned_webhooks(receiver.url, 2, 3)
        before = self.store.state_path.stat().st_mtime_ns
        heartbeat = self.store.heartbeat_path.stat().st_mtime_ns
        call_count = len(self.calls())
        self.incoming(1, 2, 3, 4, 5)

        result = self.run_checked_cycle(self.deps(receiver.url, read_only=True), NOW + timedelta(minutes=1), dry_run=True)

        self.assertEqual(result.outcome, "ok")
        self.assertEqual(result.planned_creates, (missing,))
        [item] = json.loads(result.wake_body)["items"]
        self.assertEqual(item["type"], "connection_request")
        self.assertEqual(self.store.state_path.stat().st_mtime_ns, before)
        self.assertEqual(self.store.heartbeat_path.stat().st_mtime_ns, heartbeat)
        self.assertEqual(receiver.requests, [])
        self.assertFalse(any(call[:2] == ["webhook", "create"] for call in self.calls()[call_count:]))

    def test_share_subscription_opt_in_and_adoption(self):
        deps = self.deps("https://wake.example")
        deps = replace(deps, cfg=replace(deps.cfg, share_events=True))
        self.incoming()
        self.assertTrue(run_cycle(deps, NOW, dry_run=True).create_share)
        self.assertFalse(self.store.state_path.exists())
        self.baseline(deps)
        self.assertEqual(self.store.load().share_webhook_id, "wh-share")
        self.jsonl("webhooks.jsonl", {"url": deps.cfg.wake_url, "event": "share.received", "id": "existing"})
        run_cycle(deps, NOW, reconcile=True)
        self.assertEqual(self.store.load().share_webhook_id, "existing")
        self.assertEqual(len([c for c in self.calls() if c[:2] == ["webhook", "create"]]), 1)
        self.assertEqual(run_cycle(self.deps(deps.cfg.wake_url), NOW, reconcile=True).unmanaged, ("existing",))

    def test_uncertain_inventory_defers_all_creates_then_retries(self):
        deps = self.deps("https://wake.example")
        deps = replace(deps, cfg=replace(deps.cfg, share_events=True))
        control = self.scenario / "fail_on"
        control.write_text("webhook list\n")
        self.assertTrue(self.baseline(deps).list_failed)
        self.assertFalse(any(c[:2] == ["webhook", "create"] for c in self.calls()))
        control.unlink()
        run_cycle(deps, NOW + timedelta(seconds=5))
        self.assertEqual(len([c for c in self.calls() if c[:2] == ["webhook", "create"]]), 4)

    def test_new_grant_catches_greeting_without_moving_global_cursor(self):
        receiver = self.receiver()
        deps = replace(self.deps(receiver.url, sweep_interval_s=900),
                       read_clock=lambda: NOW + timedelta(seconds=9))
        self.incoming(1)
        self.baseline(deps)
        self.incoming(1, 2)
        self.owned_webhooks(receiver.url, 1)
        self.records(event(2), {"id": "greeting", "kind": "message", "start_time": "2026-12-08T14:00:07Z"})
        run_cycle(deps, NOW + timedelta(seconds=5), reconcile=True)
        calls = self.calls()
        read = next(c for c in calls if c[0] == "get-records")
        self.assertEqual(read[1], event(2))
        self.assertEqual(read[3], "2026-12-08T14:00:09Z")
        self.assertLess(max(i for i,c in enumerate(calls) if c[:2] == ["webhook", "create"]), calls.index(read))
        self.assertEqual(self.store.load().sweep_cursor, NOW)
        self.assertEqual(json.loads(receiver.requests[0][1])["items"][0]["record_id"], "greeting")
        run_cycle(deps, NOW + timedelta(seconds=10), reconcile=True)
        self.assertEqual(len(receiver.requests), 1)

    def test_scope_and_explicit_recipients(self):
        receiver = self.receiver()
        deps = self.deps(receiver.url)
        ref = ChannelRef("peer-1", event(1))
        deps = replace(deps, cfg=replace(deps.cfg, peers_only=True, pins=frozenset({ref}),
                                        include_unaddressed=False))
        self.assertEqual(self.baseline(deps).planned_creates, (ref,))
        self.records(event(1), {"id": "omit", "kind": "reply"},
                     {"id": "broadcast", "kind": "message", "recipients": ["all"]})
        run_cycle(deps, NOW + timedelta(seconds=61))
        self.assertEqual(list(self.store.load().channels), [ref])
        self.assertEqual([i["record_id"] for i in json.loads(receiver.requests[0][1])["items"]], ["broadcast"])

    def test_direct_claim_and_completion_suppress_only_matching_owner_and_channel(self):
        from agent_doorbell.ledger import Ledger
        receiver = self.receiver()
        deps = self.deps(receiver.url)
        self.baseline(deps)
        ref = ChannelRef("peer-1", event(1))
        for n in (1, 2):
            self.records(event(n), {"id": "same", "kind": "message"})
        ledger = Ledger(self.store)
        code, token = ledger.update(ref, "same", NOW, None)
        self.assertEqual(code, 0)
        self.assertEqual(ledger.update(ref, "same", NOW, None)[0], 75)
        run_cycle(deps, NOW + timedelta(seconds=61))
        self.assertEqual([i["peer_userid"] for i in json.loads(receiver.requests[0][1])["items"]], ["peer-2"])
        self.assertEqual(self.store.load().pending[0].ref, ref)
        self.assertEqual(ledger.update(ref, "same", NOW, token)[0], 0)
        self.assertEqual(Ledger(self.store).update(ref, "same", NOW, None)[0], 10)
        run_cycle(deps, NOW + timedelta(seconds=122))
        self.assertEqual(len(receiver.requests), 1)
        self.assertFalse(self.store.load().pending)

    def test_crashed_handler_recovers_and_old_token_cannot_complete(self):
        from agent_doorbell.ledger import Ledger
        receiver = self.receiver((200, 200))
        deps = self.deps(receiver.url)
        deps = replace(deps, cfg=replace(deps.cfg, require_completion=True))
        self.baseline(deps)
        ref = ChannelRef("peer-1", event(1))
        self.records(event(1), {"id": "retry", "kind": "message"})
        run_cycle(deps, NOW + timedelta(minutes=1))
        ledger = Ledger(self.store)
        _, token = ledger.update(ref, "retry", NOW + timedelta(minutes=2), None)
        run_cycle(deps, NOW + timedelta(minutes=11))
        self.assertEqual(len(receiver.requests), 1)
        later = NOW + timedelta(minutes=13)
        run_cycle(deps, later)
        self.assertEqual(len(receiver.requests), 2)
        _, fresh = ledger.update(ref, "retry", later, None)
        self.assertEqual(ledger.update(ref, "retry", later, token)[0], 4)
        self.assertEqual(ledger.update(ref, "retry", later, fresh)[0], 0)
        run_cycle(deps, later + timedelta(minutes=1))
        self.assertFalse(self.store.load().pending)

    def test_pending_share_retains_window_after_approval_and_read_failure(self):
        receiver = self.receiver()
        deps = self.deps(receiver.url)
        self.incoming(1)
        self.baseline(deps)
        self.incoming(1, 4)
        ref = ChannelRef("peer-4", event(4))
        run_cycle(deps, NOW + timedelta(seconds=5))
        run_cycle(deps, NOW + timedelta(hours=2))
        self.assertEqual(self.store.load().channels[ref].catch_up_from, NOW + timedelta(seconds=5))
        with (self.scenario / "outgoing.jsonl").open("a") as f:
            print(json.dumps({"fulcra_data_types": [event(14)],
                              "permissions": [{"allowed_fulcra_userid": "peer-4"}]}), file=f)
        control = self.scenario / "fail_on"
        control.write_text("get-records " + event(4))
        run_cycle(deps, NOW + timedelta(hours=2, seconds=1))
        self.assertIsNotNone(self.store.load().channels[ref].catch_up_from)
        control.unlink()
        run_cycle(deps, NOW + timedelta(hours=2, seconds=2))
        self.assertIsNone(self.store.load().channels[ref].catch_up_from)
        self.assertEqual(self.calls()[-1][2], "2026-12-08T13:59:05Z")
        self.assertEqual(self.store.load().sweep_cursor, NOW + timedelta(hours=2))

    def test_expired_and_other_destination_cannot_satisfy_share_subscription(self):
        deps = self.deps("https://wake.example")
        deps = replace(deps, cfg=replace(deps.cfg, share_events=True))
        self.jsonl("webhooks.jsonl",
                   {"url": deps.cfg.wake_url, "event": "share.received", "id": "expired",
                    "expires_at": NOW.isoformat(), "arguments": {}},
                   {"url": "https://elsewhere.example", "event": "share.received", "id": "other"})
        self.assertTrue(run_cycle(deps, NOW, dry_run=True).create_share)
