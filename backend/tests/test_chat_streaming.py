"""Behaviour of replies: system prompt, regeneration and model tracking. Only Gemini is faked."""
import json
from pathlib import Path
from unittest.mock import patch

import pytest

from app.core.config import settings
from app.core.uploads import UPLOAD_DIR
from app.models.message import Message

PNG = b"\x89PNG\r\n\x1a\n" + b"\x00" * 32
USAGE = {"prompt_tokens": 1, "completion_tokens": 2, "total_tokens": 3}


@pytest.fixture
def auth(user_token):
    return {"Authorization": f"Bearer {user_token}"}


@pytest.fixture
def conv_id(client, auth):
    agent = client.post("/agents", json={"name": "A", "instruction_template": "AGENT RULES"}, headers=auth).json()
    return client.post("/conversations", json={"agent_id": agent["id"]}, headers=auth).json()["id"]


@pytest.fixture
def stream(client, auth, conv_id):
    """Send a streamed message; returns (SSE events, what Gemini was called with)."""
    def _stream(content, reply="reply", fail=False, **body):
        call = {}

        async def fake_gemini(instruction, history, user_message, model_name=None):
            call.update(instruction=instruction, history=history, user_message=user_message, model_name=model_name)
            yield reply
            if fail:
                raise RuntimeError("gemini down")
            yield {"token_usage": USAGE}

        with patch("app.api.v1.chats.stream_gemini_response", fake_gemini):
            resp = client.post(f"/conversations/{conv_id}/messages/stream",
                               json={"content": content, **body}, headers=auth)
        events = [json.loads(line[6:]) for line in resp.text.splitlines() if line.startswith("data: ")]
        return resp, events, call
    return _stream


@pytest.fixture
def thread(client, auth, conv_id):
    def _thread():
        messages = client.get(f"/conversations/{conv_id}/messages", headers=auth).json()
        return [(m["role"], m["content"]) for m in messages]
    return _thread


# ── Global system prompt ──────────────────────────────────────────────────────

def test_stream_uses_the_users_system_prompt(client, auth, stream):
    client.put("/auth/me", json={"system_prompt": "Answer in French"}, headers=auth)
    _, _, call = stream("hello")
    assert "AGENT RULES" in call["instruction"]
    assert "Answer in French" in call["instruction"]


def _send_image(client, auth, conv_id, **data):
    with patch("app.services.chat_service.get_gemini_vision_response", return_value=("a cat", USAGE)) as gemini:
        resp = client.post(f"/conversations/{conv_id}/messages/image", data=data,
                           files={"image": ("a.png", PNG, "image/png")}, headers=auth)
    if resp.status_code == 201:
        (UPLOAD_DIR / Path(resp.json()["user_message"]["image_url"]).name).unlink()
    return resp, gemini


def test_image_message_uses_the_users_system_prompt(client, auth, conv_id):
    client.put("/auth/me", json={"system_prompt": "Answer in French"}, headers=auth)
    _, gemini = _send_image(client, auth, conv_id)
    assert "Answer in French" in gemini.call_args.kwargs["instruction"]


# ── Regenerate ────────────────────────────────────────────────────────────────

def test_regenerate_replaces_the_reply_without_repeating_the_question(stream, thread):
    stream("first", reply="one")
    stream("second", reply="two")
    _, events, call = stream("second", reply="better two", regenerate=True)
    assert events[-1]["done"] is True
    assert thread() == [("user", "first"), ("model", "one"), ("user", "second"), ("model", "better two")]
    assert call["user_message"] == "second"
    assert [h["parts"][0] for h in call["history"]] == ["first", "one"]


def test_failed_regenerate_keeps_the_old_reply(stream, thread):
    stream("hi", reply="good answer")
    _, events, _ = stream("hi", reply="partial", fail=True, regenerate=True)
    assert "error" in events[-1]
    assert thread() == [("user", "hi"), ("model", "good answer")]


def test_regenerate_after_a_stopped_reply(stream, thread, conv_id, db_session):
    # Stopping a reply leaves a saved question without an answer
    db_session.add(Message(conversation_id=conv_id, role="user", content="hi"))
    db_session.commit()
    stream("hi", reply="answer", regenerate=True)
    assert thread() == [("user", "hi"), ("model", "answer")]


def test_regenerate_needs_an_existing_message(stream):
    resp, _, _ = stream("hi", regenerate=True)
    assert resp.status_code == 400


def test_sending_the_same_text_twice_is_still_two_messages(stream, thread):
    stream("hi", reply="a")
    stream("hi", reply="b")
    assert thread() == [("user", "hi"), ("model", "a"), ("user", "hi"), ("model", "b")]


def test_regenerate_sends_the_image_again(client, auth, conv_id, stream):
    with patch("app.services.chat_service.get_gemini_vision_response", return_value=("a cat", USAGE)):
        sent = client.post(f"/conversations/{conv_id}/messages/image", data={"content": "what is it?"},
                           files={"image": ("a.png", PNG, "image/png")}, headers=auth).json()["user_message"]
    try:
        _, _, call = stream("what is it?", regenerate=True)
    finally:
        (UPLOAD_DIR / Path(sent["image_url"]).name).unlink()
    assert call["user_message"] == ["what is it?", {"mime_type": "image/png", "data": PNG}]


def test_regenerate_reports_a_missing_image(client, auth, conv_id, stream, thread):
    _send_image(client, auth, conv_id)  # removes the stored file
    before = thread()
    resp, _, _ = stream("x", regenerate=True)
    assert resp.status_code == 400
    assert thread() == before


# ── Failed sends ──────────────────────────────────────────────────────────────

def test_failed_stream_does_not_save_the_question(stream, thread):
    stream("hi", fail=True)
    assert thread() == []
    stream("hi", reply="answer")
    assert thread() == [("user", "hi"), ("model", "answer")]


def test_failed_message_does_not_save_the_question(client, auth, conv_id, thread):
    with patch("app.services.chat_service.get_gemini_response", side_effect=RuntimeError("down")):
        resp = client.post(f"/conversations/{conv_id}/messages", json={"content": "hi"}, headers=auth)
    assert resp.status_code == 502
    assert thread() == []


def test_failed_image_message_saves_neither_question_nor_file(client, auth, conv_id, thread):
    before = set(UPLOAD_DIR.iterdir())
    with patch("app.services.chat_service.get_gemini_vision_response", side_effect=RuntimeError("down")):
        resp = client.post(f"/conversations/{conv_id}/messages/image",
                           files={"image": ("a.png", PNG, "image/png")}, headers=auth)
    leftovers = set(UPLOAD_DIR.iterdir()) - before
    for path in leftovers:
        path.unlink()
    assert resp.status_code == 502
    assert thread() == []
    assert leftovers == set()


# ── Model tracking ────────────────────────────────────────────────────────────

def _reply_model(db_session):
    return db_session.query(Message).filter(Message.role == "model").one().model_name


def test_stream_records_the_chosen_model(stream, db_session):
    stream("hi", model_name="gemini-2.5-pro")
    assert _reply_model(db_session) == "gemini-2.5-pro"


def test_stream_records_the_default_model(stream, db_session):
    stream("hi")
    assert _reply_model(db_session) == settings.gemini_model


def test_non_streamed_message_records_the_model(client, auth, conv_id, db_session):
    with patch("app.services.chat_service.get_gemini_response", return_value=("ok", USAGE)):
        client.post(f"/conversations/{conv_id}/messages",
                    json={"content": "hi", "model_name": "gemini-2.5-pro"}, headers=auth)
    assert _reply_model(db_session) == "gemini-2.5-pro"


def test_image_message_uses_and_records_the_chosen_model(client, auth, conv_id, db_session):
    _, gemini = _send_image(client, auth, conv_id, model_name="gemini-2.5-pro")
    assert gemini.call_args.kwargs["model_name"] == "gemini-2.5-pro"
    assert _reply_model(db_session) == "gemini-2.5-pro"


def test_overlong_model_name_is_rejected(stream):
    resp, _, _ = stream("hi", model_name="x" * 51)  # the column holds 50
    assert resp.status_code == 422
