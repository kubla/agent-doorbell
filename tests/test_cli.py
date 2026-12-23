import io
import json
import os
import stat
import sys
import tomllib
import unittest
from contextlib import redirect_stderr, redirect_stdout
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from agent_doorbell.cli import main
from agent_doorbell.store import Store
from tests.fakes.allowlist import assert_allowlisted
from tests.fakes.receiver import Receiver

ROOT = Path(__file__).resolve().parents[1]
FAKE = Path(__file__).with_name("fakes") / "fake_fulcra.py"
CANARY = "doorbell-cli-canary-79c81780e369"
WAKE_URL = "https://example.invalid/wake"
CHANNEL = "Event/00000000-0000-4000-8000-000000000001"


class CLITest(unittest.TestCase):
    def test_version(self):
        output = io.StringIO()
        with redirect_stdout(output), self.assertRaises(SystemExit) as exit_context:
            main(["--version"])

        self.assertEqual(exit_context.exception.code, 0)
        with (ROOT / "pyproject.toml").open("rb") as project_file:
            version = tomllib.load(project_file)["project"]["version"]
        self.assertEqual(output.getvalue(), f"doorbell {version}\n")


class CLICommandTest(unittest.TestCase):
    def setUp(self):
        self.scenario = Path(self.enterContext(TemporaryDirectory(dir=ROOT)))
        self.config = self.scenario / "config" / "config.toml"
        self.store = Store(self.scenario / "state")
        self.enterContext(patch.dict(os.environ, {
            "DOORBELL_CONFIG": str(self.config),
            "DOORBELL_STATE_DIR": str(self.store.state_dir),
            "DOORBELL_WAKE_SECRET": CANARY,
            "DOORBELL_WAKE_URL": WAKE_URL,
            "DOORBELL_TESTING": "1",
            "FAKE_FULCRA_DIR": str(self.scenario),
            "no_proxy": "127.0.0.1",
        }))
        self.addCleanup(self.check_canary_files)
        self.addCleanup(lambda: assert_allowlisted(self, self.calls()))

    def check_canary_files(self):
        for path in (self.store.state_path, self.store.heartbeat_path,
                     self.store.state_dir / "doorbell.log"):
            if path.exists():
                self.assertTrue(CANARY not in path.read_text(), f"Canary leaked to {path.name}")

    def invoke(self, *args, code=0):
        stdout, stderr = io.StringIO(), io.StringIO()
        with redirect_stdout(stdout), redirect_stderr(stderr):
            result = main(list(args))
        self.assertTrue(CANARY not in stdout.getvalue(), "Canary leaked to stdout")
        self.assertTrue(CANARY not in stderr.getvalue(), "Canary leaked to stderr")
        self.assertEqual(result, code)
        if code != 3:
            self.assertEqual(stderr.getvalue(), "")
        return stdout.getvalue(), stderr.getvalue()

    def configure(self, url=WAKE_URL):
        os.environ["DOORBELL_WAKE_URL"] = url
        self.config.parent.mkdir(mode=0o700)
        self.config.touch(mode=0o600)
        self.config.write_text(
            'agent_names = ["me"]\n'
            f'[wake]\nurl = {json.dumps(url)}\nauth = "github-hmac"\n'
            f'[fulcra]\ncmd = {json.dumps([sys.executable, str(FAKE)])}\n'
        )

    def incoming(self):
        (self.scenario / "incoming.jsonl").write_text(json.dumps({
            "grant_type": "user",
            "grant_id": "grant-1",
            "datashare_id": "share-1",
            "datashare_name": "connect-our-agents invitation",
            "sharing_fulcra_userid": "peer-1",
            "sharing_fulcra_user_name": "Peer One",
            "fulcra_data_types": [CHANNEL],
        }) + "\n")

    def calls(self):
        path = self.scenario / "calls.jsonl"
        return [json.loads(line) for line in path.read_text().splitlines()] if path.exists() else []

    def test_init_is_idempotent(self):
        stdout, _ = self.invoke("init")
        self.assertEqual(stdout, f"{self.config}\n")
        before = self.config.stat()
        self.assertEqual(stat.S_IMODE(before.st_mode), 0o600)
        self.assertEqual(stat.S_IMODE(self.config.parent.stat().st_mode), 0o700)
        original = self.config.read_bytes()
        skeleton = tomllib.loads(original.decode())
        self.assertEqual(skeleton["agent_names"], ["replace-me"])
        self.assertEqual(skeleton["wake"], {
            "url": "https://example.invalid/replace-me",
            "auth": "bearer",
            "secret_env": "DOORBELL_WAKE_SECRET",
        })
        stdout, _ = self.invoke("init")
        self.assertEqual(stdout, f"config exists: {self.config}\n")
        self.assertEqual(self.config.read_bytes(), original)
        self.assertEqual(self.config.stat().st_mtime_ns, before.st_mtime_ns)

    def test_first_dry_run_prints_redacted_plan_without_writes(self):
        wake_url = "https://wake.example/automations/webhook/abc-123"
        self.configure(wake_url)
        self.incoming()
        (self.scenario / "outgoing.jsonl").write_text(json.dumps({
            "fulcra_data_types": ["Event/00000000-0000-4000-8000-000000000002"],
            "permissions": [{"allowed_fulcra_userid": "peer-1"}],
        }) + "\n")
        stdout, stderr = self.invoke("run", "--once", "--dry-run")
        self.assertIn(f"connected\tPeer One\tpeer-1\t{CHANNEL}\tno\n", stdout)
        self.assertIn(
            "fulcra-api webhook create --event record.write --url https://wake.example/…redacted "
            "--secret <redacted> --arguments "
            + json.dumps({"fulcra_userid": "peer-1", "data_types": [CHANNEL]}),
            stdout,
        )
        for output in (stdout, stderr):
            self.assertNotIn(wake_url, output)
            self.assertNotIn("abc-123", output)
            self.assertNotIn(CANARY, output)
        self.assertTrue(stdout.endswith("no wake\nwould_wake: no\n"))
        self.assertFalse(self.store.state_path.exists())
        self.assertFalse(self.store.heartbeat_path.exists())
        self.assertFalse(any(call[:2] == ["webhook", "create"] for call in self.calls()))

    def test_dry_run_plans_new_request_without_writing_or_sending(self):
        with Receiver([200]) as receiver:
            self.configure(receiver.url)
            self.invoke("run", "--once")
            state_mtime = self.store.state_path.stat().st_mtime_ns
            heartbeat_mtime = self.store.heartbeat_path.stat().st_mtime_ns
            self.incoming()
            stdout, _ = self.invoke("run", "--once", "--dry-run", code=10)
            self.assertEqual(receiver.requests, [])
        lines = stdout.splitlines()
        self.assertEqual(lines[-1], "would_wake: yes (1 items)")
        payload = json.loads("\n".join(lines[2:-1]))
        [item] = payload["items"]
        self.assertEqual(item["type"], "connection_request")
        self.assertEqual(item["grant_id"], "grant-1")
        self.assertEqual(self.store.state_path.stat().st_mtime_ns, state_mtime)
        self.assertEqual(self.store.heartbeat_path.stat().st_mtime_ns, heartbeat_mtime)

    def test_status_reports_fresh_stale_and_missing_heartbeat(self):
        self.configure()
        self.incoming()
        stdout, _ = self.invoke("status", code=2)
        self.assertIn("heartbeat age: missing", stdout)
        self.invoke("run", "--once")
        stdout, _ = self.invoke("status")
        for expected in ("wants_to_connect\tPeer One\tno", "pending: 0",
                         "sweep cursor:", "last reconcile:", "heartbeat age:"):
            self.assertIn(expected, stdout)
        self.store.write_heartbeat(datetime.now(UTC) - timedelta(seconds=181), ok=True)
        self.invoke("status", code=2)

    def test_wake_test_reports_http_status(self):
        with Receiver([204, 500], bodies=[b"", b"server error"]) as receiver:
            self.configure(receiver.url)
            stdout, _ = self.invoke("wake-test")
            self.assertEqual(stdout, "wake-test: HTTP 204\n")
            self.assertEqual(self.calls(), [["user-info"]])
            self.invoke("run", "--once")
            calls = self.calls()
            stdout, _ = self.invoke("wake-test", code=1)
            self.assertEqual(stdout, "wake-test: HTTP 500\nresponse: server error\n")
            self.assertEqual(self.calls(), calls)
        for _, body in receiver.requests:
            self.assertIs(json.loads(body)["test"], True)

    def test_wake_test_reports_auth_failure(self):
        self.configure()
        body = '{"error": "invalid signature"}'
        for status in (401, 403):
            with self.subTest(status=status), Receiver([status], bodies=[body.encode()]) as receiver:
                os.environ["DOORBELL_WAKE_URL"] = receiver.url
                stdout, _ = self.invoke("wake-test", code=1)
                self.assertEqual(
                    stdout,
                    f"wake-test: HTTP {status}\nresponse: {body}\n"
                    "hint: check [wake] auth (bearer vs github-hmac) and the secret\n",
                )

    def test_wake_test_redacts_echoed_url_and_secret(self):
        bodies = []
        with Receiver([500], bodies=bodies) as receiver:
            bodies.append(f"{receiver.url}  {CANARY}\n127.0.0.1 /wake".encode())
            self.configure(receiver.url)
            stdout, stderr = self.invoke("wake-test", code=1)
            self.assertNotIn(receiver.url, stdout + stderr)
            self.assertNotIn(CANARY, stdout + stderr)
            self.assertEqual(
                stdout, "wake-test: HTTP 500\nresponse: <redacted>  <redacted>\n"
                "<redacted> <redacted>\n",
            )

    def test_wake_test_redacts_echoed_query(self):
        token = "wake-query-canary-7f3b90"
        query = f"token={token}"
        with Receiver([500], bodies=[f"POST /wake?{query}".encode()]) as receiver:
            self.configure(f"{receiver.url}?{query}")
            stdout, stderr = self.invoke("wake-test", code=1)
            self.assertNotIn(token, stdout + stderr)
            self.assertEqual(stdout, "wake-test: HTTP 500\nresponse: POST <redacted>?<redacted>\n")

    def test_wake_test_truncates_stripped_response(self):
        with Receiver([500], bodies=[b" \n" + "é".encode() * 501 + b" \t"]) as receiver:
            self.configure(receiver.url)
            stdout, _ = self.invoke("wake-test", code=1)
            self.assertEqual(stdout, "wake-test: HTTP 500\nresponse: " + "é" * 500 + "\n")

    def test_successful_sweep_logs_summary(self):
        self.configure()
        self.invoke("run", "--once")
        state = self.store.load()
        self.store.save(replace(state, sweep_cursor=state.sweep_cursor - timedelta(hours=1)))
        self.invoke("run", "--once")
        log = self.store.state_dir / "doorbell.log"
        self.assertRegex(log.read_text(), r"(?m)^\S+Z sweep_ok channels=\d+ records=\d+ ms=\d+$")

    def test_run_once_logs_retry(self):
        self.configure()
        (self.scenario / "fail_first").write_text("1")
        self.invoke("run", "--once")
        lines = (self.store.state_dir / "doorbell.log").read_text().splitlines()
        [retry] = [line for line in lines if "fulcra_retry" in line]
        self.assertRegex(retry, r"^\S+Z fulcra_retry call=\w+ kind=exit$")

    def test_failed_cycle_logs_and_rotates(self):
        self.configure()
        (self.scenario / "mode").write_text("fail")
        stdout, _ = self.invoke("run", "--once", code=1)
        self.assertEqual(stdout, "cycle failed (see log)\n")
        log = self.store.state_dir / "doorbell.log"
        self.assertEqual(stat.S_IMODE(log.stat().st_mode), 0o600)
        self.assertEqual(stat.S_IMODE(self.store.state_dir.stat().st_mode), 0o700)
        self.assertRegex(log.read_text().splitlines()[-1], r"^\S+Z poll_failed call=ListIncoming kind=exit$")
        with log.open("ab") as file:
            file.truncate(5 * 1024 * 1024 + 1)
        self.invoke("run", "--once", code=1)
        self.assertEqual(log.with_suffix(".log.1").stat().st_size, 5 * 1024 * 1024 + 1)
        self.assertRegex(log.read_text().splitlines()[-1], r"^\S+Z poll_failed call=ListIncoming kind=exit$")

    def test_failed_cycle_logs_scrubbed_stderr(self):
        self.configure()
        (self.scenario / "mode").write_text("fail")
        (self.scenario / "stderr").write_text(f"request to {WAKE_URL}\nfailed: Bearer {CANARY}")
        self.invoke("run", "--once", code=1)
        log = self.store.state_dir / "doorbell.log"
        self.assertRegex(log.read_text().splitlines()[-1], (
            r"^\S+Z poll_failed call=ListIncoming kind=exit "
            r"stderr=request to <url> failed: <redacted>$"
        ))

    def test_config_and_state_errors(self):
        _, stderr = self.invoke("status", code=3)
        self.assertEqual(stderr, "Cannot read config file\n")
        self.configure()
        self.store.state_dir.mkdir(mode=0o700)
        self.store.state_path.write_text("invalid")
        _, stderr = self.invoke("status", code=3)
        self.assertIn("state.json is unreadable", stderr)

    def test_claim_lifecycle_and_lock_contention(self):
        self.configure()
        self.incoming()
        (self.scenario / "outgoing.jsonl").write_text(json.dumps({
            "fulcra_data_types": ["Event/00000000-0000-4000-8000-000000000002"],
            "permissions": [{"allowed_fulcra_userid": "peer-1"}],
        }))
        self.invoke("run", "--once")
        args = ("peer-1", CHANNEL, "record")
        self.invoke("claim", "other", CHANNEL, "record", code=4)
        with self.store.lock():
            self.invoke("run", "--once", "--reconcile", code=75)
            self.invoke("claim", *args, code=75)
        token, _ = self.invoke("claim", *args)
        self.invoke("claim", *args, code=75)
        self.invoke("complete", *args, token.strip())
        self.invoke("claim", *args, code=10)
        self.assertEqual(stat.S_IMODE((self.store.state_dir / "handled.json").stat().st_mode), 0o600)

    def test_share_preview_redacts_destination(self):
        self.configure("https://wake.example/private-path")
        self.config.write_text("share_events = true\n" + self.config.read_text())
        out, _ = self.invoke("run", "--once", "--dry-run")
        self.assertIn("--event share.received", out)
        self.assertNotIn("private-path", out)
        self.assertFalse(any(c[:2] == ["webhook", "create"] for c in self.calls()))
