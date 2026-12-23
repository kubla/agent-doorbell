import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from agent_doorbell.config import ConfigError, load_config
from agent_doorbell.model import ChannelRef


class ConfigTest(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory(dir=Path(__file__).resolve().parents[1])
        self.addCleanup(directory.cleanup)
        self.path = Path(directory.name) / "config.toml"
        self.enterContext(patch.dict(os.environ, {"HOME": directory.name}))
        self.contents = 'agent_names = ["agent"]\n[wake]\nurl = "https://wake.example"\n'
        self.secret = "x" * 24
        self.env = {"DOORBELL_WAKE_SECRET": self.secret}
        self.write_config()

    def write_config(self):
        self.path.write_text(self.contents, encoding="utf-8")
        self.path.chmod(0o600)

    def assert_config_error(self):
        with self.assertRaises(ConfigError) as error:
            load_config(self.path, self.env)
        self.assertNotIn(self.secret, str(error.exception))

    def test_defaults(self):
        config = load_config(self.path, self.env)
        self.assertEqual(config.wake_url, "https://wake.example")
        self.assertEqual(config.auth, "bearer")
        self.assertEqual(config.sweep_interval_s, 60)
        self.assertEqual(config.agent_names, ("agent",))
        self.assertEqual(config.pins, frozenset())
        self.assertEqual(config.fulcra_cmd, ("uvx", "fulcra-api@0.1.62"))
        self.assertEqual(config.state_dir, Path("~/.local/state/doorbell").expanduser())
        self.assertTrue(config.secret.reveal() == self.secret)
        self.assertNotIn(self.secret, repr(config))
        self.assertNotIn(self.secret, str(config.secret))

    def test_config_values_and_overrides(self):
        peer = "00000000-0000-4000-8000-000000000101"
        data_type = "Event/00000000-0000-4000-8000-000000000001"
        self.contents = f'''
agent_names = ["agent", "second"]
state_dir = "configured-state"
sweep_interval_s = 900
peers = [{{fulcra_userid = "{peer}", data_type = "{data_type}"}}]
[wake]
url = "https://wake.example"
auth = "github-hmac"
secret_env = "CUSTOM_SECRET"
[fulcra]
cmd = ["fake-fulcra", "--fixture"]
'''
        self.write_config()
        config = load_config(None, {
            "DOORBELL_CONFIG": str(self.path),
            "DOORBELL_WAKE_URL": "https://override.example",
            "DOORBELL_STATE_DIR": "override-state",
            "CUSTOM_SECRET": self.secret,
        })
        self.assertEqual(config.wake_url, "https://override.example")
        self.assertEqual(config.state_dir, Path("override-state"))
        self.assertEqual(config.sweep_interval_s, 900)
        self.assertEqual(config.auth, "github-hmac")
        self.assertEqual(config.agent_names, ("agent", "second"))
        self.assertEqual(config.pins, frozenset({ChannelRef(peer, data_type)}))
        self.assertEqual(config.fulcra_cmd, ("fake-fulcra", "--fixture"))
        self.assertTrue(config.secret.reveal() == self.secret)

    def test_invalid_sweep_intervals(self):
        contents = self.contents
        for value in ("0", "-1", '"x"', "true"):
            with self.subTest(value=value):
                self.contents = f"sweep_interval_s = {value}\n{contents}"
                self.write_config()
                self.assert_config_error()

    def test_loose_file_permissions(self):
        for mode in (0o640, 0o604):
            with self.subTest(mode=mode):
                self.path.chmod(mode)
                self.assert_config_error()

    def test_http_url_requires_testing(self):
        self.env["DOORBELL_WAKE_URL"] = "http://wake.example"
        self.assert_config_error()
        self.env["DOORBELL_TESTING"] = "1"
        self.assertEqual(load_config(self.path, self.env).wake_url, "http://wake.example")

    def test_invalid_secret_length(self):
        for length in (0, 23, 257):
            with self.subTest(length=length):
                self.env["DOORBELL_WAKE_SECRET"] = "x" * length
                self.assert_config_error()

    def test_missing_secret(self):
        self.env.clear()
        self.assert_config_error()

    def test_default_secret_file(self):
        path = Path.home() / ".config" / "doorbell" / "secret"
        path.parent.mkdir(parents=True)
        path.write_text(f"  {self.secret}\n", encoding="utf-8")
        path.chmod(0o400)
        config = load_config(self.path, {})
        self.assertTrue(config.secret.reveal() == self.secret)

    def test_multiline_secret_file_rejected(self):
        path = Path.home() / ".config" / "doorbell" / "secret"
        path.parent.mkdir(parents=True)
        second_line = "y" * 24
        path.write_text(f"{self.secret}\n{second_line}\n", encoding="utf-8")
        path.chmod(0o400)
        with self.assertRaises(ConfigError) as error:
            load_config(self.path, {})
        self.assertNotIn(self.secret, str(error.exception))
        self.assertNotIn(second_line, str(error.exception))

    def test_custom_secret_file_and_env_precedence(self):
        self.contents += 'secret_file = "~/custom-secret"\nsecret_env = "CUSTOM_SECRET"\n'
        self.write_config()
        path = Path.home() / "custom-secret"
        path.write_text(self.secret, encoding="utf-8")
        path.chmod(0o600)
        config = load_config(self.path, {})
        self.assertTrue(config.secret.reveal() == self.secret)
        path.chmod(0o640)
        override = "y" * 24
        config = load_config(self.path, {"CUSTOM_SECRET": override})
        self.assertTrue(config.secret.reveal() == override)
        self.env.clear()
        self.assert_config_error()

    def test_unknown_auth(self):
        self.contents += 'auth = "unknown"\n'
        self.write_config()
        self.assert_config_error()

    def test_empty_agent_names(self):
        self.contents = self.contents.replace('["agent"]', '[]')
        self.write_config()
        self.assert_config_error()

    def test_scope_requires_pins_and_flags_require_booleans(self):
        original = self.contents
        for line in ('peers_only = true', 'share_events = "false"', 'include_unaddressed = 1'):
            self.contents = line + "\n" + original
            self.write_config()
            self.assert_config_error()

    def test_scope_in_wrong_table_fails_closed(self):
        self.contents += 'peers_only = true\n'
        self.write_config()
        self.assert_config_error()
