"""Residual chat-quality and secret-hygiene pins.

Offline only: no NewsData, no LM Studio. A canary stands in for a real key.
"""

import logging
import re
from pathlib import Path

import httpx
import pytest

from resilience import CircuitState
from utils import news_client
from utils.http_client import agent_http_client
from utils.news_client import (
    NEWSAPI_KEY_HEADER,
    NEWSDATA_KEY_HEADER,
    NewsDataIOClient,
    newsapi_headers,
    newsdata_headers,
    provider_error_summary,
)

CANARY = "CANARY-HYGIENE-KEY-789"
ORCHESTRATOR = Path(__file__).resolve().parents[2] / "backend" / "agents" / "orchestrator_agent.py"


def _log_text(caplog) -> str:
    out = []
    fmt = logging.Formatter()
    for rec in caplog.records:
        out.append(rec.getMessage())
        out.append(fmt.format(rec))
        out.append(repr(rec.args))
    return "\n".join(out)


def test_debate_refine_prompt_addresses_critique_without_rebuttal():
    src = ORCHESTRATOR.read_text()
    match = re.search(r'rebuttal_prompt = f"""(.*?)"""', src, re.S)
    assert match, "debate refine prompt is missing"
    prompt = match.group(1)
    lowered = prompt.lower()
    assert "addresses this critique" in lowered
    assert "conservatively" in lowered
    assert "do not argue against the risk agent verdict" in lowered
    for banned in (
        "invalid",
        "rebut",
        "refute",
        "why the critique",
        "evidence why",
    ):
        assert banned not in lowered, f"prompt still invites a rebuttal via {banned!r}"


def test_provider_error_summary_never_echoes_key_headers_or_query():
    url = f"https://newsdata.io/api/1/latest?q=TCS&apikey={CANARY}"
    headers = {
        **newsdata_headers(CANARY),
        **newsapi_headers(CANARY),
    }
    request = httpx.Request("GET", url, headers=headers)
    # Headers repr is the leak Terra flagged: it prints X-ACCESS-KEY / X-Api-Key.
    assert CANARY in repr(request.headers)
    assert CANARY in str(request.url)

    for status in (401, 422, 500):
        response = httpx.Response(status, request=request)
        err = httpx.HTTPStatusError(
            f"Client error '{status}' for url '{request.url}' headers={request.headers!r}",
            request=request,
            response=response,
        )
        summary = provider_error_summary(err)
        assert summary == f"HTTP {status}"
        assert CANARY not in summary
        assert "X-ACCESS-KEY" not in summary
        assert "X-Api-Key" not in summary
        assert "apikey=" not in summary.lower()

    conn = httpx.ConnectError(
        f"boom for {request.url} headers={request.headers!r} key={CANARY}",
        request=request,
    )
    summary = provider_error_summary(conn)
    assert summary == "ConnectError"
    assert CANARY not in summary


@pytest.fixture
def news_client_instance():
    news_client.newsdata_circuit._state = CircuitState.CLOSED
    news_client.newsdata_circuit._failure_count = 0
    yield NewsDataIOClient(api_key=CANARY)
    news_client.newsdata_circuit._state = CircuitState.CLOSED
    news_client.newsdata_circuit._failure_count = 0


@pytest.fixture
def http(monkeypatch):
    requests: list[httpx.Request] = []
    state = {"handler": lambda request: httpx.Response(200, json={"results": []})}

    def _route(request: httpx.Request):
        requests.append(request)
        return state["handler"](request)

    client = httpx.AsyncClient(transport=httpx.MockTransport(_route))
    monkeypatch.setattr(agent_http_client, "_client", client)

    def set_handler(fn):
        state["handler"] = fn

    yield set_handler, requests


def _assert_canary_absent(caplog, requests):
    text = _log_text(caplog)
    assert CANARY not in text
    assert "apikey=" not in text.lower()
    for req in requests:
        assert req.headers[NEWSDATA_KEY_HEADER] == CANARY
        assert CANARY not in str(req.url)


@pytest.mark.asyncio
@pytest.mark.parametrize("status", [401, 422, 500])
async def test_news_client_http_error_canary_stays_out_of_logs(
    news_client_instance, http, caplog, status
):
    set_handler, requests = http

    def handler(request):
        # Worst case: status error text carries the query key and header repr.
        leaky = (
            f"{status} for {request.url}?apikey={CANARY} "
            f"headers={httpx.Headers({NEWSDATA_KEY_HEADER: CANARY, NEWSAPI_KEY_HEADER: CANARY})!r}"
        )
        response = httpx.Response(status, json={"message": leaky}, request=request)
        raise httpx.HTTPStatusError(leaky, request=request, response=response)

    set_handler(handler)
    caplog.set_level(logging.DEBUG)

    assert await news_client_instance.fetch_latest_news("TCS") == []
    _assert_canary_absent(caplog, requests)
    assert f"HTTP {status}" in _log_text(caplog)


@pytest.mark.asyncio
async def test_news_client_connection_error_canary_stays_out_of_logs(
    news_client_instance, http, caplog
):
    set_handler, requests = http

    def handler(request):
        raise httpx.ConnectError(
            f"connect failed {request.url}?apikey={CANARY} "
            f"X-ACCESS-KEY={CANARY} X-Api-Key={CANARY} "
            f"headers={request.headers!r}",
            request=request,
        )

    set_handler(handler)
    caplog.set_level(logging.DEBUG)

    assert await news_client_instance.fetch_latest_news("TCS") == []
    _assert_canary_absent(caplog, requests)
    assert "ConnectError" in _log_text(caplog)
