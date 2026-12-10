import hmac
import json
import os
import socket
import unittest
from datetime import datetime
from unittest.mock import patch

from agent_doorbell.model import (
    ChannelRef, ConnectionEnded, ConnectionRequest, DataType, Failed, GrantId,
    Kind, NewMessage, Ok, Record, RecordId, Secret, UserId,
)
from agent_doorbell.wake import WakeResponse, build_body, build_test_body, headers, mask_url, scrub_response, send

from .fakes.receiver import Receiver


NOW = datetime.fromisoformat("2026-12-08T15:30:00.123-05:00")
OUR_USERID = UserId("ours")
VERSION = "0.1.0"
ENVELOPE = {
    "schema": "doorbell.wake/1",
    "sent_at": "2026-12-08T20:30:00Z",
    "source": {"tool": "agent-doorbell", "version": "0.1.0", "fulcra_userid": "ours"},
    "next": (
        "use the connect-our-agents skill: report requests to the user, never accept; "
        "handle new messages per the skill"
    ),
}
BASE_HEADERS = {"Content-Type": "application/json", "User-Agent": "agent-doorbell/0.1.0"}


class MaskUrlTests(unittest.TestCase):
    def test_mask_url(self):
        for url, expected in (
            ("https://wake.example/automations/webhook/abc-123", "https://wake.example/…redacted"),
            ("https://wake.example", "https://wake.example"),
            ("https://wake.example:8443/wake", "https://wake.example:8443/…redacted"),
            ("https://wake.example?id=abc-123", "https://wake.example/…redacted"),
            ("https://user:token@[::1]:8443/wake", "https://[::1]:8443/…redacted"),
        ):
            with self.subTest(url=url):
                self.assertEqual(mask_url(url), expected)


class BodyTests(unittest.TestCase):
    def test_body(self):
        channel = "Event/00000000-0000-0000-0000-000000000001"
        ref = ChannelRef(UserId("peer"), DataType(channel))
        items = (
            ConnectionRequest(GrantId("pending"), "share", ref, "Peer"),
            ConnectionEnded(GrantId("ended"), ref),
            NewMessage(ref, Record(RecordId("record"), NOW, Kind.REPLY, ("ours",))),
        )
        raw = build_body(items, OUR_USERID, VERSION, NOW)
        payload = json.loads(raw)
        self.assertEqual(payload, {
            **ENVELOPE,
            "items": [
                {"type": "connection_request", "grant_id": "pending", "datashare_id": "share",
                 "peer_userid": "peer", "peer_name": "Peer", "channel": channel},
                {"type": "connection_ended", "grant_id": "ended", "peer_userid": "peer",
                 "channel": channel},
                {"type": "message", "peer_userid": "peer", "channel": channel,
                 "record_id": "record", "kind": "reply", "start_time": "2026-12-08T20:30:00Z"},
            ],
        })
        self.assertTrue({"body", "topic"}.isdisjoint(payload["items"][2]))
        self.assertEqual(raw, json.dumps(payload, separators=(",", ":")).encode("utf-8"))

    def test_test_body(self):
        raw = build_test_body(OUR_USERID, VERSION, NOW)
        self.assertEqual(json.loads(raw), {**ENVELOPE, "items": [], "test": True})


class HeaderTests(unittest.TestCase):
    def test_github_vector(self):
        actual = headers("github-hmac", Secret("It's a Secret to Everybody"), b"Hello, World!", VERSION)
        self.assertEqual(actual, {
            **BASE_HEADERS,
            "X-Hub-Signature-256": "sha256=757107ea0eb2509fc211221cce984b8a37570b6d7586c22c46f4379c8b043e17",
        })

    def test_github_hmac_random_body(self):
        body = os.urandom(64)
        key = "fixture signing key"
        expected = hmac.new(key.encode("utf-8"), body, "sha256").hexdigest()
        self.assertEqual(
            headers("github-hmac", Secret(key), body, VERSION)["X-Hub-Signature-256"],
            f"sha256={expected}",
        )

    def test_bearer(self):
        self.assertEqual(headers("bearer", Secret("fixture-token"), b"", VERSION), {
            **BASE_HEADERS, "Authorization": "Bearer fixture-token",
        })


class ScrubResponseTests(unittest.TestCase):
    def test_redacts_query_values_and_fragment(self):
        token = "QzT9kVw2LmN4pR7s"
        url = f"https://hooks.example.invalid/r/abc?token={token}&x=1#frag9"
        for body, expected in (
            (f"Not Found: POST /r/abc?token={token}&x=1", "Not Found: POST <redacted>?<redacted>"),
            (f"bad token={token}", "bad token=<redacted>"),
            ("x=1", "x=<redacted>"),
            ("frag9", "<redacted>"),
            ("unknown route", "unknown route"),
        ):
            with self.subTest(body=body):
                self.assertEqual(scrub_response(body, url, Secret("secret")), expected)

    def test_replaces_all_literal_values(self):
        url = "https://example.invalid/hook?key=value"
        secret = Secret("secret.*")
        self.assertEqual(
            scrub_response(
                f"{url} example.invalid /hook secret.* secret.* exampleXinvalid secretA", url, secret,
            ),
            "<redacted> <redacted> <redacted> <redacted> <redacted> exampleXinvalid secretA",
        )

    def test_ignores_empty_path(self):
        self.assertEqual(
            scrub_response(" bad  request\n", "https://example.invalid", Secret("secret")),
            " bad  request\n",
        )


class SendTests(unittest.TestCase):
    def setUp(self):
        env = patch.dict(os.environ, {"DOORBELL_TESTING": "1", "no_proxy": "127.0.0.1"})
        env.start()
        self.addCleanup(env.stop)

    def test_post(self):
        body = build_test_body(OUR_USERID, VERSION, NOW)
        with Receiver([200], bodies=[b"accepted"]) as receiver:
            self.assertEqual(send(receiver.url, body, BASE_HEADERS), Ok(WakeResponse(200, "accepted")))
            self.assertEqual(len(receiver.requests), 1)
            received_headers, received_body = receiver.requests[0]
            self.assertEqual(received_body, body)
            for name, value in BASE_HEADERS.items():
                self.assertEqual(received_headers[name], value)

    def test_server_error(self):
        with Receiver([500], bodies=[b"x" * 1999 + "é".encode()]) as receiver:
            self.assertEqual(
                send(receiver.url, b"{}", BASE_HEADERS), Ok(WakeResponse(500, "x" * 1999 + "�")),
            )

    def test_redirect(self):
        with Receiver([302, 200], location="/redirected") as receiver:
            self.assertEqual(send(receiver.url, b"{}", BASE_HEADERS), Ok(WakeResponse(302, "")))
            self.assertEqual(len(receiver.requests), 1)

    def test_http_requires_testing(self):
        with patch.dict(os.environ), Receiver([200]) as receiver:
            os.environ.pop("DOORBELL_TESTING", None)
            self.assertIsInstance(send(receiver.url, b"{}", BASE_HEADERS), Failed)
            self.assertEqual(receiver.requests, [])

    def test_connection_refused(self):
        try:
            sock = socket.socket()
        except PermissionError:
            with patch("socket.create_connection", side_effect=ConnectionRefusedError):
                result = send("http://127.0.0.1/wake", b"{}", BASE_HEADERS)
        else:
            with sock:
                sock.bind(("127.0.0.1", 0))
                port = sock.getsockname()[1]
                result = send(f"http://127.0.0.1:{port}/wake", b"{}", BASE_HEADERS)
        self.assertEqual(result, Failed("exit", "URLError"))
