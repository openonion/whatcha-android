#!/usr/bin/env python3
"""Issue one family ticket. Run beside agent.py with co's own Python (see RUNBOOK)."""
import argparse
import base64
from contextlib import contextmanager
import fcntl
import hashlib
import json
from pathlib import Path
import secrets
import time
from urllib.request import urlopen

from nacl.signing import SigningKey

TICKET_SECONDS = 7 * 24 * 60 * 60


def read_tickets(co_dir):
    path = co_dir / "tickets.json"
    return json.loads(path.read_text()) if path.exists() else {}


@contextmanager
def edit_tickets(co_dir):
    """Serialize issuer/host edits; readers see a whole file after replacement."""
    co_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
    with (co_dir / "tickets.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        records = read_tickets(co_dir)
        yield records
        pending = co_dir / "tickets.json.pending"
        pending.touch(mode=0o600, exist_ok=True)
        pending.write_text(json.dumps(records, ensure_ascii=False, indent=2) + "\n")
        pending.replace(co_dir / "tickets.json")


def ticket_available(record, now):
    if record.get("revoked_at"):
        return False
    unused = record.get("reusable") or record["used_at"] is None
    return unused and 0 <= now - record["created_at"] < TICKET_SECONDS


def revoked_key(address):
    return "revoked-" + hashlib.sha256(address.encode()).hexdigest()


def address_revoked(co_dir, address):
    tickets = read_tickets(co_dir)
    matches = [record for record in tickets.values()
               if record.get("address") == address and not record.get("reusable")]
    return all(record.get("revoked_at") for record in matches) if matches else revoked_key(address) in tickets


def issue_ticket(co_dir, address, label, reusable=False, *, replace_pending=False, no_ai=False):
    agent = bytes.fromhex(address.removeprefix("0x"))
    if len(agent) != 32:
        raise ValueError("agent address must contain 32 bytes")
    token = secrets.token_bytes(12)
    code = base64.urlsafe_b64encode(token).decode().rstrip("=")
    with edit_tickets(co_dir) as records:
        now = time.time()
        if replace_pending and not reusable:
            for record in records.values():
                if (not record.get("revoked_at") and not record.get("address") and not record.get("reusable")
                        and record["label"].strip() == label and ticket_available(record, now)):
                    record["revoked_at"] = now
        records[code] = {"label": label, "created_at": now, "used_at": None, "reusable": reusable}
        if no_ai:
            records[code]["no_ai"] = True
    return format_ticket(address, code)


def format_ticket(address, code):
    agent = bytes.fromhex(address.removeprefix("0x"))
    token = base64.urlsafe_b64decode(code + "=" * (-len(code) % 4))
    if len(token) != 12 or len(agent) != 32:
        raise ValueError("invalid family invitation")
    payload = base64.urlsafe_b64encode(agent + token).decode().rstrip("=")
    return f"「在干嘛」家人口令 #WC1.{payload}#\n长按这条消息，点「复制」，再打开「在干嘛」"


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("label")
    parser.add_argument("--port", type=int, default=8000)
    parser.add_argument("--reusable", action="store_true", help="admit any number of phones, e.g. for App Review")
    args = parser.parse_args()
    co_dir = Path(__file__).resolve().parent / ".co"
    key_path = co_dir / "keys" / "agent.key"
    if not key_path.exists():
        key_path = Path.home() / ".co" / "keys" / "agent.key"
    if not key_path.exists():
        parser.error("No agent key found in this project or ~/.co. Start the host with its existing identity first.")
    key = SigningKey(key_path.read_bytes())
    with urlopen(f"http://localhost:{args.port}/info") as response:
        address = json.load(response)["address"]
    if address != "0x" + bytes(key.verify_key).hex():
        parser.error("This port serves a different agent. Start this project's host on its own port and use the same --port here.")
    print(issue_ticket(co_dir, address, args.label, args.reusable))


if __name__ == "__main__":
    main()
