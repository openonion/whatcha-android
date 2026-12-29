import json
import time
from copy import deepcopy
from http.client import HTTPConnection
from http.server import ThreadingHTTPServer
from threading import Thread
from unittest.mock import Mock
from uuid import uuid4

from connectonion.network.host.session.storage import Session, SessionStorage
from nacl.signing import SigningKey

from family_admin import ChildMessages, family_overview, handler_for
from ticket import edit_tickets


def test_family_admin_requires_separate_token_and_only_returns_paired_sessions(tmp_path):
    storage = SessionStorage(tmp_path / "sessions.jsonl")
    for owner in ("paired-parent", "another-phone"):
        storage.save(Session(
            session_id=owner, status="complete", prompt="你在干嘛",
            session={
                "requester": {"address": owner},
                "messages": [
                    {"role": "system", "content": "hidden configuration"},
                    {"role": "user", "content": "你在干嘛"},
                    {"role": "assistant", "content": "在整理笔记"},
                ],
            },
        ))
    token = "synthetic-admin-token"
    handler = handler_for(tmp_path, "0x" + "33" * 32, token, storage, "小雨")
    with ThreadingHTTPServer(("127.0.0.1", 0), handler) as server:
        thread = Thread(target=server.serve_forever, daemon=True)
        thread.start()
        connection = HTTPConnection("127.0.0.1", server.server_port, timeout=5)
        try:
            connection.request("GET", "/family")
            response = connection.getresponse()
            assert response.status == 401
            response.read()
            headers = {"Authorization": f"Bearer {token}", "Content-Type": "application/json"}
            connection.request("POST", "/family/invitations", json.dumps({"label": "妈妈"}), headers)
            response = connection.getresponse()
            assert response.status == 201
            invitation = json.load(response)["invitation"]
            assert invitation.startswith("孩子名字：小雨\n")
            connection.request("GET", "/family", headers=headers)
            before = json.load(connection.getresponse())
            assert before["members"][0]["paired"] is False
            assert before["conversations"] == []
            with edit_tickets(tmp_path) as tickets:
                next(iter(tickets.values())).update(address="paired-parent", used_at=1)
            connection.request("GET", "/family", headers=headers)
            after = json.load(connection.getresponse())
            assert after["members"][0]["paired"] is True
            [conversation] = after["conversations"]
            assert conversation["id"] == "paired-parent"
            assert [message["text"] for message in conversation["messages"]] == ["你在干嘛", "在整理笔记"]
            assert all("at" not in message for message in conversation["messages"])
        finally:
            connection.close()
            server.shutdown()
            thread.join(timeout=5)


def test_family_overview_preserves_three_quick_turns_with_trace_timestamps(tmp_path):
    parent = "paired-parent"
    with edit_tickets(tmp_path) as tickets:
        tickets["accepted"] = {"address": parent, "label": "妈妈"}
    epoch = 1_700_000_000
    session = {
        "requester": {"address": parent},
        "messages": [{"role": "system", "content": "hidden configuration"}],
        "trace": [],
    }
    expected = []
    for turn in range(1, 4):
        prompt, reply = "Are you there?", f"Reply {turn}"
        start_ms = (turn - 1) * 250
        user_id = f"msg-{len(session['messages'])}"
        reply_id = f"response-{turn}"
        session["messages"].extend([
            {"role": "user", "content": prompt},
            {"role": "user", "content": "hidden reminder", "internal": True},
            {"role": "assistant", "content": reply, "id": reply_id},
        ])
        session["trace"].extend([
            {"type": "user_input", "turn": turn, "ts": epoch + start_ms / 1000, "content": prompt},
            {"type": "turn_result", "turn": turn, "ts": epoch + (start_ms + 125) / 1000},
        ])
        expected.extend([
            {"id": user_id, "sender": "user", "text": prompt, "at": epoch * 1000 + start_ms},
            {"id": reply_id, "sender": "agent", "text": reply, "at": epoch * 1000 + start_ms + 125},
        ])

    record = Session(session_id="thread", status="complete", prompt=prompt, session=session)
    storage = Mock(spec=SessionStorage)
    storage.list.return_value = [record]
    before = deepcopy(record.session)
    [conversation] = family_overview(tmp_path, storage)["conversations"]
    assert conversation["messages"] == expected

    assert record.session == before

    # A missing result must not borrow the timestamp from the following turn.
    del record.session["trace"][3]
    del expected[3]["at"]
    [conversation] = family_overview(tmp_path, storage)["conversations"]
    assert conversation["messages"] == expected

    record.session["messages"][1:1] = [
        {"role": "user", "content": "Old question"},
        {"role": "assistant", "content": "Old answer"},
    ]
    [conversation] = family_overview(tmp_path, storage)["conversations"]
    messages = conversation["messages"]
    assert all("at" not in message for message in messages[:2])
    assert [message.get("at") for message in messages[2:]] == [message.get("at") for message in expected]


def test_direct_messages_are_idempotent_persistent_and_visible_only_to_recipient(tmp_path):
    agent = "0x" + "33" * 32
    key, stranger = SigningKey.generate(), SigningKey.generate()
    parent = "0x" + key.verify_key.encode().hex()
    with edit_tickets(tmp_path) as tickets:
        tickets["accepted"] = {"address": parent}
    storage = SessionStorage(tmp_path / "sessions.jsonl")
    handler = handler_for(tmp_path, agent, "admin", storage, "小雨")
    with ThreadingHTTPServer(("127.0.0.1", 0), handler) as server:
        server_thread = Thread(target=server.serve_forever, daemon=True)
        server_thread.start()
        connection = HTTPConnection("127.0.0.1", server.server_port, timeout=5)

        def get_after(cursor, receiving_key=key, timestamp=None):
            address = "0x" + receiving_key.verify_key.encode().hex()
            timestamp = timestamp if timestamp is not None else int(time.time())
            proof = f"whatcha-child-messages-v1\n{agent}\n{address}\n{timestamp}\n{cursor}"
            headers = {
                "X-Whatcha-Parent": address, "X-Whatcha-Time": str(timestamp),
                "X-Whatcha-Signature": receiving_key.sign(proof.encode()).signature.hex(),
            }
            connection.request("GET", f"/family/child-messages?after={cursor}", headers=headers)
            response = connection.getresponse()
            return response.status, json.load(response)

        def send(text, media=None):
            endpoint = "/family/child-media" if media else "/family/child-messages"
            connection.request("POST", endpoint,
                               json.dumps({"id": message_id, "parent": parent, "text": text, "media": media}),
                               {"Authorization": "Bearer admin"})
            result = connection.getresponse()
            result.read()
            return result.status

        message_id = str(uuid4())
        try:
            assert send("我到了") == 200
            assert send("我到了") == 200
            assert send("更改过的内容") == 409
            status, page = get_after(0)
            assert status == 200
            message, = page["messages"]
            assert (message["id"], message["text"]) == (message_id, "我到了")
            assert get_after(message["sequence"]) == (200, {"messages": []})
            assert get_after(0, stranger)[0] == 403
            assert get_after(0, timestamp=1)[0] == 401
            assert ChildMessages(tmp_path).list(parent) == [message]
            photo = {"kind": "photo", "data": "/9j/"}
            voice = {"kind": "voice", "data": "AAAAAGZ0eXA=", "seconds": 3}
            message_id = str(uuid4())
            assert send("Photo", {"kind": "photo", "data": "bad"}) == 400
            assert send("Photo", photo) == send("Photo", photo) == 200
            assert send("Photo", voice) == 409
            message_id = str(uuid4())
            assert send("Voice", voice) == 200
            assert [row["media"] for row in get_after(message["sequence"])[1]["messages"]] == [photo, voice]
            assert get_after(0, stranger)[0] == 403
            connection.request("POST", "/family/revoke", json.dumps({"id": parent}),
                               {"Authorization": "Bearer admin"})
            revoked = connection.getresponse()
            assert revoked.status == 200
            revoked.read()
            assert get_after(0)[0] == 403
            assert send("撤销后") == 404
        finally:
            connection.close()
            server.shutdown()
            server_thread.join(timeout=5)


def test_reinvite_rotates_only_the_pending_secret(tmp_path):
    from ticket import issue_ticket, read_tickets, ticket_available

    with edit_tickets(tmp_path) as records:
        records["paired"] = {"address": "phone", "label": "Mom", "used_at": 1}
    address = "0x" + "11" * 32
    for label in ["Dad", "Mom", "Mom"]:
        issue_ticket(tmp_path, address, label, replace_pending=True)
    paired, dad, old, new = read_tickets(tmp_path).values()
    assert not paired.get("revoked_at")
    assert ticket_available(dad, time.time()) and ticket_available(new, time.time())
    assert not ticket_available(old, time.time())
    members = family_overview(tmp_path, Mock(**{"list.return_value": []}))["members"]
    assert len(members) == 2
    assert members[0]["id"] == "phone" and members[0]["paired"]
    assert len(members[0]["pendingID"]) == 64


def test_photo_stays_out_of_overview_and_requires_admin_and_pairing(tmp_path):
    import base64
    data = base64.b64encode(b"\xff\xd8\xffsynthetic").decode()
    with edit_tickets(tmp_path) as tickets:
        tickets["accepted"] = {"address": "phone", "label": "Mom"}
    storage = SessionStorage(tmp_path / "sessions.jsonl")
    storage.save(Session(session_id="chat", status="done", prompt="Look", session={
        "requester": {"address": "phone"}, "messages": [
            {"role": "user", "content": [{"type": "text", "text": "Look"},
                {"type": "image_url", "image_url": {"url": "data:image/jpeg;base64," + data}}]},
            {"role": "user", "internal": True, "content": "secret"},
        ]}))
    [chat] = family_overview(tmp_path, storage)["conversations"]
    assert chat["messages"] == [{"id": "msg-0", "sender": "user", "text": "Look", "hasPhoto": True}]
    handler = handler_for(tmp_path, "0x" + "33" * 32, "admin", storage, "Child")
    with ThreadingHTTPServer(("127.0.0.1", 0), handler) as server:
        Thread(target=server.serve_forever, daemon=True).start()
        try:
            def fetch(token):
                conn = HTTPConnection(*server.server_address, timeout=5)
                conn.request("GET", "/family/photo?session=chat&id=msg-0",
                             headers={"Authorization": "Bearer " + token})
                response = conn.getresponse()
                return response.status, json.load(response)
            assert fetch("wrong")[0] == 401
            assert fetch("admin") == (200, {"photo": data})
            with edit_tickets(tmp_path) as tickets:
                tickets["accepted"]["revoked_at"] = time.time()
            assert fetch("admin")[0] == 404
        finally:
            server.shutdown()


def test_failed_turn_keeps_parent_question():
    from family_admin import chat_messages
    record = Session(session_id="chat", status="failed", prompt="Home yet?", session={"messages": []})
    assert chat_messages(record)[0]["text"] == "Home yet?"


def test_failed_photo_is_readable_without_resending_it_to_model(monkeypatch):
    import pytest
    from agent import Agent, FamilyAgent
    from family_admin import chat_messages

    def fail(*args, **kwargs):
        raise RuntimeError("offline")

    monkeypatch.setattr(Agent, "input", fail)
    session = {"messages": []}
    with pytest.raises(RuntimeError):
        FamilyAgent.input(object.__new__(FamilyAgent), "[照片]", session=session,
                          images=["data:image/jpeg;base64,/9j/"])
    session["messages"].append({"role": "user", "content": "[照片]"})
    record = Session(session_id="chat", status="failed", prompt="[照片]", session=session)
    [message] = chat_messages(record, include_photos=True)
    assert message["photo"] == "/9j/"


def test_agent_exposes_only_the_credit_error_code(monkeypatch):
    import pytest
    from agent import Agent, FamilyAgent
    from connectonion.network.host.session.mode import ModeTransactionError

    def fail(*args, **kwargs):
        raise error

    monkeypatch.setattr(Agent, "input", fail)
    agent = object.__new__(FamilyAgent)
    error = RuntimeError("sensitive provider response")
    error.status_code = 402
    with pytest.raises(ModeTransactionError) as exc:
        agent.input("Hello")
    assert (exc.value.code, exc.value.message) == (402, "Insufficient credits")
    error.status_code = 500
    with pytest.raises(RuntimeError):
        agent.input("Hello")


def test_preview_is_latest_direct_message_per_paired_address(tmp_path):
    store = ChildMessages(tmp_path)
    for index in range(101):
        store.send("mom", str(uuid4()), str(index))
    store.send("dad", str(uuid4()), "Other phone")
    members = [{"id": "mom", "paired": True}, {"id": "dad", "paired": False},
               {"id": "new", "paired": True}]
    store.add_previews(members)
    assert members[0]["lastDirect"]["text"] == "100"
    assert members[0]["lastDirect"]["at"] > 0
    assert all("lastDirect" not in member for member in members[1:])


def test_prompt_only_photo_reaches_paired_child_after_failed_turn(tmp_path, monkeypatch):
    import pytest
    from agent import Agent, FamilyAgent
    from family_admin import chat_messages

    def fail(*args, **kwargs):
        raise RuntimeError("offline")

    monkeypatch.setattr(Agent, "input", fail)
    session = {"messages": [{"role": "system", "content": "hidden"} for _ in range(5)], "requester": {"address": "phone"}}
    with pytest.raises(RuntimeError):
        FamilyAgent.input(object.__new__(FamilyAgent), "[照片]", session=session,
                          images=["data:image/jpeg;base64,/9j/"])
    with edit_tickets(tmp_path) as tickets:
        tickets["accepted"] = {"address": "phone", "label": "Mom"}
    storage = SessionStorage(tmp_path / "sessions.jsonl")
    storage.save(Session(session_id="chat", status="failed", prompt="[照片]", session=session))
    handler = handler_for(tmp_path, "0x" + "33" * 32, "admin", storage, "Child")
    with ThreadingHTTPServer(("127.0.0.1", 0), handler) as server:
        Thread(target=server.serve_forever, daemon=True).start()
        try:
            def fetch(path):
                conn = HTTPConnection(*server.server_address, timeout=5)
                conn.request("GET", path, headers={"Authorization": "Bearer admin"})
                response = conn.getresponse()
                return response.status, json.load(response)
            status, body = fetch("/family")
            assert status == 200
            [photo] = body["conversations"][0]["messages"]
            assert photo["id"] == "current-prompt" and photo["hasPhoto"] and "photo" not in photo
            assert fetch("/family/photo?session=chat&id=current-prompt") == (200, {"photo": "/9j/"})
            assert fetch("/family/photo?session=chat&id=msg-5") == (200, {"photo": "/9j/"})
            assert fetch("/family/photo?session=chat&id=msg-4")[0] == 404
            assert fetch("/family/photo?session=chat&id=current-prompt&mediaID=stale")[0] == 404
            assert fetch("/family/photo?session=chat&id=current-prompt&mediaID=" + photo["mediaID"])[0] == 200
            with pytest.raises(RuntimeError):
                FamilyAgent.input(object.__new__(FamilyAgent), "[照片]", session=session,
                                  images=["data:image/jpeg;base64,/9j/AQ=="])
            record = Session(session_id="chat", status="failed", prompt="[照片]", session=session)
            assert [m["photo"] for m in chat_messages(record, include_photos=True)] == ["/9j/", "/9j/AQ=="]
        finally:
            server.shutdown()

def test_failed_voice_is_available_without_embedding_in_overview(monkeypatch):
    import pytest
    from agent import Agent, FamilyAgent
    from family_admin import chat_messages

    monkeypatch.setattr(Agent, "input", Mock(side_effect=RuntimeError("offline")))
    session = {"messages": [], "requester": {"address": "phone"}}
    with pytest.raises(RuntimeError):
        FamilyAgent.input(object.__new__(FamilyAgent), "[语音 3秒]", session=session,
                          files=[{"name": "voice.m4a", "data": "data:audio/mp4;base64,AAAAAGZ0eXA="}])
    record = Session(session_id="chat", status="failed", prompt="[语音 3秒]", session=session)
    [item] = chat_messages(record)
    assert item["hasVoice"] and "voice" not in item
    assert chat_messages(record, include_photos=True)[0]["voice"] == "AAAAAGZ0eXA="
    session["messages"].append({"role": "user", "content": "[语音 3秒]"})
    assert chat_messages(record)[0]["hasVoice"]


def test_real_host_keeps_failed_turn_photo(tmp_path, monkeypatch):
    import pytest
    from agent import Agent, FamilyAgent
    from connectonion.network.host.session.turn import input_handler
    from family_admin import chat_messages

    monkeypatch.setattr(Agent, "input", Mock(side_effect=RuntimeError("offline")))
    storage = SessionStorage(tmp_path / "sessions.jsonl")
    with pytest.raises(RuntimeError, match="offline"):
        input_handler(lambda: object.__new__(FamilyAgent), storage, "[照片]", 3600,
                      session={"session_id": "chat"}, requester={"address": "phone"},
                      images=["data:image/jpeg;base64,/9j/"])
    record = storage.get("chat")
    assert record.status == "failed"
    [row] = chat_messages(record, include_photos=True)
    assert row["hasPhoto"] and row["photo"] == "/9j/"


def test_child_controls_reopen_only_pending_then_delete_family(tmp_path):
    from handoffs import Handoffs
    from ticket import address_revoked, read_tickets

    storage = SessionStorage(tmp_path / "sessions.jsonl")
    token = "test-token"
    handler = handler_for(tmp_path, "0x" + "33" * 32, token, storage, "小雨", "https://test.invalid")
    with ThreadingHTTPServer(("127.0.0.1", 0), handler) as server:
        thread = Thread(target=server.serve_forever, daemon=True)
        thread.start()

        def call(path="", data=None, status=200, secret=token):
            conn = HTTPConnection("127.0.0.1", server.server_port, timeout=5)
            try:
                conn.request("POST" if data is not None else "GET", "/family" + path,
                             json.dumps(data) if data is not None else None,
                             {"Authorization": f"Bearer {secret}", "Content-Type": "application/json"})
                response = conn.getresponse()
                assert response.status == status
                return json.load(response)
            finally:
                conn.close()

        try:
            first = call("/invitations", {"label": "Mom"}, 201)
            pending = call()["members"][0]["id"]
            call("/invitations", {"label": "Dad"}, 201)
            call("/revoke", {"id": call()["members"][1]["id"]})
            call("/invitation", {"id": pending}, 401, "other")
            assert call("/invitation", {"id": pending}) == first
            assert "#WC1." not in json.dumps(call())
            with edit_tickets(tmp_path) as tickets:
                next(iter(tickets.values())).update(address="parent", used_at=1)
            call("/invitation", {"id": pending}, 404)
            call("/invitations", {"label": "Mom"}, 201)
            replacement = call()["members"][0]["pendingID"]
            assert call("/invitation", {"id": replacement}) != first
            for owner in ("parent", "other", "parent"):
                storage.save(Session(session_id=owner, status="complete", prompt=owner,
                                     session={"requester": {"address": owner}}))
            replies = ChildMessages(tmp_path)
            replies.send("parent", str(uuid4()), "secret")
            inbox = Handoffs(tmp_path)
            inbox.add("parent", "private")
            inbox.device("a" * 64, True)
            confirm = {"confirm": "delete-family-data"}
            call("/delete-data", confirm, 401, "bad")
            call("/delete-data", {}, 400)
            assert replies.list("parent") and inbox.pending()
            assert call("/delete-data", confirm) == {"deleted": True}
            assert call("/delete-data", confirm) == {"deleted": True}
            assert not call()["members"]
            assert not replies.list("parent") and not inbox.pending()
            with inbox.connect() as db:
                assert not db.execute("SELECT * FROM devices").fetchall()
            assert address_revoked(tmp_path, "parent")
            assert "parent" not in storage.path.read_text()
            assert storage.get("other")
            assert "Mom" not in json.dumps(read_tickets(tmp_path))
            call("/invitation", {"id": replacement}, 404)
            call("/invitations", {"label": "Mom"}, 201)
            assert len(call()["members"]) == 1
        finally:
            server.shutdown()
            thread.join(timeout=5)


def test_offline_history_survives_repeated_empty_host_checkpoints(tmp_path, monkeypatch):
    import pytest
    from agent import Agent, FamilyAgent
    from connectonion.network.host.session import turn
    from family_admin import chat_messages

    monkeypatch.setattr(Agent, "input", Mock(side_effect=RuntimeError("offline")))
    storage = SessionStorage(tmp_path / "sessions.jsonl")

    def send(prompt, images=None):
        with pytest.raises(RuntimeError, match="offline"):
            turn.input_handler(lambda: object.__new__(FamilyAgent), storage, prompt, 3600,
                               session={"session_id": "chat"}, requester={"address": "phone"},
                               images=images)
        return storage.get("chat")

    # Older Hosts checkpoint only Session.prompt. The phone supplies just the id.
    with monkeypatch.context() as old:
        old.setattr(turn, "_keep_message", lambda *_: None, raising=False)
        send("Home?")
        send("Home?")
        record = send("[Photo]", ["data:image/jpeg;base64,/9j/"])
        assert record.session["messages"] == []
        rows = chat_messages(record, include_photos=True)
        assert [m["text"] for m in rows] == ["Home?", "Home?", "[Photo]"]
        assert rows[-1]["id"] == "current-prompt" and rows[-1]["hasPhoto"]
        assert rows[-1]["photo"] == "/9j/"
    # Upgrading to a Host which writes user rows must not duplicate the turn.
    send("Dinner?")
    rows = chat_messages(send("When?"), include_photos=True)
    assert [m["text"] for m in rows] == ["Home?", "Home?", "[Photo]", "Dinner?", "When?"]
    assert len({m["id"] for m in rows}) == 5
    assert [m.get("photo") for m in rows] == [None, None, "/9j/", None, None]
