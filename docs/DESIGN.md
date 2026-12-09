# agent-doorbell — DESIGN sketch (lean)

goal: implement SPEC.md (draft 2, lean) as a stdlib-only python package. no code here beyond type and signature sketches. date 2026-12-08.
principles applied (leaf skills read this session): *model the domain* → closed unions and an enum instead of status booleans; *boundary discipline* → all parsing in two places (`parse.py`, `config.py`), pure core, thin shell; *make operations idempotent* → each cycle derives its work from state, temp+rename writes, items recorded only after a 2xx; *sequence verifiable units* → the step plan in §8.

## 1. shape (two options, one chosen)
- **A. pure core + thin shell (chosen).** shell gathers parsed observations, pure functions return the next `State` plus what to do, shell executes. every rule in SPEC §4 is testable with no process, no network, no clock.
- B. straight-line script mutating a state dict inline. fewer files, but B1–B14 become untestable without faking subprocesses, and each state field ends up with several writers. rejected.

state has one owner: `store.py` loads/saves it, `cycle.py` is the only caller that threads it through the pure functions.

## 2. layout
```
pyproject.toml            # name agent-doorbell, requires-python >=3.11, no deps, [project.scripts] doorbell = agent_doorbell.cli:main
src/agent_doorbell/
  model.py     # types (§3). no logic beyond tiny properties
  parse.py     # BOUNDARY: fulcra json lines -> model types; wake-target validation
  config.py    # BOUNDARY: toml + env -> Config; refuses loose file perms
  core.py      # PURE: classification, status diff, triage, webhook plan, pending merge
  wake.py      # build_body/sign (pure) + send (urllib, effectful)
  proc.py      # run_group(): process-group timeouts. only fulcra.py imports it
  fulcra.py    # closed call union + Fulcra: the allowlist enforcement point
  store.py     # State load/save (atomic), Lock (flock), heartbeat
  cycle.py     # run_cycle(): the loop body; schedule of poll/sweep/reconcile
  cli.py       # argparse: run, status, wake-test, install, uninstall
  install.py   # runner: nohup+pidfile, optional systemd user unit, --ensure
tests/  fakes/fake_fulcra.py  fakes/receiver.py  test_*.py   # unittest only
```
`python -m unittest` is the test command. no pytest, no third-party anything at runtime.

## 3. types (model.py)
```python
UserId = NewType("UserId", str); DataType = NewType("DataType", str)   # "Event/<uuid>", validated in parse
GrantId = NewType("GrantId", str); RecordId = NewType("RecordId", str); WebhookId = NewType("WebhookId", str)

class Kind(StrEnum): MESSAGE="message"; REPLY="reply"; ACK="ack"
class Status(StrEnum): WANTS_TO_CONNECT; CONNECTED; ENDED

@dataclass(frozen=True) class ChannelRef: owner: UserId; data_type: DataType      # B1: identity = owner + exact uuid
@dataclass(frozen=True) class IncomingShare: ref: ChannelRef; grant_id: GrantId; datashare_id: str; peer_name: str; share_name: str
@dataclass(frozen=True) class OutgoingShare: data_type: DataType; allowed: frozenset[UserId]
@dataclass(frozen=True) class OwnRecord: id: RecordId; in_reply_to: RecordId | None   # our channel, for the answered check
@dataclass(frozen=True) class Record: id: RecordId; start_time: datetime; kind: Kind | None; recipients: tuple[str, ...] | None
@dataclass(frozen=True) class WebhookSub: id: WebhookId; url: str; owned_channel: ChannelRef | None   # None = foreign, parsed once

@dataclass(frozen=True) class ChannelState: status: Status; grant_id: GrantId; datashare_id: str; peer_name: str; our_channels: tuple[DataType, ...]; has_webhook: bool; our_outboxes_at_request: tuple[DataType, ...] | None = None

# wake items: closed union, each knows its dedupe key
@dataclass(frozen=True) class ConnectionRequest: grant_id; datashare_id; ref: ChannelRef; peer_name: str   # key "request:<grant_id>"
@dataclass(frozen=True) class ConnectionEnded:   grant_id; ref: ChannelRef                                  # key "ended:<grant_id>"
@dataclass(frozen=True) class NewMessage:        ref: ChannelRef; record: Record                           # key "msg:<record_id>"
WakeItem = ConnectionRequest | ConnectionEnded | NewMessage

@dataclass(frozen=True) class State:
    our_userid: UserId; baselined: bool; sweep_cursor: datetime; last_reconcile: datetime
    channels: Mapping[ChannelRef, ChannelState]; pending: tuple[WakeItem, ...]; seen: Mapping[str, datetime]

class Secret:  # repr/str -> "<redacted>"; .reveal() only inside wake.py and fulcra.py
@dataclass(frozen=True) class Config: wake_url: str; auth: Literal["github-hmac","bearer"]; secret: Secret; agent_names: tuple[str,...]; pins: frozenset[ChannelRef]; fulcra_cmd: tuple[str,...]; state_dir: Path

Result = Ok[T] | Failed        # Failed(kind: "timeout"|"exit"|"parse"|"missing", detail: str, stderr: str="")
```
illegal states removed: no status other than the three, no item without its key, no channel without an owner. "waiting" (outgoing-only) is not modelled: SPEC doesn't act on it.

## 4. pure core (core.py)
```python
def candidates(shares: Sequence[IncomingShare], pins: frozenset[ChannelRef]) -> tuple[IncomingShare, ...]   # B2, B3 (legacy never parsed into IncomingShare)
def derive_channels(prev: Mapping[ChannelRef, ChannelState], cands, outgoing: Sequence[OutgoingShare], pins: frozenset[ChannelRef]) -> Mapping[ChannelRef, ChannelState]  # B4, has_webhook carried over
def poll_items(prev, nxt) -> tuple[WakeItem, ...]                    # B5 new wants_to_connect, B6 vanished -> ended
def webhooks_to_create(channels, subs: Sequence[WebhookSub], wake_url) -> tuple[ChannelRef, ...]   # B8, B10: connected and no owned sub
def sweep_window(cursor: datetime, now: datetime) -> tuple[datetime, datetime]   # (cursor - 30min, now)
def new_messages(ref, records, names: tuple[str,...]) -> tuple[NewMessage, ...]  # kind in {message,reply}; recipients None or hits names/"all"
def drop_answered(msgs, own: Sequence[OwnRecord]) -> tuple[NewMessage, ...]  # Q4(b): drop ids that appear as in_reply_to on our channel
def add_pending(state, items, now) -> State          # drop items whose key is in pending or seen (B14)
def mark_delivered(state, now) -> State              # pending -> seen, prune seen > 30d
```
no clock, no io, no logging in this file. `grep -E "import (os|subprocess|urllib|time)" core.py` is empty (a test).

## 5. effectful shell
- `proc.run_group(argv, timeout_s, grace_s=5.0, env=None)` captures stdout and stderr separately and returns `ProcResult(returncode, stdout, stderr, timed_out)`. on timeout it sends SIGTERM to the process group, waits up to the grace period, sends SIGKILL and drains both pipes (B17). on non-zero exit, `Fulcra.run` puts the scrubbed stderr tail in `Failed.stderr` (SPEC §8).
- **fulcra.py: the allowlist.** a closed union `FulcraCall = ListIncoming | ListOutgoing | GetRecords(data_type,start,end,user_id) | WebhookList | WebhookCreate(ref,url,secret) | UserInfo`. one `match` in `_argv(call)` is the only place argv is built; `Fulcra.run(call)` delegates each attempt to `_attempt(call)`, the only caller of `proc.run_group`; typed wrappers (`list_incoming() -> Result[tuple[IncomingShare,...]]` etc.) parse via `parse.py`. there is no method that takes a raw string. `Fulcra(read_only=True)` raises `WriteForbidden` on `WebhookCreate` (dry-run). enforcement tests: (1) fake cli logs every argv, test asserts each is in the allowlist; (2) `test_proc_imported_only_by_fulcra`; (3) source scan: argv tokens in `fulcra.py` ⊆ allowlist.
- **wake.build_body(items, cfg, now) -> bytes**, **wake.headers(cfg, raw_body) -> dict**: `github-hmac` → `X-Hub-Signature-256: sha256=<hex>`; `bearer` → `Authorization`. both pure, tested against known vectors. **wake.send(url, body, headers, timeout=20) -> Result[int]**: `urllib`, https required (http only if `DOORBELL_TESTING=1`), redirects disabled via a no-redirect handler.
- **store.py**: `load() -> State | None` (None = first run; unreadable file → raise with a clear message), `save(state)` = write tmp in same dir, fsync, `os.replace`, mode 0600. `Lock`: context manager over `flock(LOCK_EX|LOCK_NB)`, yields False if held. `heartbeat(path, ok)`: atomic one-line write.

## 6. the cycle (cycle.py)
```python
def run_cycle(deps: Deps, now: datetime, *, dry_run=False) -> CycleReport
# Deps = Fulcra, Config, Store, send: Callable, log: Callable   (clock passed in, never read inside)
```
1. `with lock:` else return `skipped_locked`.
2. `state = store.load()`; `first = state is None`.
3. **poll (always):** `list_incoming`, `list_outgoing`. any `Failed` → log kind, skip steps 4–6 (B6 rule), go to 7.
   `nxt = derive_channels(...)` uses config pins and previously connected refs to identify established candidates by owner and exact `Event/<uuid>`. A candidate with a readable outgoing Event share connects if it is established, its owner has no established candidate, or the owner can read an outgoing Event UUID absent from the candidate's snapshot. Capture the snapshot from the current outgoing shares when a candidate first appears, reappears after ending, or has an unknown snapshot in legacy state. The optional snapshot lives in schema v1, where a missing or null value means unknown. For an already connected owner, `poll_items` reports the new channel as a request and emits no wake when it connects. An exact pin also allows the channel to connect using an existing outbox. Each newly connected channel without a webhook gets a `WebhookCreate` attempt. A failure leaves `has_webhook=False` and hourly reconciliation retries.
4. **reconcile** if `now - last_reconcile >= 3600` or first: `webhook_list` → `webhooks_to_create` → creates.
5. **sweep** after baseline when `now - sweep_cursor >= timedelta(seconds=cfg.sweep_interval_s)` (default 60s). call `get_records` once per connected channel over `sweep_window(cursor, now)`. if `new_messages` finds a match, call `get_own_records` for each outgoing channel shared with that peer over the same window, then `drop_answered`. a failed peer or own read logs `sweep_failed` and skips that incoming channel. pass items from other channels to the wake step. keep the cursor on any read failure. on full success set it to now and log `sweep_ok` with the connected channel count, peer record count and elapsed milliseconds.
6. **wake:** `state = add_pending(state, items)`; if `pending` and not first-run: `send`; `2xx` → `mark_delivered`.
   first run: `state = baselined(...)` with no items added; cursor = now (B7). state saved only if the cycle's mandatory calls all succeeded, so a failed first cycle is still a first run.
7. `store.save(state)` (skipped in dry-run), `heartbeat(ok=bool)` (always, so a failing-but-alive daemon is distinguishable from a dead one).

scheduling is by timestamps in state, not timers: the daemon is `while True: run_cycle(); sleep(60 ± 10%)`. a long sleep (box suspended) just makes the next cycle's sweep window wider. `--once` is one `run_cycle`; `--dry-run` is `read_only` Fulcra + no save + prints the plan instead of sending.

## 7. tests
fakes: `fakes/fake_fulcra.py` is a script run as `fulcra.cmd`; behavior comes from a scenario dir (json fixtures per subcommand + `mode` file: `ok | hang | spawn-grandchild | fail`) and every invocation is appended to `calls.jsonl`. `fakes/receiver.py` is an in-process `http.server` thread with a programmable status sequence that records headers + raw body.

| SPEC test | how |
|---|---|
| T1, T2, T4 (plan), T5 (matrix) | table tests on `core.py` with `parse.py` fixtures copied from real (sanitized) output shapes. no fakes |
| T3 allowlist | fake cli call log + the two static tests in §5 |
| T4 (argv), T6 | `run_cycle` against fake cli + receiver: exact `webhook create` argv; quiet = 0 POST; 500 then 200 = one delivery, none after |
| T7 hang | scenario `spawn-grandchild`, 1s timeout; `pgrep -f <marker>` empty; ×50 |
| T8 | kill a subprocess mid-`save` (tmp left behind, old file intact); two `run --once` in parallel; stale heartbeat → `status` 2 |
| T9 secret | run a scenario with a canary secret, then `grep -r` the state dir, captured logs, dry-run stdout, receiver bodies, and `git grep` the repo |
| T10 | dry-run: state mtime unchanged, 0 receiver hits, 0 write calls; install/uninstall twice in a temp `HOME` |
| T11 compat | `uvx fulcra-api@0.1.62 --version`; `webhook events` contains `record.write` (marked `live`, skipped offline) |

## 8. step plan (each = one Codex call; done only when `python -m unittest` is green and `git diff` reviewed)
local git repo under `/workspace/agent-doorbell`; no GitHub repo until Michael says so.
1. **scaffold**: pyproject, src layout, empty modules, `doorbell --version`, one passing test. *done:* `python -m unittest` ok; `doorbell --version` prints.
2. **model + parse + config**: §3 types; parse incoming/outgoing/webhook-list/get-records; config loader with perm check; `Secret`. *done:* fixtures for the 32-grant shape → 5 candidates (T1); `repr(Secret)` redacted.
3. **core**: §4 functions incl. `drop_answered`. *done:* T2, T4 (plan), T5 (incl. answered-on-our-channel → no item), and the no-io import test.
4. **wake**: body, headers, send, no-redirect, https rule. *done:* HMAC vectors (compare against `hmac` stdlib in the test and a hardcoded known vector); receiver test for 200/500/redirect.
5. **proc + fulcra + fake cli**: `run_group`, closed call union, wrappers, `fake_fulcra.py`. *done:* T3 and T7 (×50 no leaks).
6. **store + lock + heartbeat**: *done:* T8.
7. **cycle**: §6 including baseline, pending/seen, own-channel read only when the peer read found candidates. *done:* T6, T2 baseline end-to-end, B7 scenarios, answered record → no wake.
8. **cli**: run `--once/--daemon/--dry-run`, `status`, `wake-test`. *done:* T9 canary, T10 dry-run.
9. **install + docs**: nohup+pidfile, `--ensure`, optional systemd unit, `install.sh`, README, `examples/`. *done:* T10 install idempotence in temp `HOME`; README quickstart run by hand in a scratch dir.
10. **review pass**: `no-comments`, `blast-radius` on the diff, `prove-it-works` against live read-only fulcra (`--dry-run`), then T12.

## 9. live smoke (T12) — needs Michael's yes first
**Fulcra writes, exactly:** `webhook create` once per connected peer channel (N, printed by the dry-run first; I will ask for approval with that number — if N > 1 I can pin one peer with a temp config to keep it at 1), all pointing at the throwaway URL; then I delete the same N subscriptions by id with `uvx fulcra-api webhook delete <id>`, found by filtering `webhook list` on the throwaway URL (the doorbell tool itself never deletes). zero record writes, zero sends, zero share changes. the old poller and its files are not touched; doorbell uses a temp `state_dir`.
**Needs from Grok Bot:** a throwaway routine with a webhook trigger whose prompt is "log the event and stop", its URL, and its secret, dropped into a 0600 env file on the box (never in chat). then:
1. `doorbell run --once --dry-run` against live Fulcra → read the plan.
2. Run `doorbell wake-test` with the default `bearer` mode and verify that the routine fires and returns HTTP 2xx. The Grok Bot routine webhook returned HTTP 401 with `github-hmac` and HTTP 200 with `bearer` in the live test.
3. approved creates (step above) → `webhook list` shows them → deletes → list shows none of ours.
4. if a peer happens to write during the window, a direct delivery reaches the throwaway routine (bonus evidence for Q3, not required).

## 10. questions
- Q4 decided: answered check in the sweep only (§4 `drop_answered`, §6 step 5).
- step 10 uses `blast-radius` only, no `interrogate` panel (decided).
