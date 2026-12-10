import io
import json
import os
import shlex
import stat
import subprocess
import sys
import time
import unittest
from contextlib import chdir, redirect_stdout
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from agent_doorbell.cli import main
from agent_doorbell.install import install_systemd, unit_text
from tests.fakes.receiver import Receiver

ROOT = Path(__file__).resolve().parents[1]
FAKE = Path(__file__).with_name("fakes") / "fake_fulcra.py"


class InstallTest(unittest.TestCase):
    def setUp(self):
        self.home = Path(self.enterContext(TemporaryDirectory(dir=ROOT)))
        self.config = self.home / ".config" / "doorbell" / "config.toml"
        self.state_dir = self.home / "state"
        self.pidfile = self.state_dir / "daemon.pid"
        self.env = {
            "HOME": str(self.home),
            "PATH": str(self.home),
            "PYTHONPATH": str(ROOT / "src"),
            "DOORBELL_CONFIG": str(self.config),
            "DOORBELL_STATE_DIR": str(self.state_dir),
            "DOORBELL_TESTING": "1",
            "FAKE_FULCRA_DIR": str(self.home),
        }
        uvx = self.home / "uvx"
        uvx.write_text(
            f'#!/bin/sh\nshift\nexec {shlex.join([sys.executable, str(FAKE)])} "$@"\n',
            encoding="utf-8",
        )
        uvx.chmod(0o700)

    def configure(self, url="https://example.invalid/wake"):
        self.config.parent.mkdir(parents=True, exist_ok=True)
        self.config.touch(mode=0o600)
        self.config.write_text(
            'agent_names = ["me"]\n'
            f'[wake]\nurl = {json.dumps(url)}\n'
            f'[fulcra]\ncmd = {json.dumps([sys.executable, str(FAKE)])}\n',
            encoding="utf-8",
        )
        secret = self.config.with_name("secret")
        secret.touch(mode=0o600)
        secret.write_text("x" * 24 + "\n", encoding="utf-8")

    def invoke(self, *args, code=0):
        result = subprocess.run(
            [sys.executable, "-m", "agent_doorbell", *args],
            cwd=ROOT, env=self.env, capture_output=True, text=True, timeout=20,
        )
        self.assertEqual(result.returncode, code, result.stderr)
        return result

    def test_login_failure(self):
        self.configure()
        (self.home / "fail_on").write_text("user-info\n", encoding="utf-8")
        result = self.invoke("install", code=1)
        self.assertEqual(result.stdout, (
            "Fulcra CLI is not logged in. Run: uvx fulcra-api auth login --get-auth-url, "
            "open the URL, then uvx fulcra-api auth login --device-code <code>\n"
        ))
        self.assertFalse(self.pidfile.exists())

    def test_missing_config_writes_skeleton(self):
        result = self.invoke("install", code=1)
        self.assertIn(f"edit {self.config}", result.stdout)
        self.assertIn("~/.config/doorbell/secret (chmod 600)", result.stdout)
        self.assertIn("rerun doorbell install", result.stdout)
        self.assertEqual(stat.S_IMODE(self.config.stat().st_mode), 0o600)
        self.assertFalse(self.pidfile.exists())

    def test_invalid_config_reports_error(self):
        self.configure()
        self.config.chmod(0o644)
        result = self.invoke("install", code=1)
        self.assertIn("Config file permissions", result.stderr)
        self.assertFalse(self.pidfile.exists())

    def test_install_ensure_and_uninstall(self):
        with Receiver([200]) as receiver:
            self.configure(receiver.url)
            self.addCleanup(self.invoke, "uninstall")
            first = self.invoke("install")
            pid = int(self.pidfile.read_text())
            self.assertEqual(first.stdout, f"started (pid {pid})\n")
            self.assertEqual(stat.S_IMODE(self.pidfile.stat().st_mode), 0o600)
            heartbeat = self.state_dir / "heartbeat"
            deadline = time.monotonic() + 15
            while not heartbeat.exists() and time.monotonic() < deadline:
                time.sleep(0.05)
            self.assertTrue(heartbeat.is_file())
            self.assertEqual(self.invoke("install").stdout, f"already running (pid {pid})\n")
            self.assertEqual(int(self.pidfile.read_text()), pid)
            (self.home / "fail_on").write_text("user-info\n", encoding="utf-8")
            self.assertEqual(self.invoke("install", "--ensure").stdout, "")
            self.invoke("uninstall")
            cmdline = Path(f"/proc/{pid}/cmdline")
            try:
                self.assertEqual(cmdline.read_bytes(), b"")
            except FileNotFoundError:
                pass
            self.assertFalse(self.pidfile.exists())
            self.assertTrue((self.state_dir / "state.json").is_file())
            self.assertTrue(self.config.is_file())
            self.assertTrue(self.config.with_name("secret").is_file())
            self.invoke("uninstall")
            self.assertRegex(self.invoke("install", "--ensure").stdout, r"^started \(pid \d+\)\n$")

    def test_unit_text(self):
        config = Path("/home/me/.config/doorbell/config.toml")
        self.assertEqual(unit_text("/opt/doorbell/bin/python", config), """[Unit]
Description=agent-doorbell

[Service]
Environment="DOORBELL_CONFIG=/home/me/.config/doorbell/config.toml"
ExecStart=/opt/doorbell/bin/python -m agent_doorbell run --daemon
Restart=always
RestartSec=30

[Install]
WantedBy=default.target
""")

    def test_unit_text_escapes_config_path(self):
        config = Path('/tmp/quote"back\\percent%line\nbreak.toml')
        self.assertIn(
            r'Environment="DOORBELL_CONFIG=/tmp/quote\"back\\percent%%line\nbreak.toml"',
            unit_text("/opt/doorbell/bin/python", config).splitlines(),
        )

    def test_install_systemd_custom_config(self):
        self.config = self.config.with_name("custom config.toml")
        self.configure()
        self.env["DOORBELL_CONFIG"] = self.config.name
        with (
            chdir(self.config.parent),
            patch.dict(os.environ, self.env, clear=True),
            patch("agent_doorbell.install.logged_in", return_value=True),
            patch("agent_doorbell.install.subprocess.run") as run,
        ):
            run.return_value.stdout = "running\n"
            self.assertEqual(main(["install", "--systemd"]), 0)
        unit = self.home / ".config/systemd/user/agent-doorbell.service"
        self.assertIn(
            f'Environment="DOORBELL_CONFIG={self.config}"',
            unit.read_text(encoding="utf-8").splitlines(),
        )

    def test_systemd_offline(self):
        output = io.StringIO()
        with patch("agent_doorbell.install.subprocess.run") as run, redirect_stdout(output):
            run.return_value.stdout = "offline\n"
            self.assertEqual(install_systemd(self.config), 1)
        run.assert_called_once_with(
            ("systemctl", "--user", "is-system-running"), capture_output=True, text=True,
        )
        self.assertEqual(output.getvalue(), "systemd user runner unavailable\n")
