"""Runner installation and optional systemd user unit."""

import os
import signal
import subprocess
import sys
import time
from pathlib import Path

from .fulcra import Fulcra
from .model import Failed

_SYSTEMCTL = ("systemctl", "--user")
_UNIT = "agent-doorbell.service"


def logged_in(cmd: tuple[str, ...]) -> bool:
    try:
        return not isinstance(Fulcra(cmd, read_only=True).user_info(), Failed)
    except OSError:
        return False


def _is_daemon(pid: int) -> bool:
    try:
        return b"agent_doorbell" in Path(f"/proc/{pid}/cmdline").read_bytes()
    except (FileNotFoundError, ProcessLookupError, PermissionError):
        return False


def _daemon_pid(path: Path) -> int | None:
    try:
        pid = int(path.read_bytes())
    except (FileNotFoundError, ValueError):
        return None
    return pid if pid > 0 and _is_daemon(pid) else None


def ensure_daemon(state_dir: Path, *, quiet: bool = False) -> None:
    pidfile = state_dir / "daemon.pid"
    pid = _daemon_pid(pidfile)
    if pid is not None:
        if not quiet:
            print(f"already running (pid {pid})")
        return

    state_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
    child = subprocess.Popen(
        [sys.executable, "-m", "agent_doorbell", "run", "--daemon"],
        start_new_session=True,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        env=os.environ,
    )
    fd = os.open(pidfile, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as file:
        os.fchmod(file.fileno(), 0o600)
        file.write(f"{child.pid}\n")
    print(f"started (pid {child.pid})")


def unit_text(python: str, config: Path) -> str:
    escaped_config = str(config).translate(str.maketrans({
        "\\": r"\\", '"': r'\"', "%": "%%", "\n": r"\n",
    }))
    return (
        "[Unit]\n"
        "Description=agent-doorbell\n\n"
        "[Service]\n"
        f'Environment="DOORBELL_CONFIG={escaped_config}"\n'
        f"ExecStart={python} -m agent_doorbell run --daemon\n"
        "Restart=always\n"
        "RestartSec=30\n\n"
        "[Install]\n"
        "WantedBy=default.target\n"
    )


def _unit_path() -> Path:
    return Path.home() / ".config" / "systemd" / "user" / _UNIT


def install_systemd(config: Path) -> int:
    try:
        status = subprocess.run(
            (*_SYSTEMCTL, "is-system-running"), capture_output=True, text=True,
        )
        available = bool(status.stdout.strip()) and status.stdout.strip() != "offline"
    except OSError:
        available = False
    if not available:
        print("systemd user runner unavailable")
        return 1

    path = _unit_path()
    unit = unit_text(sys.executable, config)
    if not path.exists() or path.read_text(encoding="utf-8") != unit:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(unit, encoding="utf-8")
    subprocess.run((*_SYSTEMCTL, "daemon-reload"), check=True)
    subprocess.run((*_SYSTEMCTL, "enable", "--now", _UNIT), check=True)
    return 0


def uninstall(state_dir: Path) -> None:
    pidfile = state_dir / "daemon.pid"
    pid = _daemon_pid(pidfile)
    if pid is not None:
        try:
            os.kill(pid, signal.SIGTERM)
        except ProcessLookupError:
            pass
        else:
            deadline = time.monotonic() + 5
            while _is_daemon(pid) and time.monotonic() < deadline:
                time.sleep(0.05)
    pidfile.unlink(missing_ok=True)

    path = _unit_path()
    if path.exists():
        subprocess.run((*_SYSTEMCTL, "disable", "--now", _UNIT), check=True)
        path.unlink()
