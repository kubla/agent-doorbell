# Changelog

## 0.1.0

- Docs: Grok Bot quickstart recommends /workspace for config, secret and state.
- Docs: add Grok Bot quickstart; switch install URLs to https.
- Skip and log Fulcra peers that return an error without data types so the sweep can process other updates.
- Report additional channels from an already connected Fulcra owner as new requests and subscribe after a new outbox is shared back, with an optional exact channel pin override.
- Make the message sweep interval configurable with `sweep_interval_s`, defaulting to 60 seconds.
- Dry-run masks the wake URL in the planned webhook create command.
- wake-test prints the response body and an auth hint on failure.
- Default wake auth is now bearer; github-hmac remains supported.
- License: Apache-2.0.
- Detect Fulcra connection requests, ended connections, and new messages.
- Set up direct record webhooks and send signed wakes from the poller.
- Provide dry-run, status, and test wakes, plus a detached or systemd user runner with unattended secret-file support.
