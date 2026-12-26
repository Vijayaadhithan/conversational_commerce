from unittest.mock import Mock

import httpx
import pytest
from fastapi import HTTPException

from app.reranker import VoyageReranker
from app.reranker_fallback import RerankerWithFallback


@pytest.mark.parametrize("status", [401, 429, 500, 503])
def test_api_failure_uses_local_without_retry(monkeypatch, status):
    monkeypatch.setenv("VOYAGE_API_KEY", "test-secret")
    calls = []

    def handler(request):
        calls.append(request)
        return httpx.Response(status, json={"error": "private provider detail"})

    primary = VoyageReranker(transport=httpx.MockTransport(handler))
    fallback = Mock()
    fallback.rank.return_value = {"results": [{"index": 1, "score": 4}]}
    reranker = RerankerWithFallback(primary, fallback)
    result = reranker.rank("query", ["a", "b"], 1, preserve_query=True)
    assert result == fallback.rank.return_value
    assert reranker.fallback_reasons() == {
        {401: "auth", 429: "rate_limit", 500: "upstream_5xx", 503: "upstream_5xx"}[status]: 1
    }
    assert len(calls) == 1
    fallback.rank.assert_called_once_with("query", ["a", "b"], 1, preserve_query=True)
    assert reranker.fallback_calls == 1 and reranker.last_backend == "local"


@pytest.mark.parametrize("error", [RuntimeError("failed"), HTTPException(503, "circuit open")])
def test_failure_then_primary_recovers(error):
    primary = Mock(model="voyage")
    primary.rank.side_effect = [error, {"results": []}]
    fallback = Mock()
    reranker = RerankerWithFallback(primary, fallback)
    reranker.rank("q", ["doc"], 1)
    assert reranker.rank("q", ["doc"], 1) == {"results": []}
    assert fallback.rank.call_count == 1 and reranker.last_backend == "voyage"


@pytest.mark.parametrize("status", [429, 504])
def test_application_budget_and_deadline_not_bypassed(status):
    primary = Mock(model="voyage")
    primary.rank.side_effect = HTTPException(status, "application limit")
    fallback = Mock()
    with pytest.raises(HTTPException) as error:
        RerankerWithFallback(primary, fallback).rank("q", ["doc"], 1)
    assert error.value.status_code == status
    fallback.rank.assert_not_called()


def test_fallback_reuses_only_identical_query_document_scores():
    from types import SimpleNamespace

    from app.reranker_fallback import CpuFallbackReranker

    engine = CpuFallbackReranker()
    engine.tokenizer = Mock()
    engine.session = Mock()
    engine.tokenizer.encode_batch.side_effect = lambda batch: [
        SimpleNamespace(ids=[len(d)], attention_mask=[1], type_ids=[0]) for _, d in batch
    ]
    engine.session.get_inputs.return_value = [SimpleNamespace(name="input_ids")]
    engine.session.run.side_effect = lambda _, data: [data["input_ids"]]
    first = engine.rank("shirt", ["blue", "red"], 2)
    assert engine.tokenizer.encode_batch.call_args.args[0] == [("shirt", "red"), ("shirt", "blue")]
    assert [row["index"] for row in first["results"]] == [0, 1]
    ranked = engine.rank("shirt", ["blue", "red", "blue"], 3)
    assert [row["index"] for row in ranked["results"]] == [0, 2, 1]
    assert engine.session.run.call_count == 1
    engine.rank("coat", ["blue"], 1)
    engine.rank("shirt", ["light blue"], 1)
    assert engine.session.run.call_count == 3
    ranked = engine.rank("shirt", ["brown", "blue", "teal", "red", "brown", "green", "tan"], 7)
    assert [row["index"] for row in ranked["results"]] == [0, 4, 5, 1, 2, 3, 6]
    assert engine.session.run.call_count == 5


def test_success_does_not_load_fallback():
    primary = Mock(model="voyage")
    primary.rank.return_value = {"results": []}
    fallback = Mock()
    assert RerankerWithFallback(primary, fallback).rank("q", ["doc"], 1) == {"results": []}
    fallback.rank.assert_not_called()


def test_fallback_failure_is_not_hidden():
    primary, fallback = Mock(model="voyage"), Mock()
    primary.rank.side_effect = RuntimeError("api failed")
    fallback.rank.side_effect = RuntimeError("local failed")
    with pytest.raises(RuntimeError, match="local failed"):
        RerankerWithFallback(primary, fallback).rank("q", ["doc"], 1)


def test_reranker_accounts_for_reported_tokens(monkeypatch):
    monkeypatch.setenv("VOYAGE_API_KEY", "test")
    finish = Mock()
    monkeypatch.setattr("app.usage_budget.finish_call", finish)
    primary = VoyageReranker(
        transport=httpx.MockTransport(
            lambda _: httpx.Response(
                200,
                json={
                    "data": [{"index": 0, "relevance_score": 0.5}],
                    "usage": {"total_tokens": 24},
                },
            )
        )
    )
    primary.rank("q", ["doc"], 1)
    finish.assert_called_once_with(None, {"rerank_tokens": 24})


def test_voyage_client_reused_with_current_key_and_split_fallback_timing(monkeypatch):
    monkeypatch.setenv("VOYAGE_API_KEY", "first-test-key")
    monkeypatch.setenv("RERANK_TIMEOUT_SECONDS", "2")
    metrics = Mock()
    requests = []

    def handler(request):
        requests.append(request)
        if len(requests) == 1:
            raise httpx.ReadTimeout("test slow provider", request=request)
        return httpx.Response(200, json={"data": [{"index": 0, "relevance_score": 0.5}]})

    primary = VoyageReranker(transport=httpx.MockTransport(handler), metrics=metrics)
    client = primary.client
    fallback = Mock()
    reranker = RerankerWithFallback(primary, fallback, metrics=metrics)
    try:
        assert reranker.rank("q", ["document"], 1) == fallback.rank.return_value
        monkeypatch.setenv("VOYAGE_API_KEY", "second-test-key")
        assert reranker.rank("q", ["document"], 1)["results"][0]["index"] == 0
        assert primary.client is client
        assert [item.headers["authorization"] for item in requests] == [
            "Bearer first-test-key",
            "Bearer second-test-key",
        ]
        assert all(item.extensions["timeout"]["read"] == 2 for item in requests)
        assert reranker.fallback_reasons() == {"timeout": 1}
        assert [call.args[0] for call in metrics.observe_duration.call_args_list] == [
            "rerank_voyage",
            "rerank_cpu_fallback",
            "rerank_voyage",
        ]
    finally:
        reranker.close()
    assert client.is_closed
