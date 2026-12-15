"""Regression coverage for per-turn client delivery decisions."""
import contextlib
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from gateway.config import Platform
from gateway.display_config import client_input_delivery_allowed
from gateway.run import GatewayRunner
from gateway import session_ingress
from tests.gateway.test_run_progress_topics import _run_with_agent


class _Agent:
    def __init__(self, **kwargs):
        self.tools = []

    def run_conversation(self, message, conversation_history=None, task_id=None, **kwargs):
        return {"final_response": "answer " + message, "messages": [], "api_calls": 1}


@pytest.mark.asyncio
@pytest.mark.parametrize("client", [True, False])
async def test_queued_terminal_owns_delivery_decision(monkeypatch, tmp_path, client):
    monkeypatch.setattr("gateway.session_display.admission_submission", lambda event: {"submission_id": "x"} if client and event.message_id == "queued-1" else {})
    monkeypatch.setattr(GatewayRunner, "_client_delivery_for_turn", AsyncMock(return_value=not client))
    adapter, result = await _run_with_agent(monkeypatch, tmp_path, _Agent, session_id="queued-private", pending_text="followup")
    assert result["queued_terminal_client_submission"] is client
    assert result["queued_terminal_client_delivery_allowed"] is (not client)
    assert result["final_response"].endswith("followup")
    assert any("answer hello" in item["content"] for item in adapter.sent)


@pytest.mark.asyncio
async def test_private_opener_does_not_suppress_queued_chat(monkeypatch, tmp_path):
    original = GatewayRunner._run_agent

    async def run_with_private_opener(self, *args, **kwargs):
        if kwargs.get("_interrupt_depth", 0) == 0:
            kwargs.update(client_submission=True, client_delivery_allowed=False)
        return await original(self, *args, **kwargs)

    monkeypatch.setattr(GatewayRunner, "_run_agent", run_with_private_opener)
    adapter, result = await _run_with_agent(monkeypatch, tmp_path, _Agent, session_id="private-open", pending_text="followup")
    assert not adapter.sent
    assert result["queued_terminal_client_submission"] is False
    assert result["queued_terminal_client_delivery_allowed"] is True
    assert result["final_response"].endswith("followup")


@pytest.mark.asyncio
async def test_decision_resolved_in_routed_scope_and_carried(monkeypatch):
    from contextvars import ContextVar
    active = ContextVar("profile", default="ambient")
    seen = []

    @contextlib.contextmanager
    def scope(source):
        token = active.set("routed")
        try:
            yield
        finally:
            active.reset(token)

    def resolve(source):
        seen.append(active.get())
        return False

    monkeypatch.setattr("gateway.display_config.client_input_delivery_allowed", resolve)
    runner = SimpleNamespace(_profile_scope_for_source=scope)
    source = SimpleNamespace(platform=Platform.DISCORD)
    allowed = await GatewayRunner._client_delivery_for_turn(runner, source, True)
    assert allowed is False and seen == ["routed"]
    event = SimpleNamespace(_hermes_client_submission=True, _hermes_client_delivery_allowed=allowed,
                            voice_reply_consumed=False, voice_text_mirror=False)
    adopter = SimpleNamespace(voice_reply_consumed=False)
    session_ingress._hand_back_delivery_choice(event, adopter)
    assert adopter._hermes_client_delivery_allowed is False
    adapter = SimpleNamespace(_unwrap_ephemeral=lambda text: (text, 0))
    assert await session_ingress.deliver_response(adapter, adopter, "s", "secret") is True
    assert seen == ["routed"]


def test_unreadable_configuration_fails_closed(monkeypatch):
    def broken(*args, **kwargs):
        raise OSError("unreadable config")
    monkeypatch.setattr("hermes_cli.config_effective.load_user_config_effective", broken)
    assert client_input_delivery_allowed(SimpleNamespace(platform=Platform.DISCORD)) is False
    assert client_input_delivery_allowed(SimpleNamespace(platform=Platform.LOCAL)) is True


@pytest.mark.asyncio
@pytest.mark.parametrize("client,allowed,expected", [(True, False, None), (False, True, "normal")])
async def test_terminal_completion_uses_current_turn_policy(client, allowed, expected):
    event = SimpleNamespace(_hermes_client_submission=client, _hermes_client_delivery_allowed=allowed)
    if client:
        runner = SimpleNamespace()
        result = await GatewayRunner._hmwa_deliver_turn_response(runner, event, None, None, None, None, {}, [], "secret", None, False)
        assert result is expected
    else:
        # A normal queued turn must clear the opener's suppression when handed to the adapter.
        adopter = SimpleNamespace(_hermes_client_submission=True, _hermes_client_delivery_allowed=False, voice_reply_consumed=False)
        event.voice_reply_consumed = False
        session_ingress._hand_back_delivery_choice(event, adopter)
        assert adopter._hermes_client_submission is False
        assert adopter._hermes_client_delivery_allowed is True
