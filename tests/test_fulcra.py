import ast
import json
import os
from datetime import datetime
from pathlib import Path
import subprocess
import sys
import tempfile
import time
import unittest
from unittest.mock import patch
from uuid import uuid4

from agent_doorbell.fulcra import Fulcra, ListIncoming, WriteForbidden
from agent_doorbell.model import ChannelRef, DataType, DataUpdatesResult, Failed, Ok, Secret, UserId


ROOT = Path(__file__).resolve().parents[1]
FAKE = Path(__file__).with_name("fakes") / "fake_fulcra.py"
TYPE_UUID = "09e6a385-1cce-45b7-b06c-102562b0c5a7"
DATA_TYPE = DataType(f"Event/{TYPE_UUID}")
REF = ChannelRef(UserId("u-peer"), DATA_TYPE)
URL = "https://example.test/wake"
CANARY = "synthetic-test-canary-value"
START = datetime.fromisoformat("2026-12-08T04:00:00.123-05:00")
END = datetime.fromisoformat("2026-12-08T10:00:00+00:00")


class FulcraTests(unittest.TestCase):
    def setUp(self):
        self.scenario = Path(self.enterContext(tempfile.TemporaryDirectory(dir=ROOT)))
        self.marker = f"doorbell-test-{uuid4()}"
        self.enterContext(patch.dict(os.environ, {
            "FAKE_FULCRA_DIR": str(self.scenario),
            "FAKE_MARKER": self.marker,
        }))
        self.cmd = (sys.executable, str(FAKE))
        self.fulcra = Fulcra(self.cmd)

    def test_wrapper_argv_and_allowlist(self):
        self.assertEqual(self.fulcra.list_incoming(), Ok(()))
        self.assertEqual(self.fulcra.list_outgoing(), Ok(()))
        self.assertEqual(self.fulcra.user_info(), Ok(UserId("u-self")))
        self.assertEqual(self.fulcra.webhook_list(URL), Ok(()))
        self.assertEqual(self.fulcra.data_updates(START, END), Ok(DataUpdatesResult({}, ())))
        self.assertEqual(self.fulcra.get_records(REF, START, END), Ok(()))
        self.assertEqual(self.fulcra.get_own_records(DATA_TYPE, START, END), Ok(()))
        self.assertEqual(
            self.fulcra.webhook_create(REF, URL, Secret(CANARY)),
            Ok(f"wh-{TYPE_UUID}"),
        )

        calls = [
            json.loads(line)
            for line in (self.scenario / "calls.jsonl").read_text().splitlines()
        ]
        allowed = (
            ["share", "list-incoming"], ["share", "list-outgoing"],
            ["user-info"], ["webhook", "list"], ["data-updates"],
            ["get-records"], ["webhook", "create"],
        )
        self.assertTrue(all(any(call[:len(prefix)] == prefix for prefix in allowed) for call in calls))
        window = ["2026-12-08T09:00:00Z", "2026-12-08T10:00:00Z"]
        self.assertTrue(calls == [
            ["share", "list-incoming"],
            ["share", "list-outgoing"],
            ["user-info"],
            ["webhook", "list"],
            ["data-updates", *window, "--include-shared"],
            ["get-records", DATA_TYPE, *window, "--user-id", REF.owner],
            ["get-records", DATA_TYPE, *window],
            [
                "webhook", "create", "--event", "record.write", "--url", URL,
                "--secret", CANARY, "--arguments",
                json.dumps({"fulcra_userid": REF.owner, "data_types": [DATA_TYPE]}),
            ],
        ], "Fulcra argv differed from the expected calls")

    def test_proc_imported_only_by_fulcra(self):
        importers = set()
        for path in (ROOT / "src" / "agent_doorbell").glob("*.py"):
            for node in ast.walk(ast.parse(path.read_text())):
                if isinstance(node, (ast.Import, ast.ImportFrom)):
                    modules = [alias.name for alias in node.names]
                    if isinstance(node, ast.ImportFrom) and node.module:
                        modules.append(node.module)
                    if any(name.split(".")[-1] == "proc" for name in modules):
                        importers.add(path.name)
        self.assertEqual(importers, {"fulcra.py"})

    def test_read_only_blocks_webhook_create(self):
        with self.assertRaises(WriteForbidden) as caught:
            Fulcra(self.cmd, read_only=True).webhook_create(REF, URL, Secret(CANARY))
        self.assertTrue(CANARY not in str(caught.exception))
        self.assertFalse((self.scenario / "calls.jsonl").exists())

    def test_nonzero_exit(self):
        (self.scenario / "mode").write_text("fail")
        self.assertEqual(self.fulcra.list_incoming(), Failed("exit", "ListIncoming exit 1"))

    def test_webhook_failure_detail_omits_secret(self):
        (self.scenario / "fail_on").write_text("webhook create\n")
        self.assertEqual(self.fulcra.user_info(), Ok("u-self"))
        result = self.fulcra.webhook_create(REF, URL, Secret(CANARY))
        self.assertIsInstance(result, Failed)
        self.assertTrue(CANARY not in result.detail)
        self.assertEqual(result, Failed("exit", "WebhookCreate exit 1"))

    def test_missing_binary(self):
        fulcra = Fulcra((str(self.scenario / "missing"),))
        self.assertEqual(fulcra.list_incoming(), Failed("missing", "ListIncoming"))

    def test_unparseable_output(self):
        (self.scenario / "incoming.jsonl").write_text("unparseable")
        self.assertEqual(self.fulcra.list_incoming(), Failed("parse", "ListIncoming"))

    def test_hang_times_out(self):
        (self.scenario / "mode").write_text("hang")
        fulcra = Fulcra(self.cmd, grace_s=0.2, timeouts={ListIncoming: 0.3})
        self.assertEqual(fulcra.list_incoming(), Failed("timeout", "ListIncoming"))

    def test_timeout_does_not_leave_grandchildren(self):
        (self.scenario / "mode").write_text("spawn-grandchild")
        fulcra = Fulcra(self.cmd, grace_s=0.2, timeouts={ListIncoming: 0.3})
        for iteration in range(50):
            with self.subTest(iteration=iteration):
                self.assertEqual(fulcra.list_incoming(), Failed("timeout", "ListIncoming"))
                deadline = time.monotonic() + 1
                while True:
                    check = subprocess.run(
                        ["pgrep", "-f", self.marker],
                        stdout=subprocess.DEVNULL,
                        check=False,
                    )
                    if check.returncode != 0 or time.monotonic() >= deadline:
                        break
                    time.sleep(0.02)
                self.assertEqual(check.returncode, 1)
