"""Process execution with process-group timeouts."""

import os
import signal
import subprocess
from collections.abc import Mapping, Sequence
from dataclasses import dataclass


@dataclass(frozen=True)
class ProcResult:
    returncode: int | None
    stdout: str
    stderr: str
    timed_out: bool


def run_group(
    argv: Sequence[str],
    timeout_s: float,
    grace_s: float = 5.0,
    env: Mapping[str, str] | None = None,
) -> ProcResult:
    """Terminate the entire process group on timeout (B17)."""
    try:
        child = subprocess.Popen(
            argv,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            stdin=subprocess.DEVNULL,
            start_new_session=True,
            text=True,
            errors="replace",
            env=env,
        )
    except FileNotFoundError:
        return ProcResult(None, "", "", False)

    try:
        stdout, stderr = child.communicate(timeout=timeout_s)
    except subprocess.TimeoutExpired:
        for sig in (signal.SIGTERM, signal.SIGKILL):
            try:
                os.killpg(child.pid, sig)
            except ProcessLookupError:
                pass
            if sig == signal.SIGTERM:
                try:
                    child.wait(grace_s)
                except subprocess.TimeoutExpired:
                    pass
        stdout, stderr = child.communicate()
        return ProcResult(child.returncode, stdout, stderr, True)
    return ProcResult(child.returncode, stdout, stderr, False)
