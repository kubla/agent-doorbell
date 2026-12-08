import json
import stat
import subprocess
import sys
import unittest
from dataclasses import replace
from datetime import datetime, timedelta
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from agent_doorbell.model import (
    ChannelRef,
    ChannelState,
    ConnectionEnded,
    ConnectionRequest,
    Kind,
    NewMessage,
    Record,
    State,
    Status,
)
from agent_doorbell.store import StateError, Store


ROOT = Path(__file__).resolve().parents[1]
NOW = datetime.fromisoformat("2026-12-08T09:30:00.123456-05:00")


class StoreTests(unittest.TestCase):
    def setUp(self):
        directory = self.enterContext(TemporaryDirectory(dir=ROOT))
        self.store = Store(Path(directory) / "state")
        first = ChannelRef("peer-1", "Event/first")
        second = ChannelRef("peer-1", "Event/second")
        third = ChannelRef("peer-2", "Event/first")
        self.state = State(
            "our-user",
            True,
            NOW,
            NOW - timedelta(minutes=1),
            {
                first: ChannelState(Status.WANTS_TO_CONNECT, "g1", "d1", "Peer", (), False),
                second: ChannelState(Status.CONNECTED, "g2", "d2", "Peer", ("Event/a", "Event/b"), True),
                third: ChannelState(Status.ENDED, "g3", "d3", "Other", (), False),
            },
            (
                ConnectionRequest("g1", "d1", first, "Peer"),
                ConnectionEnded("g3", third),
                NewMessage(second, Record("r1", NOW, Kind.REPLY, ("agent",))),
                NewMessage(second, Record("r2", NOW, None, None)),
                NewMessage(second, Record("r3", NOW, Kind.MESSAGE, ())),
            ),
            {"msg:r1": NOW, "request:g1": NOW - timedelta(days=1)},
        )

    def test_round_trip(self):
        self.store.save(self.state)
        self.assertEqual(self.store.load(), self.state)
        raw = json.loads(self.store.state_path.read_text(encoding="utf-8"))
        self.assertEqual(raw["v"], 1)
        self.assertEqual(raw["channels"]["peer-1|Event/second"]["status"], "connected")
        self.assertEqual(raw["channels"]["peer-1|Event/second"]["our_channels"], ["Event/a", "Event/b"])
        self.assertEqual(raw["pending"][0], {
            "type": "connection_request", "grant_id": "g1", "datashare_id": "d1",
            "owner": "peer-1", "data_type": "Event/first", "peer_name": "Peer",
        })
        self.assertEqual(raw["pending"][1]["type"], "connection_ended")
        self.assertEqual(raw["pending"][2]["type"], "message")
        self.assertEqual(raw["pending"][2]["record"]["recipients"], ["agent"])
        self.assertEqual(stat.S_IMODE(self.store.state_path.stat().st_mode), 0o600)
        self.assertEqual(stat.S_IMODE(self.store.state_dir.stat().st_mode), 0o700)

    def test_missing_state(self):
        self.assertIsNone(self.store.load())

    def test_invalid_state(self):
        self.store.save(self.state)
        valid = json.loads(self.store.state_path.read_text(encoding="utf-8"))
        for content in (
            "garbage",
            json.dumps(dict(valid, v=2)),
            json.dumps(dict(valid, baselined="true")),
            json.dumps(dict(valid, sweep_cursor="2026-12-08T09:30:00")),
            json.dumps(dict(valid, pending=[dict(valid["pending"][0], type="other")])),
        ):
            with self.subTest(content=content):
                self.store.state_path.write_text(content, encoding="utf-8")
                with self.assertRaisesRegex(
                    StateError, r"^state\.json is unreadable; move it aside to start over$"
                ):
                    self.store.load()

    def test_failed_replace_preserves_previous_state(self):
        self.store.save(self.state)
        previous = self.store.state_path.read_bytes()
        with patch("agent_doorbell.store.os.replace", side_effect=OSError):
            with self.assertRaises(OSError):
                self.store.save(replace(self.state, baselined=False))
        self.assertEqual(self.store.state_path.read_bytes(), previous)
        self.assertEqual(self.store.load(), self.state)

    def test_lock_contention_and_release_after_kill(self):
        script = """
import sys
import time
from pathlib import Path

sys.path.insert(0, sys.argv[1])
from agent_doorbell.store import Store

with Store(Path(sys.argv[2])).lock() as acquired:
    print(acquired, flush=True)
    time.sleep(60)
"""
        with subprocess.Popen(
            [sys.executable, "-c", script, str(ROOT / "src"), str(self.store.state_dir)],
            stdout=subprocess.PIPE,
            text=True,
        ) as child:
            try:
                self.assertEqual(child.stdout.readline(), "True\n")
                with self.store.lock() as acquired:
                    self.assertFalse(acquired)
            finally:
                child.kill()
                child.wait(timeout=5)
        with self.store.lock() as acquired:
            self.assertTrue(acquired)

    def test_heartbeat(self):
        self.assertIsNone(self.store.heartbeat_age(NOW))
        for ok, status in ((True, "ok"), (False, "failed")):
            with self.subTest(ok=ok):
                self.store.write_heartbeat(NOW, ok)
                self.assertEqual(
                    self.store.heartbeat_path.read_text(encoding="utf-8"),
                    f"2026-12-08T14:30:00.123456Z {status}\n",
                )
                self.assertAlmostEqual(self.store.heartbeat_age(NOW), 0)
                self.assertAlmostEqual(
                    self.store.heartbeat_age(NOW + timedelta(seconds=200)), 200
                )
