"""Private HTTPS service for the child-side Whatcha app."""
import argparse
import base64
import binascii
import fcntl
import hashlib
import hmac
import json
import os
import re
import sqlite3
import ssl
import tempfile
import threading
import time
from contextlib import closing
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlsplit
from uuid import UUID, uuid4

from connectonion.network.host.session.storage import SessionStorage, session_owner
from connectonion.network.host.session.ui import session_to_chat_items
from nacl.exceptions import BadSignatureError
from nacl.signing import VerifyKey
from handoffs import Handoffs

from ticket import address_revoked, format_ticket, revoked_key, edit_tickets, issue_ticket, read_tickets, ticket_available


class ChildMessages:
    """Keep manual messages independent of the model's session writes."""

    def __init__(self, directory: Path):
        directory.mkdir(mode=0o700, parents=True, exist_ok=True)
        self.path = directory / "child-messages.sqlite3"
        with closing(self.connect()) as db, db:
            db.execute("""CREATE TABLE IF NOT EXISTS messages (
                sequence INTEGER PRIMARY KEY, id TEXT NOT NULL UNIQUE,
                parent TEXT NOT NULL, text TEXT NOT NULL, at INTEGER NOT NULL
            )""")
            db.execute("CREATE INDEX IF NOT EXISTS messages_by_parent ON messages(parent, sequence)")

            if "media" not in {row["name"] for row in db.execute("PRAGMA table_info(messages)")}:
                db.execute("ALTER TABLE messages ADD COLUMN media TEXT")

    def connect(self):
        db = sqlite3.connect(self.path)
        db.row_factory = sqlite3.Row
        return db

    def send(self, parent: str, message_id: str, text: str, media=None) -> bool:
        encoded = json.dumps(media, sort_keys=True) if media else None
        with closing(self.connect()) as db, db:
            db.execute(
                "INSERT OR IGNORE INTO messages(id, parent, text, at, media) VALUES (?, ?, ?, ?, ?)",
                (message_id, parent, text, time.time_ns() // 1_000_000, encoded),
            )
            record = db.execute("SELECT parent, text, media FROM messages WHERE id = ?", (message_id,)).fetchone()
            return (record["parent"], record["text"], record["media"]) == (parent, text, encoded)

    def add_previews(self, members: list[dict]) -> None:
        # Use the parent/sequence index and never put sent messages in Host history.
        with closing(self.connect()) as db:
            for member in members:
                if not member["paired"]:
                    continue
                row = db.execute(
                    "SELECT text, at FROM messages WHERE parent = ? ORDER BY sequence DESC LIMIT 1",
                    (member["id"],),
                ).fetchone()
                if row:
                    member["lastDirect"] = dict(row)

    def list(self, parent: str, after: int = 0) -> list[dict]:
        with closing(self.connect()) as db:
            page = []
            size = 0
            for row in db.execute(
                "SELECT id, sequence, text, at, media FROM messages WHERE parent = ? AND sequence > ? "
                "ORDER BY sequence LIMIT 100", (parent, after)
            ):
                message = dict(row)
                media = message.pop("media")
                if media:
                    message["media"] = json.loads(media)
                    size += len(media)
                page.append(message)
                if size >= 2_000_000:
                    break
            return page


def voice_content(url):
    prefix = "data:audio/mp4;base64,"
    if not isinstance(url, str) or not url.startswith(prefix) or len(url) > 1_400_000:
        return None
    encoded = url[len(prefix):]
    try:
        data = base64.b64decode(encoded, validate=True)
    except ValueError:
        return None
    return encoded if data[4:8] == b"ftyp" else None


def checked_media(media):
    if not isinstance(media, dict) or not isinstance(media.get("data"), str):
        raise ValueError
    data = media["data"]
    if media.get("kind") == "photo" and photo_content("data:image/jpeg;base64," + data):
        return {"kind": "photo", "data": data}
    seconds = media.get("seconds")
    if (media.get("kind") == "voice" and type(seconds) is int and 1 <= seconds <= 30
            and voice_content("data:audio/mp4;base64," + data)):
        return {"kind": "voice", "data": data, "seconds": seconds}
    raise ValueError


def paired_addresses(directory: Path) -> set[str]:
    return {record["address"] for record in read_tickets(directory).values()
            if record.get("address") and not record.get("reusable") and not record.get("revoked_at")}


def _chat_timestamps(session: dict) -> dict[tuple[str, str], int]:
    """Map chat item keys to Unix milliseconds from the corresponding host turn."""
    messages = session.get("messages", [])
    trace = session.get("trace", [])
    inputs = [event for event in trace if event.get("type") == "user_input"]
    user_indices = [index for index, msg in enumerate(messages)
                    if msg.get("role") == "user" and not msg.get("internal")]
    if len(inputs) == len(user_indices):
        input_by_index = dict(zip(user_indices, inputs))
    else:
        # Resumed legacy histories can have an untraced prefix. Recover only
        # the contiguous suffix whose text also agrees with the host trace.
        input_by_index = {}
        for index, event in zip(reversed(user_indices), reversed(inputs)):
            prompt = event.get("content")
            if not isinstance(prompt, str) or prompt != messages[index].get("content"):
                break
            input_by_index[index] = event
    results = {event["turn"]: event for event in trace
               if event.get("type") == "turn_result" and type(event.get("turn")) is int}

    timestamps = {}
    result = {}
    for index, msg in enumerate(messages):
        item_id = f"msg-{index}"
        if msg.get("role") == "user" and not msg.get("internal"):
            event = input_by_index.get(index, {})
            turn = event.get("turn")
            result = results.get(turn, {}) if type(turn) is int else {}
            sender = "user"
        elif msg.get("role") == "assistant" and msg.get("content"):
            event = result
            sender = "agent"
            if isinstance(msg.get("id"), str) and msg["id"]:
                item_id = msg["id"]
        else:
            continue
        ts = event.get("ts")
        if type(ts) in (int, float) and 0 <= ts * 1000 < 2**63:
            timestamps[sender, item_id] = int(ts * 1000)
    return timestamps


def photo_content(url):
    if not isinstance(url, str) or len(url) > 1_400_000:
        return None
    prefix, _, encoded = url.partition(",")
    if prefix not in ("data:image/jpeg;base64", "data:image/png;base64"):
        return None
    try:
        data = base64.b64decode(encoded, validate=True)
    except (ValueError, binascii.Error):
        return None
    if data.startswith((b"\xff\xd8\xff", b"\x89PNG\r\n\x1a\n")):
        return encoded
    return None


def chat_messages(session, *, include_photos=False):
    payload = session.session or {}
    timestamps = _chat_timestamps(payload)
    photos = payload.get("family_photos")
    messages = []
    for item in session_to_chat_items(payload):
        sender, content = item["type"], item.get("content")
        if sender not in ("user", "agent"):
            continue
        url = None
        if sender == "user" and isinstance(photos, dict):
            url = photos.get(item["id"])
        if isinstance(content, list):
            parts = [p for p in content if isinstance(p, dict)]
            content = "\n".join(p["text"] for p in parts
                                if p.get("type") == "text" and isinstance(p.get("text"), str))
            if sender == "user":
                for part in parts:
                    if part.get("type") == "image_url":
                        image = part.get("image_url")
                        url = image.get("url") if isinstance(image, dict) else image
                        break
        if not isinstance(content, str) or not (content or url):
            continue
        message = {"id": item["id"], "sender": sender, "text": content}
        if photo := photo_content(url):
            message["hasPhoto"] = True
            if include_photos:
                message["photo"] = photo
        at = timestamps.get((sender, item["id"]))
        if at is not None:
            message["at"] = at
        messages.append(message)
    # Insert prompt-only turns before the first later message at that slot.
    history = payload.get("family_photo_history") or []
    if isinstance(history, list):
        for number, archived in enumerate(history):
            if not isinstance(archived, dict) or not isinstance(archived.get("index"), int):
                continue
            photo = photo_content(archived.get("url"))
            text = archived.get("text")
            if photo or archived.get("voice") or (isinstance(text, str) and text):
                position = next((i for i, row in enumerate(messages)
                                 if row["id"].startswith("msg-") and row["id"][4:].isdigit()
                                 and int(row["id"][4:]) >= archived["index"]), len(messages))
                saved = {"id": f"saved-photo-{number}", "sender": "user", "text": "[语音]"}
                if photo:
                    saved.update(text="[照片]", hasPhoto=True)
                    if include_photos:
                        saved["photo"] = photo
                if isinstance(text, str) and text:
                    saved["text"] = text
                if type(archived.get("at")) is int:
                    saved["at"] = archived["at"]
                messages.insert(position, saved)
    # Some Host versions checkpoint only the current prompt on a failed turn.
    if session.status in ("failed", "running", "interrupted") and session.prompt:
        # Older Hosts persist the prompt but never append the text-only user row.
        # Only the next slot belongs to it. Never borrow a previous turn's image.
        key = f"msg-{len(payload.get('messages', []))}"
        photo = photo_content(photos.get(key)) if isinstance(photos, dict) else None
        pending = payload.get("family_failed_prompt")
        checkpoint = (isinstance(pending, dict) and pending.get("index") == len(payload.get("messages", []))
                      and pending.get("text") == session.prompt)
        if photo:
            messages.append({"id": "current-prompt", "sender": "user", "text": session.prompt,
                             "hasPhoto": True, **({"photo": photo} if include_photos else {})})
        elif (checkpoint or (isinstance(payload.get("family_voices"), dict) and key in payload["family_voices"])
              or not messages or messages[-1]["sender"] != "user" or messages[-1]["text"] != session.prompt):
            messages.append({"id": "current-prompt", "sender": "user", "text": session.prompt})
        if checkpoint and type(pending.get("at")) is int:
            messages[-1]["at"] = pending["at"]
    voices = payload.get("family_voices") or {}
    for message in messages:
        if message["sender"] != "user":
            continue
        key = message["id"]
        if key == "current-prompt":
            key = f"msg-{len(payload.get('messages', []))}"
            if isinstance(photos, dict) and (photo := photo_content(photos.get(key))):
                message["mediaID"] = hashlib.sha256(photo.encode()).hexdigest()
        if isinstance(voices, dict) and (voice := voice_content(voices.get(key))):
            message["hasVoice"] = True
            if include_photos:
                message["voice"] = voice
            if message["id"] == "current-prompt":
                message["mediaID"] = hashlib.sha256(voice.encode()).hexdigest()
    return messages


def family_overview(directory: Path, storage: SessionStorage) -> dict:
    now = time.time()
    members = []
    labels = {}
    pending = {}
    for code, record in read_tickets(directory).items():
        if record.get("reusable") or record.get("revoked_at"):
            continue
        address = record.get("address")
        if address and address not in labels:
            labels[address] = record["label"]
            members.append({"id": address, "label": record["label"], "paired": True})
        elif not address and ticket_available(record, now):
            # Only a presentation ID is needed. Never return the invite secret.
            name = record["label"].strip()
            pending[name] = hashlib.sha256(code.encode()).hexdigest()
    # Keep the paired address and the revocable invitation distinct, even in one row.
    for member in members:
        invitation = pending.pop(member["label"].strip(), None)
        if invitation:
            member["pendingID"] = invitation
    members.extend({"id": key, "label": name, "paired": False} for name, key in pending.items())
    conversations = []
    for session in storage.list():
        owner = session_owner(session)
        label = labels.get(owner)
        if label is None:
            continue
        messages = chat_messages(session)
        if messages:
            conversations.append({"id": session.session_id, "parent": owner, "label": label, "messages": messages})
    return {"members": members, "conversations": conversations}


def clear_family(directory, storage, child_messages, handoffs):
    # Do not remove the revocation check for phones already promoted to contacts.
    # Replace ticket secrets, names and addresses with deny-only fingerprints.
    with edit_tickets(directory) as tickets:
        for code, record in list(tickets.items()):
            if record.get("reusable") or code.startswith("revoked-"):
                continue
            if owner := record.get("address"):
                tickets[revoked_key(owner)] = {"revoked_at": time.time()}
            del tickets[code]

    # Use the same lock as SessionStorage.save/compact. Filter the full log,
    # including old checkpoints and expired turns, not just storage.list().
    removed = {key for key in read_tickets(directory) if key.startswith("revoked-")}
    path = storage.path
    with path.with_suffix(path.suffix + ".lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        if path.exists():
            temporary = None
            try:
                with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as out, path.open("rb") as src:
                    temporary = Path(out.name)
                    latest = {}
                    for line in src:
                        if not line.strip():
                            continue
                        row = json.loads(line)
                        owner = ((row.get("session") or {}).get("requester") or {}).get("address")
                        if owner and revoked_key(owner) in removed:
                            latest[row["session_id"]] = row.get("status")
                            continue
                        out.write(line)
                    if any(status in storage.UNFINISHED for status in latest.values()):
                        raise ValueError("Family turn is still running")
                    out.flush()
                    os.fsync(out.fileno())
                temporary.replace(path)
                epoch = path.with_suffix(path.suffix + ".sync-epoch")
                if epoch.exists():
                    update = epoch.with_suffix(".sync-epoch.pending")
                    update.write_text(uuid4().hex)
                    update.replace(epoch)
            finally:
                if temporary:
                    temporary.unlink(missing_ok=True)

    for database, tables in ((child_messages, ("messages",)), (handoffs, ("handoffs", "devices"))):
        with closing(database.connect()) as db, db:
            db.execute("PRAGMA secure_delete=ON")
            for table in tables:
                db.execute(f"DELETE FROM {table}")


def handler_for(directory: Path, address: str, token: str, storage: SessionStorage, child_name: str,
                parent_origin: str | None = None):
    mutations = threading.Lock()
    expected = f"Bearer {token}".encode()
    child_messages = ChildMessages(directory)
    handoffs = Handoffs(directory)

    class Handler(BaseHTTPRequestHandler):
        def respond(self, status: int, body: dict) -> None:
            data = json.dumps(body, ensure_ascii=False).encode()
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Cache-Control", "no-store")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def log_message(self, *_args) -> None:
            # Requests can concern private family data.
            return

        def authorized(self) -> bool:
            if hmac.compare_digest(self.headers.get("Authorization", "").encode(), expected):
                return True
            self.respond(401, {"error": "Unauthorized"})
            return False

        def do_GET(self) -> None:
            path = urlsplit(self.path)
            if path.path == "/family/child-messages":
                self.read_messages(path)
                return
            if not self.authorized():
                return
            if path.path in ("/family/photo", "/family/voice"):
                kind = path.path.rsplit("/", 1)[1]
                params = parse_qs(path.query)
                record = storage.get(params.get("session", [""])[0])
                if record and session_owner(record) in paired_addresses(directory):
                    requested = params.get("id", [None])[0]
                    revision = params.get("mediaID", [None])[0]
                    # A failed prompt can occupy the next slot without a messages row.
                    # Alias only that slot, never an earlier attachment.
                    next_slot = f"msg-{len((record.session or {}).get('messages', []))}"
                    for item in chat_messages(record, include_photos=True):
                        alias = item["id"] == "current-prompt" and requested == next_slot
                        if (item["id"] == requested or alias) and item.get(kind):
                            if revision and revision != item.get("mediaID"):
                                break
                            self.respond(200, {kind: item[kind]})
                            return
                self.respond(404, {"error": "Photo unavailable"})
                return
            if path.path == "/family/sent-messages":
                try:
                    params = parse_qs(path.query, strict_parsing=True)
                    parent, after = params["parent"][0], int(params["after"][0])
                    if not 0 <= after < 2**63:
                        raise ValueError
                except (ValueError, KeyError):
                    self.respond(400, {"error": "Invalid message cursor"})
                    return
                if parent not in paired_addresses(directory):
                    self.respond(404, {"error": "Unknown family member"})
                    return
                self.respond(200, {"messages": child_messages.list(parent, after)})
                return
            if self.path != "/family":
                self.respond(404, {"error": "Not found"})
                return
            overview = family_overview(directory, storage)
            child_messages.add_previews(overview["members"])
            paired = paired_addresses(directory)
            overview["handoffs"] = [item for item in handoffs.pending() if item["parent"] in paired]
            self.respond(200, overview)

        def verified_parent(self, proof, suffix=""):
            parent = self.headers.get("X-Whatcha-Parent", "")
            timestamp = self.headers.get("X-Whatcha-Time", "")
            signature = self.headers.get("X-Whatcha-Signature", "")
            try:
                if (not re.fullmatch(r"0x[0-9a-f]{64}", parent)
                        or not re.fullmatch(r"[0-9a-f]{128}", signature)
                        or not re.fullmatch(r"[0-9]{1,12}", timestamp)
                        or abs(time.time() - int(timestamp)) > 60):
                    raise ValueError
                signed = f"{proof}\n{address}\n{parent}\n{timestamp}{suffix}"
                VerifyKey(bytes.fromhex(parent[2:])).verify(signed.encode(), bytes.fromhex(signature))
            except (ValueError, KeyError, BadSignatureError):
                self.respond(401, {"error": "Invalid parent proof"})
                return
            if parent not in paired_addresses(directory):
                self.respond(403, {"revoked": address_revoked(directory, parent)})
                return
            return parent

        def read_messages(self, path) -> None:
            try:
                after = int(parse_qs(path.query, strict_parsing=True)["after"][0])
                if not 0 <= after < 2**63:
                    raise ValueError
            except (ValueError, KeyError):
                self.respond(401, {"error": "Invalid parent proof"})
                return
            parent = self.verified_parent("whatcha-child-messages-v1", f"\n{after}")
            if parent:
                self.respond(200, {"messages": child_messages.list(parent, after)})

        def disable_ai(self):
            parent = self.verified_parent("whatcha-no-ai-v1")
            if not parent:
                return
            with edit_tickets(directory) as tickets:
                for record in tickets.values():
                    if record.get("address") == parent and not record.get("revoked_at"):
                        record["no_ai"] = True
            self.respond(200, {"no_ai": True})

        def json_body(self, limit: int) -> dict:
            length = int(self.headers.get("Content-Length", "0"))
            if not 0 < length <= limit:
                raise ValueError
            body = json.loads(self.rfile.read(length))
            if not isinstance(body, dict):
                raise ValueError
            return body

        def do_POST(self) -> None:
            if self.path == "/family/no-ai":
                with mutations:
                    self.disable_ai()
                return
            if not self.authorized():
                return
            with mutations:
                self.mutate()

        def mutate(self):
            if self.path == "/family/delete-data":
                try:
                    if self.json_body(128) != {"confirm": "delete-family-data"}:
                        raise ValueError
                except ValueError:
                    self.respond(400, {"error": "Confirmation required"})
                    return
                try:
                    clear_family(directory, storage, child_messages, handoffs)
                except (OSError, sqlite3.Error, ValueError, AttributeError):
                    self.respond(500, {"error": "Deletion incomplete, retry"})
                    return
                self.respond(200, {"deleted": True})
                return
            if self.path == "/family/invitation":
                # Only an explicit admin request can retrieve a still-unused code.
                try:
                    identifier = self.json_body(256).get("id")
                except ValueError:
                    identifier = None
                for code, record in read_tickets(directory).items():
                    if (not record.get("address") and not record.get("reusable")
                            and ticket_available(record, time.time())
                            and hashlib.sha256(code.encode()).hexdigest() == identifier):
                        self.invitation(format_ticket(address, code), 200)
                        return
                self.respond(404, {"error": "Invitation unavailable"})
                return
            if self.path in ("/family/child-messages", "/family/child-media"):
                self.send_message()
                return
            if self.path == "/family/revoke":
                self.revoke()
                return
            if self.path == "/family/notifications":
                self.notifications()
                return
            if self.path == "/family/resolve-handoff":
                try:
                    item_id = self.json_body(1024).get("id")
                    if type(item_id) is not int or not 0 < item_id < 2**63:
                        raise ValueError
                except ValueError:
                    self.respond(400, {"error": "Invalid handoff"})
                    return
                self.respond(200 if handoffs.resolve(item_id) else 404, {"id": item_id})
                return
            if self.path != "/family/invitations":
                self.respond(404, {"error": "Not found"})
                return
            try:
                body = self.json_body(1024)
                label = body.get("label")
                no_ai = body.get("no_ai", False)
                if not isinstance(label, str) or not isinstance(no_ai, bool):
                    raise ValueError
                label = label.strip()
                if not 0 < len(label) <= 40 or not label.isprintable():
                    raise ValueError
            except (ValueError, UnicodeError):
                self.respond(400, {"error": "Invalid family label"})
                return
            invite = issue_ticket(directory, address, label, replace_pending=True, no_ai=no_ai)
            self.invitation(invite, 201)

        def invitation(self, invite, status):
            if parent_origin:
                invite = f"家庭消息：{parent_origin}\n{invite}"
            self.respond(status, {"invitation": f"孩子名字：{child_name}\n{invite}"})

        def notifications(self) -> None:
            try:
                body = self.json_body(1024)
                token, enabled = body.get("token"), body.get("enabled")
                if not isinstance(token, str) or not re.fullmatch(r"(?:[0-9a-f]{2}){16,256}", token):
                    raise ValueError
                if type(enabled) is not bool:
                    raise ValueError
            except ValueError:
                self.respond(400, {"error": "Invalid device registration"})
                return
            handoffs.device(token, enabled)
            self.respond(200, {"enabled": enabled})

        def revoke(self) -> None:
            try:
                identifier = self.json_body(1024).get("id")
                if not isinstance(identifier, str):
                    raise ValueError
            except ValueError:
                self.respond(400, {"error": "Invalid member"})
                return
            found = False
            with edit_tickets(directory) as tickets:
                for code, record in tickets.items():
                    if record.get("reusable"):
                        continue
                    member_id = record.get("address") or hashlib.sha256(code.encode()).hexdigest()
                    if member_id == identifier:
                        record["revoked_at"] = time.time()
                        found = True
            self.respond(200 if found else 404, {"id": identifier})

        def send_message(self) -> None:
            try:
                has_media = self.path == "/family/child-media"
                body = self.json_body(1_450_000 if has_media else 24576)
                media = checked_media(body.get("media")) if has_media else None
                parent, message_id, text = (body.get(field) for field in ("parent", "id", "text"))
                if not all(isinstance(value, str) for value in (parent, message_id, text)):
                    raise ValueError
                if str(UUID(message_id)) != message_id or not 0 < len(text.strip()) <= 2000:
                    raise ValueError
                text = text.strip()
                text.encode()
            except (ValueError, UnicodeError):
                self.respond(400, {"error": "Invalid message"})
                return
            if parent not in paired_addresses(directory):
                self.respond(404, {"error": "Unknown family member"})
                return
            if not child_messages.send(parent, message_id, text, media):
                self.respond(409, {"error": "Message ID already used"})
                return
            self.respond(200, {"id": message_id})

    return Handler


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--address", required=True, help="Public address of the family agent")
    parser.add_argument("--child-name", required=True, help="Name shared with invited family members")
    parser.add_argument("--cert", required=True)
    parser.add_argument("--key", required=True)
    parser.add_argument("--bind", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8443)
    parser.add_argument("--parent-origin", help="Public HTTPS origin included in new invitations")
    args = parser.parse_args()
    if not re.fullmatch(r"0x[0-9a-fA-F]{64}", args.address):
        parser.error("Provide the family agent's public 0x address")
    if args.parent_origin:
        origin = urlsplit(args.parent_origin)
        if (origin.scheme != "https" or not origin.hostname or origin.username is not None
                or origin.path not in ("", "/") or origin.query or origin.fragment):
            parser.error("Provide a public HTTPS origin without a path or credentials")
    token = os.environ.get("WHATCHA_FAMILY_ADMIN_TOKEN", "")
    if len(token) < 32 or not token.isascii() or not token.isalnum():
        parser.error("Set WHATCHA_FAMILY_ADMIN_TOKEN to at least 32 random alphanumeric characters")
    child_name = args.child_name.strip()
    if not 0 < len(child_name) <= 40 or not child_name.isprintable():
        parser.error("Child name must contain 1 to 40 printable characters")
    directory = Path(__file__).resolve().parent / ".co"
    storage = SessionStorage(directory / "session_results.jsonl")
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.load_cert_chain(args.cert, args.key)
    handler = handler_for(directory, args.address.lower(), token, storage, child_name, args.parent_origin)
    with ThreadingHTTPServer((args.bind, args.port), handler) as server:
        server.socket = context.wrap_socket(server.socket, server_side=True)
        server.serve_forever()


if __name__ == "__main__":
    main()
