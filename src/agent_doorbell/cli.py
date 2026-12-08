import argparse
import json
import os
import sys
import time
from datetime import UTC, datetime
from pathlib import Path

from . import __version__, wake
from .config import ConfigError, load_config
from .cycle import CycleReport, Deps, run_cycle, run_daemon
from .fulcra import Fulcra
from .model import Config, Failed
from .store import StateError, Store

_CONFIG_SKELETON = """agent_names = ["replace-me"]

[wake]
url = "https://example.invalid/replace-me"
auth = "github-hmac"
secret_env = "DOORBELL_WAKE_SECRET"

# [[peers]]
# fulcra_userid = "replace-me"
# data_type = "Event/00000000-0000-4000-8000-000000000000"

# [fulcra]
# cmd = ["uvx", "fulcra-api@0.1.62"]
"""
_LOG_LIMIT = 5 * 1024 * 1024


def _init() -> int:
    path = Path(os.environ.get("DOORBELL_CONFIG", "~/.config/doorbell/config.toml")).expanduser()
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    try:
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    except FileExistsError:
        print(f"config exists: {path}")
    else:
        with os.fdopen(fd, "w", encoding="utf-8") as file:
            file.write(_CONFIG_SKELETON)
        print(path)
    return 0


def _file_logger(state_dir: Path):
    path = state_dir / "doorbell.log"

    def log(event: str, **fields: object) -> None:
        state_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
        if path.exists() and path.stat().st_size > _LOG_LIMIT:
            path.replace(path.with_suffix(".log.1"))
        timestamp = datetime.now(UTC).isoformat().replace("+00:00", "Z")
        line = " ".join([timestamp, event, *(f"{key}={value!s}" for key, value in fields.items())])
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
        with os.fdopen(fd, "a", encoding="utf-8") as file:
            file.write(line + "\n")

    return log


def _dry_run_report(report: CycleReport, cfg: Config) -> int:
    print("status\tpeer_name\towner\tdata_type\twebhook")
    for ref, channel in report.channels.items():
        webhook = "yes" if channel.has_webhook else "no"
        print(channel.status, channel.peer_name, ref.owner, ref.data_type, webhook, sep="\t")
    for ref in report.planned_creates:
        arguments = json.dumps({"fulcra_userid": ref.owner, "data_types": [ref.data_type]})
        print(f"fulcra-api webhook create --event record.write --url {cfg.wake_url} "
              f"--secret <redacted> --arguments {arguments}")
    if report.wake_body is None:
        print("no wake")
        print("would_wake: no")
        return 0
    payload = json.loads(report.wake_body)
    print(json.dumps(payload, indent=2))
    print(f"would_wake: yes ({len(payload['items'])} items)")
    return 10


def _run(args: argparse.Namespace, cfg: Config, store: Store) -> int:
    deps = Deps(Fulcra(cfg.fulcra_cmd, read_only=args.dry_run), cfg, store,
                log=_file_logger(cfg.state_dir), version=__version__)
    if args.daemon:
        run_daemon(deps, lambda: datetime.now(UTC), time.sleep)
        return 0
    report = run_cycle(deps, datetime.now(UTC), args.dry_run)
    if report.outcome == "failed":
        print("cycle failed (see log)")
        return 1
    if report.outcome == "skipped_locked":
        print("another run holds the lock")
        return 0
    return _dry_run_report(report, cfg) if args.dry_run else 0


def _status(store: Store) -> int:
    state = store.load()
    print("status\tpeer_name\twebhook")
    if state is not None:
        for channel in state.channels.values():
            webhook = "yes" if channel.has_webhook else "no"
            print(channel.status, channel.peer_name, webhook, sep="\t")
    print(f"pending: {len(state.pending) if state is not None else 0}")
    print(f"sweep cursor: {state.sweep_cursor.isoformat() if state is not None else 'none'}")
    print(f"last reconcile: {state.last_reconcile.isoformat() if state is not None else 'none'}")
    age = store.heartbeat_age(datetime.now(UTC))
    print(f"heartbeat age: {f'{age:.3f} seconds' if age is not None else 'missing'}")
    return 0 if age is not None and age <= 180 else 2


def _wake_test(cfg: Config, store: Store) -> int:
    state = store.load()
    if state is None:
        user = Fulcra(cfg.fulcra_cmd, read_only=True).user_info()
        if isinstance(user, Failed):
            print("wake-test: user-info failed")
            return 1
        our_userid = user.value
    else:
        our_userid = state.our_userid
    body = wake.build_test_body(our_userid, __version__, datetime.now(UTC))
    result = wake.send(cfg.wake_url, body, wake.headers(cfg.auth, cfg.secret, body, __version__))
    if isinstance(result, Failed):
        print("wake-test: request failed")
        return 1
    print(f"wake-test: HTTP {result.value}")
    return 0 if 200 <= result.value < 300 else 1


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(prog="doorbell")
    parser.add_argument("--version", action="version", version=f"%(prog)s {__version__}")
    commands = parser.add_subparsers(dest="command")
    commands.add_parser("init")
    run = commands.add_parser("run")
    mode = run.add_mutually_exclusive_group(required=True)
    mode.add_argument("--once", action="store_true")
    mode.add_argument("--daemon", action="store_true")
    run.add_argument("--dry-run", action="store_true")
    commands.add_parser("status")
    commands.add_parser("wake-test")
    args = parser.parse_args(argv)

    if args.command is None:
        parser.print_help()
        return 0
    if args.command == "run" and args.dry_run and not args.once:
        run.error("--dry-run requires --once")
    try:
        if args.command == "init":
            return _init()
        cfg = load_config(None, os.environ)
        store = Store(cfg.state_dir)
        if args.command == "run":
            return _run(args, cfg, store)
        if args.command == "status":
            return _status(store)
        return _wake_test(cfg, store)
    except (ConfigError, StateError) as exc:
        print(exc, file=sys.stderr)
        return 3
