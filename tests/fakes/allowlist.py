import json
import re

from agent_doorbell.parse import is_event_type

UTC_TIMESTAMP = re.compile(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d+)?Z")


def assert_allowlisted(testcase, calls):
    for argv in calls:
        match argv:
            case ["share", "list-incoming" | "list-outgoing"] | ["user-info"] | ["webhook", "list"]:
                continue
            case ["get-records", data_type, start, end, *options] if is_event_type(data_type):
                if (UTC_TIMESTAMP.fullmatch(start) and UTC_TIMESTAMP.fullmatch(end)
                        and (not options or (len(options) == 2 and options[0] == "--user-id" and options[1]))):
                    continue
            case ["webhook", "create", "--event", "share.received", "--url", url,
                  "--secret", secret, "--arguments", "{}"] if url and secret:
                continue
            case ["webhook", "create", "--event", "record.write", "--url", url,
                  "--secret", secret, "--arguments", raw] if url and secret:
                try:
                    args = json.loads(raw)
                except ValueError:
                    args = None
                if isinstance(args, dict) and args.keys() == {"fulcra_userid", "data_types"}:
                    peer, types = args["fulcra_userid"], args["data_types"]
                    if (isinstance(peer, str) and peer and isinstance(types, list) and len(types) == 1
                            and isinstance(types[0], str) and is_event_type(types[0])):
                        continue
        redacted = ["<redacted>" if i and argv[i - 1] == "--secret" else arg for i, arg in enumerate(argv)]
        testcase.fail(f"Unexpected fulcra-api argv: {redacted!r}")
