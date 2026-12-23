import argparse
import json
import os
import subprocess
import sys
import time
from datetime import UTC, datetime
from pathlib import Path

from . import __version__, install, wake
from .config import DEFAULT_FULCRA_CMD, ConfigError, config_path, load_config
from .cycle import CycleReport, Deps, run_cycle, run_daemon
from .fulcra import Fulcra
from .ledger import Ledger
from .model import ChannelRef, Config, Failed
from .store import StateError, Store

_CONFIG_SKELETON = """agent_names = ["replace-me"]
# require_completion = true  # Only after both wake paths use claim and complete.
# share_events = true  # All incoming direct shares reach this URL. Configure the handler first.
# peers_only = true    # Restrict discovery to [[peers]] below.
# include_unaddressed = false  # Sweep only explicit recipients and "all".

[wake]
url = "https://example.invalid/replace-me"
auth = "bearer"
secret_env = "DOORBELL_WAKE_SECRET"

# [[peers]]
# fulcra_userid = "replace-me"
# data_type = "Event/00000000-0000-4000-8000-000000000000"

# [fulcra]
# cmd = ["uvx", "fulcra-api@0.1.62"]
"""
_LOG_LIMIT = 5 * 1024 * 1024


def _init(path: Path) -> int:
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


def _install(args: argparse.Namespace) -> int:
    path = config_path(os.environ)
    try:
        cfg = load_config(path, os.environ)
    except ConfigError as exc:
        cfg = None
        config_error = str(exc)

    if not args.ensure:
        cmd = cfg.fulcra_cmd if cfg is not None else DEFAULT_FULCRA_CMD
        if not install.logged_in(cmd):
            print("Fulcra CLI is not logged in. Run: uvx fulcra-api auth login --get-auth-url, "
                  "open the URL, then uvx fulcra-api auth login --device-code <code>")
            return 1
        if not path.exists():
            _init(path)
            print(f"edit {path}, put the secret in ~/.config/doorbell/secret (chmod 600), "
                  "then rerun doorbell install")
            return 1
    if cfg is None:
        print(config_error, file=sys.stderr)
        return 1
    if args.systemd:
        return install.install_systemd(path.absolute())
    install.ensure_daemon(cfg.state_dir, quiet=args.ensure)
    return 0


def _uninstall() -> int:
    try:
        state_dir = load_config(None, os.environ).state_dir
    except ConfigError:
        state_dir = Path(os.environ.get(
            "DOORBELL_STATE_DIR", "~/.local/state/doorbell",
        )).expanduser()
    install.uninstall(state_dir)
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
    for sub_id in report.unmanaged:
        print(f"review existing subscription outside current scope: {sub_id}")
    if report.create_share:
        print(f"fulcra-api webhook create --event share.received --url {wake.mask_url(cfg.wake_url)} "
              "--secret <redacted> --arguments '{}'")
    for ref in report.planned_creates:
        arguments = json.dumps({"fulcra_userid": ref.owner, "data_types": [ref.data_type]})
        print(f"fulcra-api webhook create --event record.write --url {wake.mask_url(cfg.wake_url)} "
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
    log = _file_logger(cfg.state_dir)
    deps = Deps(Fulcra(cfg.fulcra_cmd, read_only=args.dry_run, log=log), cfg, store,
                log=log, version=__version__, read_clock=lambda: datetime.now(UTC))
    if args.daemon:
        run_daemon(deps, lambda: datetime.now(UTC), time.sleep)
        return 0
    report = run_cycle(deps, datetime.now(UTC), args.dry_run, reconcile=args.reconcile or args.dry_run)
    if report.list_failed:
        print("webhook list failed, subscription changes deferred", file=sys.stderr)
        return 1
    if report.outcome == "failed":
        print("cycle failed (see log)")
        return 1
    if report.outcome == "skipped_locked":
        print("another run holds the lock")
        return 75 if args.reconcile else 0
    return _dry_run_report(report, cfg) if args.dry_run else 0


def _status(store: Store) -> int:
    state = store.load()
    print("status\tpeer_name\twebhook")
    if state is not None:
        print(f"share.received subscription: {state.share_webhook_id or 'none observed'}")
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
    response = result.value
    print(f"wake-test: HTTP {response.status}")
    if 200 <= response.status < 300:
        return 0
    detail = wake.scrub_response(response.body, cfg.wake_url, cfg.secret).strip()[:500]
    print(f"response: {detail}")
    if response.status in (401, 403):
        print("hint: check [wake] auth (bearer vs github-hmac) and the secret")
    return 1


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
    run.add_argument("--reconcile", action="store_true", help="refresh subscriptions now with --once")
    for name in ("claim", "complete"):
        command = commands.add_parser(name)
        command.add_argument("owner")
        command.add_argument("channel")
        command.add_argument("record_id")
        if name == "complete":
            command.add_argument("token")
    commands.add_parser("status")
    commands.add_parser("wake-test")
    installer = commands.add_parser("install")
    runner = installer.add_mutually_exclusive_group()
    runner.add_argument("--systemd", action="store_true")
    runner.add_argument("--ensure", action="store_true")
    commands.add_parser("uninstall")
    args = parser.parse_args(argv)

    if args.command is None:
        parser.print_help()
        return 0
    if args.command == "run" and args.reconcile and not args.once:
        run.error("--reconcile requires --once")
    if args.command == "run" and args.dry_run and not args.once:
        run.error("--dry-run requires --once")
    if args.command in ("install", "uninstall"):
        try:
            return _install(args) if args.command == "install" else _uninstall()
        except (OSError, subprocess.CalledProcessError):
            print(f"Runner {args.command} failed", file=sys.stderr)
            return 1
    try:
        if args.command == "init":
            return _init(config_path(os.environ))
        cfg = load_config(None, os.environ)
        store = Store(cfg.state_dir)
        if args.command == "run":
            return _run(args, cfg, store)
        if args.command in ("claim", "complete"):
            code, result = Ledger(store).update(
                ChannelRef(args.owner, args.channel), args.record_id, datetime.now(UTC),
                getattr(args, "token", None), cfg.pins if cfg.peers_only else None,
            )
            print(result)
            return code
        if args.command == "status":
            return _status(store)
        return _wake_test(cfg, store)
    except (ConfigError, StateError) as exc:
        print(exc, file=sys.stderr)
        return 3
