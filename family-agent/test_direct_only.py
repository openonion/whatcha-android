"""Exercise the real Host turn and paired HTTP routes without a model or live identity."""
import json
import time
from http.client import HTTPConnection
from http.server import ThreadingHTTPServer
from threading import Thread
from unittest.mock import Mock
from uuid import uuid4

import pytest
from connectonion.network.host.session.storage import SessionStorage
from connectonion.network.host.session.turn import input_handler
from nacl.signing import SigningKey

import agent
from family_admin import handler_for
from ticket import edit_tickets


@pytest.mark.parametrize("family_wide", [True, False])
def test_direct_turns_and_child_reply(tmp_path, monkeypatch, family_wide):
    monkeypatch.setattr(agent, "HERE", tmp_path)
    monkeypatch.setenv("WHATCHA_NO_AI", "1" if family_wide else "0")
    model_path = Mock(return_value="model reply")
    monkeypatch.setattr(agent.Agent, "input", model_path)
    directory = tmp_path / ".co"
    host = "0x" + "33" * 32
    key = SigningKey.generate()
    parent = "0x" + key.verify_key.encode().hex()
    other = "0x" + "44" * 32
    with edit_tickets(directory) as tickets:
        tickets["one"] = {"label": "Mom", "address": parent}
        tickets["two"] = {"label": "Dad", "address": other}
    storage = SessionStorage(directory / "sessions.jsonl")
    handler = handler_for(directory, host, "admin", storage, "Child")
    with ThreadingHTTPServer(("127.0.0.1", 0), handler) as server:
        Thread(target=server.serve_forever, daemon=True).start()
        conn = HTTPConnection("127.0.0.1", server.server_port, timeout=5)

        def request(method, path, headers, body=None, status=200):
            conn.request(method, path, body, headers)
            response = conn.getresponse()
            data = json.load(response)
            assert response.status == status
            return data

        def signed(domain, suffix=""):
            now = str(int(time.time()))
            proof = f"{domain}\n{host}\n{parent}\n{now}{suffix}"
            return {"X-Whatcha-Parent": parent, "X-Whatcha-Time": now,
                    "X-Whatcha-Signature": key.sign(proof.encode()).signature.hex()}

        try:
            if not family_wide:
                request("POST", "/family/no-ai", signed("whatcha-child-messages-v1", "\n0"), status=401)
                assert not agent.direct_only(directory, parent)
                assert request("POST", "/family/no-ai", signed("whatcha-no-ai-v1")) == {"no_ai": True}

            def create():
                return object.__new__(agent.FamilyAgent)

            for text, images in [("Hello", None), ("Photo", ["data:image/jpeg;base64,/9j/"])]:
                result = input_handler(create, storage, text, 3600, session={"session_id": "chat"},
                                       requester={"address": parent}, images=images)
                assert result["status"] == "done" and result["result"] == ""
                assert result["session"]["messages"] == []
            admin = {"Authorization": "Bearer admin"}
            conversation, = request("GET", "/family", admin)["conversations"]
            assert conversation["parent"] == parent
            assert [row["text"] for row in conversation["messages"]] == ["Hello", "Photo"]
            assert conversation["messages"][1]["hasPhoto"]
            request("POST", "/family/child-messages", admin,
                    json.dumps({"id": str(uuid4()), "parent": parent, "text": "Hi!"}))
            reply, = request("GET", "/family/child-messages?after=0",
                             signed("whatcha-child-messages-v1", "\n0"))["messages"]
            assert reply["text"] == "Hi!"
            model_path.assert_not_called()
            second = create().input("Hi", session={"requester": {"address": other}})
            if family_wide:
                assert second == ""
                model_path.assert_not_called()
            else:
                assert second == "model reply"
                model_path.assert_called_once()
        finally:
            conn.close()
            server.shutdown()
