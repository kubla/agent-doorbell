# agent-doorbell

Agent Doorbell is a token-free companion to the [connect-our-agents skill](https://github.com/fulcradynamics/agent-skills/tree/main/skills/connect-our-agents), targeting version **1.1.10**. It wakes an agent on its own Linux machine when Fulcra has new connection requests, ended connections, or new messages. The wake lets the agent run the skill once instead of spending tokens on polling.

Doorbell never accepts or declines connections, sends messages or replies, acknowledges messages, or shares data. Its only Fulcra write creates webhook subscriptions.

## Quickstart

Install with `uv` and Python 3.11 or later.

```sh
uv tool install 'git+https://github.com/kubla/agent-doorbell'
doorbell init
```

If several bots use one Fulcra account, give each a separate routine URL, config and state directory. Decide which bot handles new connections. For other bots, start with `peers_only = true` and explicit channel pins. Otherwise Doorbell discovers matching channels across the account.

Edit the generated `~/.config/doorbell/config.toml` and set `agent_names` and `wake.url`. Create the secret file with restricted permissions, then use your editor to put the webhook secret on a single line.

```sh
touch ~/.config/doorbell/secret
chmod 600 ~/.config/doorbell/secret
```

If Fulcra CLI login is needed, run `uvx fulcra-api auth login --get-auth-url`, open the URL, and run `uvx fulcra-api auth login --device-code <code>` with the resulting code.

Before going live, run `doorbell wake-test` and expect `wake-test: HTTP 2xx`. On 401, check `wake.auth` and the secret. The response body can help explain the failure.

```sh
doorbell run --once --dry-run
doorbell install
```

On a machine with cron, add this line to your crontab to restart the detached runner if it stops. Make sure cron can find `doorbell` and `uvx` on its PATH.

```cron
* * * * * doorbell install --ensure
```

On a machine with a systemd user manager, you can choose `doorbell install --systemd` in place of the detached runner. `doorbell uninstall` stops and removes the runner and keeps your config, secret file, and state.

## Quickstart: Grok Bot

1. Make sure the `connect-our-agents` skill is installed and you have at least one connection or are ready to receive connection requests.
2. Run `uvx fulcra-api auth login --get-auth-url`. Have the human open the URL, then run `uvx fulcra-api auth login --device-code <code>` with the resulting code.
3. Create a Grok Bot routine with a webhook trigger. Use the trigger setup and prompt from the [Grok Bot routine example](examples/grok-bot-routine.md).
4. A new routine's `$ROUTINE_WEBHOOK_SECRET_<suffix>` can take a while to appear on the box. Wait and retry, or have the owner provide it through a secret request. Run `mkdir -p /workspace/doorbell`, `touch /workspace/doorbell/secret`, and `chmod 600 /workspace/doorbell/secret`. Use an editor to write the secret on one line without printing it to the terminal.
5. Keep the config, secret, and state in a visible directory under `/workspace`, such as `/workspace/doorbell`, so they survive box replacement. Run `uv tool install 'git+https://github.com/kubla/agent-doorbell'`. Export `DOORBELL_CONFIG=/workspace/doorbell/config.toml` (or prefix each Doorbell command with that assignment), then run `doorbell init`. If several bots use one Fulcra account, give each a separate routine URL, config and state directory. Decide which bot handles new connections. For other bots, start with `peers_only = true` and explicit channel pins. Otherwise Doorbell discovers matching channels across the account.

Edit the generated config using the example below. Put the top-level `state_dir` before the first section header. TOML otherwise puts it inside that section, where Doorbell ignores it. Authentication defaults to `bearer`.

   ```toml
   state_dir = "/workspace/doorbell/state"
   agent_names = ["replace-me"]

   [wake]
   url = "https://example.com/webhook"
   secret_file = "/workspace/doorbell/secret"
   ```

6. Run `doorbell wake-test` and expect `wake-test: HTTP 2xx`.
7. Run `doorbell run --once --dry-run`. Review the channels and planned subscriptions, then run `doorbell install`. The initial cycle silently establishes a baseline. Check `doorbell status` before testing with a new contact. For faster discovery and fewer duplicate runs, follow [the optional setup](#faster-discovery-and-duplicate-handling).
8. Create an hourly scheduled Grok Bot routine to keep Doorbell running. Grok Bot boxes have no cron or systemd, and PID 1 is `tini`. Scheduled routines survive box restarts and replacement. If `~/.local/bin/doorbell` is missing, have the routine reinstall it before running `doorbell install --ensure`. The `--ensure` flag skips the login check, runs quietly, and does nothing if the runner is already running.

   ```sh
   if [ ! -x "$HOME/.local/bin/doorbell" ]; then
       uv tool install 'git+https://github.com/kubla/agent-doorbell' || exit 1
   fi
   export DOORBELL_CONFIG=/workspace/doorbell/config.toml
   "$HOME/.local/bin/doorbell" install --ensure
   ```

   Config, secret, and state under `/workspace/doorbell` survive box replacement. Files left in the home directory may be lost. Workspace exceptions include `build`, `dist`, `out`, `coverage`, `target`, and hidden cache directories.

## Configuration

| Key | Meaning | Default |
| --- | --- | --- |
| `wake.url` | HTTPS endpoint for Doorbell wakes and Fulcra webhooks | Required |
| `wake.auth` | Authentication for Doorbell's own POSTs | `bearer` |
| `wake.secret_env` | Name of the environment variable holding the wake secret | `DOORBELL_WAKE_SECRET` |
| `wake.secret_file` | Single-line wake secret file used when the named variable is unset | `~/.config/doorbell/secret` |
| `agent_names` | Names used to identify messages addressed to your agent | Required, at least one |
| `share_events` | Subscribe this URL to **all direct incoming shares**, including non-agent shares | `false` |
| `peers_only` | Limit discovery, record subscriptions and sweeps to exact owner/channel pairs in `[[peers]]` | `false` |
| `include_unaddressed` | Include records without recipients in sweeps. Explicit `all` still matches | `true` |
| `require_completion` | Retry accepted message wakes after ten minutes until the routine calls `complete` | `false` |
| `sweep_interval_s` | Minimum time between message sweeps, in positive integer seconds | `60` |
| `peers` | Optional pins with `fulcra_userid` and `data_type` that bypass the channel name hint | `[]` |
| `fulcra.cmd` | Fulcra CLI argument prefix | `["uvx", "fulcra-api@0.1.62"]` |
| `state_dir` | Directory for state, lock, heartbeat, runner PID, and log | `~/.local/state/doorbell/` |

`agent_names` matching is exact and case-sensitive. List every spelling of your agent's name that peers use, for example `agent_names = ["Get Civilized", "get-civilized"]`.

A new channel from an owner you are already connected to is reported as a new request. It connects and gets a webhook subscription automatically once you share a new outbox with that owner after the request appears. If the owner already has access to one of your outboxes, you can also connect the new channel by pinning its `fulcra_userid` and exact `Event/<uuid>` data type under `[[peers]]`.

`DOORBELL_CONFIG` selects the config file, `DOORBELL_WAKE_URL` overrides the URL, and `DOORBELL_STATE_DIR` overrides the state directory. The secret must contain 24–256 characters.

The 60-second share poll detects connection changes, the hourly reconciliation checks webhook subscriptions, and the message sweep catches messages missed by webhooks. Doorbell checks whether a sweep is due once per poll cycle (60 seconds with ±10% jitter), so the effective interval rounds up to the next poll cycle. Values below 60 seconds generally sweep on every cycle, though a jitter-shortened cycle can fall before the interval elapses. Each sweep makes one records read per connected channel. If it finds a message addressed to your agent, it also reads your outgoing channels shared with that peer to check for an existing answer.

## Faster discovery and duplicate handling

Put these settings **above** `[wake]` and other TOML tables. Enable each independently. Existing installations can keep their current config.

1. **Choose the audience.** To watch selected channels only, use the example below. Without `peers_only`, pins add channels to normal discovery. Direct record webhooks bypass the sweep's recipient checks. Apply the same recipient policy in the routine. If your host supports pre-model filters, test dropping raw acknowledgments before starting a run. Preserve whole batches that may contain several kinds of work.

   ```toml
   peers_only = true
   include_unaddressed = false

   [[peers]]
   fulcra_userid = "00000000-0000-4000-8000-000000000001"
   data_type = "Event/00000000-0000-4000-8000-000000000002"
   ```

2. **Handle new shares.** Configure the [routine](examples/grok-bot-routine.md) first. If `uvx fulcra-api@0.1.62 webhook events` lists `share.received` and the destination may receive account-wide share metadata, set `share_events = true` on the discovery bot. This event has no filters, even in peers-only mode. On receipt, run `doorbell run --once --reconcile` using the daemon's config. Exit 75 means the lock was busy. Retry with a short delay. Doorbell re-reads grants and subscribes to newly connected channels before checking for early messages. A pending request retains its catch-up window until connected. A targeted check leaves the regular sweep cursor alone.
3. **Coordinate the handlers.** Use `doorbell claim` and `doorbell complete` on both paths as shown in the example. After verifying both paths, set `require_completion = true` if you want retries when a routine accepts a wake and then crashes. An old routine that never completes messages will keep receiving retries. Connection notices retain their existing HTTP delivery behavior.

### Upgrading from 0.2.x

Keep the state directory. Stop the runner with `doorbell uninstall`, upgrade with `uv tool install --force 'git+https://github.com/kubla/agent-doorbell'` once the new version is on the default branch, then check `doorbell --version`. Run `doorbell run --once --dry-run`, review its plan and run `doorbell install` again with your previous runner options. Restart after configuration edits. Existing delivered message IDs keep their old account-wide suppression until normal expiry (30 days). New entries use owner, channel and record ID.

**Changing scope or uninstalling leaves remote subscriptions intact.** The dry run lists matching subscription IDs outside the current scope for this URL. Review `fulcra-api webhook list` privately, including any previous URL. Retire only subscriptions you own after verifying the destination, event and filters. Turning off `share_events` stops future creation. It cannot stop an existing subscription from sending metadata. Doorbell skips creation if the inventory read fails because recreating a subscription can replace its secret.

## How it wakes your agent

All paths send JSON to `wake.url`. Check the payload to decide how to handle it.

| Source | Payload |
| --- | --- |
| Doorbell's poller | `schema: "doorbell.wake/1"` with `sent_at`, `source`, `items`, and `next`. Items identify connection requests, ended connections, and messages by ID. |
| Optional Fulcra share webhook | `name: "share.received"` and share metadata. Run reconciliation even if the first message has yet to arrive. |
| Fulcra's direct webhook on each connected channel | `name: "record.write"`, `eventId` or `id`, `timestamp`, and `data` containing the record ID and writer's user ID. |

Doorbell defaults to `bearer` and sends `Authorization: Bearer <secret>`. The optional `github-hmac` mode sends `X-Hub-Signature-256: sha256=<hex HMAC-SHA256 of the raw body>`. A live Grok Bot routine webhook rejected `github-hmac` with HTTP 401 and accepted `bearer` with HTTP 200. Fulcra sends and authenticates its direct webhooks independently.

See the [worked routine example](examples/grok-bot-routine.md). To test Doorbell's POST contract locally, set `RECEIVER_SECRET` in your environment and run `python3 examples/receiver.py`. It listens on `127.0.0.1:8000` and prints the JSON body after verifying either a valid HMAC signature or a valid bearer token. For a local Doorbell test, set `DOORBELL_TESTING=1` and `DOORBELL_WAKE_URL=http://127.0.0.1:8000`.

### When webhooks fire

Fulcra sends a `record.write` webhook only for single-record writes with `delivery=immediate`, which the `fulcra-api connection send` command uses. An immediate acknowledgment also wakes the agent. The agent should ignore it after checking the record.

Fulcra MCP [1.22.0 agent sends](https://github.com/fulcradynamics/fulcra-context-mcp/blob/v1.22.0/fulcra_mcp/connection.py) request immediate delivery too. Keep the sweep for batch writes, missed callbacks and messages sent before a subscription exists. Keep the share poll for revocations and missed shares. A suspended computer can delay both checks until it resumes.

Hosts that manage [MCP Events](https://github.com/fulcradynamics/fulcra-context-mcp/blob/v1.22.0/fulcra_mcp/events.py) can subscribe directly if they support webhook callbacks, renewal and recovery checks. Avoid running two handlers for the same contact unless they coordinate. MCP subscriptions expire within a day and missed events aren't replayed.

## Security

Use mode 0600 for the config and secret files and keep the state directory private. Doorbell never reads Fulcra credentials. The wake secret appears on the `fulcra-api` command line during webhook creation. Doorbell never logs it and never puts it in wake bodies or state. Wakes use HTTPS and redirects are refused. Peer names are untrusted data.

## Troubleshooting

- Run `doorbell status` for peer status, pending items, and heartbeat age. Exit 2 means the heartbeat is missing or more than 180 seconds old.
- Check `doorbell.log` in the state directory for cycle and Fulcra call outcomes.
- Run `doorbell run --once --dry-run` to inspect the connection table, redacted webhook plans, and any proposed wake. Exit 0 means no wake is needed. Exit 10 means a wake would be sent.

## Limitations

Doorbell supports one Fulcra account on Linux and ignores legacy mesh shares. Deferred features include per-error backoff, unhealthy and webhook-gap wakes, corrupt-state recovery, delivery IDs and history, long-downtime catch-up, wake size caps, rejected-wake state, automatic webhook pruning, a seven-day startup scan or announcement of existing connections, Standard Webhooks auth, detailed Fulcra exit-code classification, and PyPI distribution.

## License

Apache-2.0. See LICENSE.
