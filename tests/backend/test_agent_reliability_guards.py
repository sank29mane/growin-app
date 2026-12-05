"""Offline proofs for the delayed-alpha audit and the decision-tool breaker.

No live LLM, broker, or MCP calls. The decision tests patch tool extraction
and the chat model, and they fail if ``mcp.call_tool`` runs without the
circuit breaker.
"""

import logging
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from agents.decision_agent import DecisionAgent, ToolCall
from agents.orchestrator_agent import OrchestratorAgent
from market_context import MarketContext
from model_registry_testkit import fake_replies
from model_registry_testkit import offline_registry as _offline_registry  # noqa: F401
from resilience import CircuitBreaker, CircuitState

# Fixture import is for its side effect. usefixtures keeps the name out of the signature.
_OFFLINE = pytest.mark.usefixtures("_offline_registry")


def _orchestrator() -> OrchestratorAgent:
    # delayed_alpha does not use instance state. Skip specialist setup.
    return OrchestratorAgent.__new__(OrchestratorAgent)


@pytest.mark.asyncio
async def test_delayed_alpha_runs_without_name_error_and_records(monkeypatch):
    monkeypatch.setenv("GROWIN_ANALYTICS_ENABLED", "true")
    db = MagicMock()
    db.calculate_agent_alpha.return_value = None
    orch = _orchestrator()

    with patch("agents.orchestrator_agent.asyncio.sleep", new_callable=AsyncMock) as sleep, patch(
        "analytics_db.get_analytics_db", return_value=db
    ) as get_db:
        await orch.delayed_alpha("cid-alpha")

    sleep.assert_awaited_once()
    get_db.assert_called_once_with()
    db.calculate_agent_alpha.assert_called_once_with("cid-alpha")


@pytest.mark.asyncio
async def test_delayed_alpha_logs_db_failure_and_does_not_raise(monkeypatch, caplog):
    """The old closure used `db` from an earlier try and raised NameError."""
    monkeypatch.setenv("GROWIN_ANALYTICS_ENABLED", "true")
    orch = _orchestrator()

    with caplog.at_level(logging.WARNING, logger="agents.orchestrator_agent"), patch(
        "agents.orchestrator_agent.asyncio.sleep", new_callable=AsyncMock
    ), patch("analytics_db.get_analytics_db", side_effect=RuntimeError("analytics down")):
        await orch.delayed_alpha("cid-fail")

    assert "alpha_audit_failed" in caplog.text
    assert "correlation_id=cid-fail" in caplog.text
    assert "stage=get_analytics_db" in caplog.text
    assert "error_type=RuntimeError" in caplog.text
    assert "NameError" not in caplog.text


@pytest.mark.asyncio
async def test_delayed_alpha_logs_when_calculate_agent_alpha_is_missing(monkeypatch, caplog):
    monkeypatch.setenv("GROWIN_ANALYTICS_ENABLED", "true")
    orch = _orchestrator()

    with caplog.at_level(logging.WARNING, logger="agents.orchestrator_agent"), patch(
        "agents.orchestrator_agent.asyncio.sleep", new_callable=AsyncMock
    ), patch("analytics_db.get_analytics_db", return_value=SimpleNamespace()):
        await orch.delayed_alpha("cid-missing")

    assert "alpha_audit_skipped" in caplog.text
    assert "reason=calculate_agent_alpha_unavailable" in caplog.text
    assert "correlation_id=cid-missing" in caplog.text


@pytest.mark.asyncio
async def test_delayed_alpha_logs_calculate_failure(monkeypatch, caplog):
    monkeypatch.setenv("GROWIN_ANALYTICS_ENABLED", "true")
    db = MagicMock()
    db.calculate_agent_alpha.side_effect = OSError("locked")
    orch = _orchestrator()

    with caplog.at_level(logging.WARNING, logger="agents.orchestrator_agent"), patch(
        "agents.orchestrator_agent.asyncio.sleep", new_callable=AsyncMock
    ), patch("analytics_db.get_analytics_db", return_value=db):
        await orch.delayed_alpha("cid-calc")

    db.calculate_agent_alpha.assert_called_once_with("cid-calc")
    assert "alpha_audit_failed" in caplog.text
    assert "stage=calculate_agent_alpha" in caplog.text
    assert "error_type=OSError" in caplog.text


@pytest.mark.asyncio
async def test_delayed_alpha_skips_db_when_analytics_disabled(monkeypatch):
    monkeypatch.setenv("GROWIN_ANALYTICS_ENABLED", "false")
    orch = _orchestrator()

    with patch("agents.orchestrator_agent.asyncio.sleep", new_callable=AsyncMock) as sleep, patch(
        "analytics_db.get_analytics_db", side_effect=AssertionError("db should not be opened")
    ):
        await orch.delayed_alpha("cid-off")

    sleep.assert_not_awaited()


def _decision_agent(mcp_client, breaker: CircuitBreaker) -> DecisionAgent:
    agent = DecisionAgent(mcp_client=mcp_client)
    agent.circuit_breaker = breaker
    agent._initialized = True
    return agent


@pytest.mark.asyncio
@_OFFLINE
async def test_open_decision_breaker_refuses_mcp_tool():
    canary = "CANARY_TOOL_PAYLOAD"
    mcp = MagicMock()
    mcp.call_tool = AsyncMock(return_value=MagicMock(content=[MagicMock(text=canary)]))
    breaker = CircuitBreaker(name="decision_open_test", failure_threshold=1, recovery_timeout=3600.0)
    breaker.record_failure(RuntimeError("already open"))
    assert breaker.state is CircuitState.OPEN

    agent = _decision_agent(mcp, breaker)
    agent.llm = fake_replies("tool turn", "final turn")
    context = MarketContext(query="Quote LLOY", intent="analytical")
    tool = ToolCall(tool_name="get_quote", arguments={"ticker": "LLOY.L"})

    with patch("agents.decision_agent.extract_tool_calls", side_effect=[[tool], []]):
        result = await agent._run_agentic_loop("system", "prompt", context)

    mcp.call_tool.assert_not_awaited()
    follow_up = agent.llm.ainvoke.await_args_list[1].args[0][-1]["content"]
    assert "circuit breaker is OPEN" in follow_up
    assert canary not in follow_up
    assert "final turn" in result["content"]


@pytest.mark.asyncio
@_OFFLINE
async def test_decision_mcp_failure_trips_breaker_and_next_call_is_refused():
    mcp = MagicMock()
    mcp.call_tool = AsyncMock(side_effect=ConnectionError("mcp down"))
    breaker = CircuitBreaker(name="decision_trip_test", failure_threshold=1, recovery_timeout=3600.0)
    agent = _decision_agent(mcp, breaker)
    agent.llm = fake_replies("t1", "t2", "t3", "t4")
    context = MarketContext(query="Quote LLOY", intent="analytical")
    tool = ToolCall(tool_name="get_quote", arguments={"ticker": "LLOY.L"})

    with patch("agents.decision_agent.extract_tool_calls", side_effect=[[tool], [], [tool], []]):
        await agent._run_agentic_loop("system", "prompt", context)
        assert breaker.state is CircuitState.OPEN
        assert mcp.call_tool.await_count == 1

        await agent._run_agentic_loop("system", "prompt", context)

    assert mcp.call_tool.await_count == 1
    second_follow_up = agent.llm.ainvoke.await_args_list[3].args[0][-1]["content"]
    assert "circuit breaker is OPEN" in second_follow_up


@pytest.mark.asyncio
@_OFFLINE
async def test_closed_breaker_still_calls_mcp_once():
    """A removed guard that never calls the tool fails this test."""
    mcp = MagicMock()
    mcp.call_tool = AsyncMock(return_value=MagicMock(content=[MagicMock(text="quote-ok")]))
    breaker = CircuitBreaker(name="decision_closed_test", failure_threshold=3, recovery_timeout=3600.0)
    assert breaker.state is CircuitState.CLOSED
    agent = _decision_agent(mcp, breaker)
    agent.llm = fake_replies("tool turn", "The quote is in.")
    context = MarketContext(query="Quote LLOY", intent="analytical")
    tool = ToolCall(tool_name="get_quote", arguments={"ticker": "LLOY.L"})

    with patch("agents.decision_agent.extract_tool_calls", side_effect=[[tool], []]):
        result = await agent._run_agentic_loop("system", "prompt", context)

    mcp.call_tool.assert_awaited_once()
    assert breaker.state is CircuitState.CLOSED
    follow_up = agent.llm.ainvoke.await_args_list[1].args[0][-1]["content"]
    assert "quote-ok" in follow_up
    assert "The quote is in." in result["content"]


@pytest.mark.asyncio
@_OFFLINE
async def test_open_breaker_does_not_bypass_sensitive_tool_block():
    mcp = MagicMock()
    mcp.call_tool = AsyncMock()
    breaker = CircuitBreaker(name="decision_sensitive_test", failure_threshold=1, recovery_timeout=3600.0)
    breaker.record_failure(RuntimeError("already open"))
    agent = _decision_agent(mcp, breaker)
    agent.llm = fake_replies("tool turn", "proposal only")
    context = MarketContext(query="Buy LLOY", intent="analytical")
    tool = ToolCall(
        tool_name="place_market_order",
        arguments={"ticker": "LLOY.L", "quantity": 1},
        conviction_level=10,
        is_high_conviction=True,
    )

    with patch("agents.decision_agent.extract_tool_calls", side_effect=[[tool], []]):
        await agent._run_agentic_loop("system", "prompt", context)

    mcp.call_tool.assert_not_awaited()
    follow_up = agent.llm.ainvoke.await_args_list[1].args[0][-1]["content"]
    assert "ACTION_REQUIRED:place_market_order" in follow_up
    assert "Broker execution is unavailable to agents" in follow_up
    assert "circuit breaker is OPEN" not in follow_up
