#!/usr/bin/env python3

import json
import os
from pathlib import Path
import subprocess
import sys
import time


def matches_command(path, args):
    if not path.exists():
        return False
    prefixes = map(str.split, path.read_text().splitlines())
    return any(args[:len(prefix)] == prefix for prefix in prefixes if prefix)


def consume_attempt(path):
    remaining = int(path.read_text()) if path.exists() else 0
    if remaining <= 0:
        return False
    path.write_text(str(remaining - 1))
    return True


def main() -> int:
    scenario = Path(os.environ["FAKE_FULCRA_DIR"])
    args = sys.argv[1:]
    with (scenario / "calls.jsonl").open("a") as calls:
        calls.write(json.dumps(args) + "\n")

    mode_file = scenario / "mode"
    mode = mode_file.read_text().strip() if mode_file.exists() else "ok"
    if mode == "spawn-grandchild":
        subprocess.Popen([
            sys.executable, "-c", "import time; time.sleep(600)", os.environ["FAKE_MARKER"],
        ])
    if (mode in ("hang", "spawn-grandchild") or matches_command(scenario / "hang_on", args)
            or consume_attempt(scenario / "hang_first")):
        time.sleep(600)

    if (mode == "fail" or matches_command(scenario / "fail_on", args)
            or consume_attempt(scenario / "fail_first")):
        stderr = scenario / "stderr"
        if stderr.exists():
            sys.stderr.buffer.write(stderr.read_bytes())
        return 1

    default = ""
    match args:
        case ["share", "list-incoming"]:
            fixture = "incoming.jsonl"
        case ["share", "list-outgoing"]:
            fixture = "outgoing.jsonl"
        case ["user-info"]:
            fixture, default = "user_info.json", '{"userid":"u-self"}'
        case ["webhook", "list"]:
            fixture = "webhooks.jsonl"
        case ["get-records", data_type, *_]:
            fixture = f"records/{data_type.replace('/', '_')}.jsonl"
        case ["webhook", "create", *_]:
            arguments = json.loads(args[args.index("--arguments") + 1])
            print(json.dumps({
                "id": "wh-" + arguments["data_types"][0].split("/", 1)[1] if arguments else "wh-share",
                "secret": args[args.index("--secret") + 1],
                "url": args[args.index("--url") + 1],
            }))
            return 0
        case _:
            return 1
    path = scenario / fixture
    sys.stdout.write(path.read_text() if path.exists() else default)
    return 0


if __name__ == "__main__":
    sys.exit(main())
