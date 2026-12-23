"""Local coordination between a routine's direct and recovery wake handlers."""

import json
import secrets
from datetime import datetime, timedelta

from .model import ChannelRef, Status, message_key
from .store import StateError, Store


class Ledger:
    def __init__(self, store: Store):
        self.store = store
        self.path = store.state_dir / "handled.json"

    def active(self, now: datetime) -> dict:
        try:
            data = json.loads(self.path.read_text(encoding="utf-8"))
            for entry in data.values():
                if entry["token"] is not None and not isinstance(entry["token"], str):
                    raise ValueError
            return {key: entry for key, entry in data.items()
                    if datetime.fromisoformat(entry["until"]) > now}
        except FileNotFoundError:
            return {}
        except (OSError, ValueError, AttributeError, KeyError, TypeError):
            raise StateError("Cannot read handled.json") from None

    def update(self, ref: ChannelRef, record_id: str, now: datetime, token: str | None,
               pins: frozenset[ChannelRef] | None = None) -> tuple[int, str]:
        key = message_key(ref, record_id)
        with self.store.lock() as locked:
            if not locked:
                return 75, "retry"
            state = self.store.load()
            data = self.active(now)
            entry = data.get(key)
            if token is None:
                if (not state or ref not in state.channels or state.channels[ref].status != Status.CONNECTED
                        or (pins is not None and ref not in pins)):
                    return 4, "outside connected scope"
                if entry:
                    return (75, "retry") if entry["token"] else (10, "handled")
                result = secrets.token_hex(16)
                data[key] = {"token": result, "until": (now + timedelta(minutes=10)).isoformat()}
            else:
                if not entry or not token or token != entry["token"]:
                    return 4, "invalid or expired claim"
                result = "handled"
                data[key] = {"token": None, "until": (now + timedelta(days=30)).isoformat()}
            self.store._write_atomic(self.path, json.dumps(data))
            return 0, result
