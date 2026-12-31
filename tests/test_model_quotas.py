"""Independent provider limits are enforced before dispatch under the SQLite write lock."""

import asyncio
import json
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from datetime import datetime, timezone
from types import SimpleNamespace

import httpx
import pytest
from fastapi import HTTPException

from app.chat_service import ChatService
from app.commerce_google import decisions, flash_lite_answer
from app.commerce_models import ShoppingState
from app.config import Settings
from app.conversation_store import Store
from app.request_runtime import usage_context
from app.usage_budget import DECISION_MODEL, FLASH_LITE_MODEL, ModelQuotaExceeded, UsageBudget


@pytest.fixture
def ledger(tmp_path, monkeypatch):
    monkeypatch.setenv("API_INDEPENDENT_MODEL_LIMITS", "1")
    monkeypatch.setenv("API_DAILY_PROVIDER_CALLS", "1")
    monkeypatch.setenv("API_USER_DAILY_PROVIDER_CALLS", "200")
    for name in (
        "NVIDIA_RPM",
        "COMMERCE_DECISION_TPM",
        "COMMERCE_FLASH_LITE_TPM",
        "COMMERCE_DECISION_RPM",
        "COMMERCE_DECISION_RPD",
        "COMMERCE_FLASH_LITE_RPM",
        "COMMERCE_FLASH_LITE_RPD",
    ):
        monkeypatch.delenv(name, raising=False)
    return Store(tmp_path / "quota.db")


@pytest.mark.parametrize(
    "provider,model,rpm",
    [("google", DECISION_MODEL, 200), ("google", FLASH_LITE_MODEL, 15), ("nvidia", "planner", 40)],
)
def test_rolling_minute_across_midnight_and_restart(ledger, monkeypatch, provider, model, rpm):
    now = 86400 * 20000 - 10
    monkeypatch.setattr("app.usage_budget.time.time", lambda: now)
    first = UsageBudget(ledger)
    for n in range(rpm):
        first.reserve(str(n), provider, model, "llm", input_tokens=1)
    now += 59.5
    second = UsageBudget(ledger)
    target = "writer" if provider == "nvidia" else model
    with pytest.raises(ModelQuotaExceeded, match="Per-minute") as error:
        second.reserve("another", provider, target, "llm", input_tokens=1)
    assert error.value.headers["Retry-After"] == "1"
    now += 0.5
    assert second.reserve("another", provider, target, "llm", input_tokens=1)


@pytest.mark.parametrize("model,daily", [(DECISION_MODEL, 10000), (FLASH_LITE_MODEL, 500)])
def test_real_daily_boundaries_are_independent(ledger, monkeypatch, model, daily):
    now = datetime(2026, 12, 31, 7, 59, 50, tzinfo=timezone.utc).timestamp()
    monkeypatch.setattr("app.usage_budget.time.time", lambda: now)
    b = UsageBudget(ledger)
    b.reserve("user", "google", model, "llm", input_tokens=1)
    # Seed prior reservations without issuing thousands of requests.
    with ledger.connect() as db:
        db.executemany(
            "INSERT INTO provider_usage SELECT ?,owner,day,provider,model,operation,created_at-600,status,reserved_microusd,charged_microusd,prompt_tokens,completion_tokens FROM provider_usage LIMIT 1",
            [(str(i),) for i in range(daily - 1)],
        )
    b = UsageBudget(ledger)
    with pytest.raises(ModelQuotaExceeded, match="Daily") as exc:
        b.reserve("other", "google", model, "llm", input_tokens=1)
    assert exc.value.headers["Retry-After"] == "10"
    other = DECISION_MODEL if model == FLASH_LITE_MODEL else FLASH_LITE_MODEL
    assert b.reserve("other", "google", other, "llm", input_tokens=1)
    assert b.reserve("other", "nvidia", "primary", "llm")
    now += 10
    assert b.reserve("other", "google", model, "llm", input_tokens=1)


def test_independent_limits_retain_user_and_other_provider_budgets(ledger, monkeypatch):
    monkeypatch.setenv("API_USER_DAILY_PROVIDER_CALLS", "2")
    b = UsageBudget(ledger)
    b.reserve("user", "voyage", "ranking", "rerank")
    b.reserve("user", "nvidia", "planner", "llm")
    with pytest.raises(HTTPException, match="Daily provider usage"):
        b.reserve("user", "google", DECISION_MODEL, "llm", input_tokens=1)
    with pytest.raises(HTTPException, match="Daily provider usage"):
        b.reserve("other", "voyage", "ranking", "rerank")
    assert b.reserve("other", "google", DECISION_MODEL, "llm", input_tokens=1)


def test_concurrent_reservations_do_not_overshoot(ledger, monkeypatch):
    monkeypatch.setenv("NVIDIA_RPM", "3")
    budgets = [UsageBudget(ledger), UsageBudget(ledger)]

    def attempt(i):
        try:
            budgets[i % 2].reserve(str(i), "nvidia", str(i), "llm")
            return True
        except ModelQuotaExceeded:
            return False

    with ThreadPoolExecutor(max_workers=6) as workers:
        assert sum(workers.map(attempt, range(12))) == 3


def test_nvidia_planner_switches_to_flash_only_when_eligible(ledger, monkeypatch):
    monkeypatch.setenv("NVIDIA_RPM", "1")
    monkeypatch.setenv("COMMERCE_FLASH_LITE_RPM", "1")
    b = UsageBudget(ledger)
    b.reserve("other", "nvidia", "writer", "llm")
    message = "Would linen or cotton be more comfortable for a warm outdoor wedding?"
    calls = []

    def respond(req):
        calls.append(req.url.path)
        assert FLASH_LITE_MODEL in req.url.path
        proposal = json.dumps(
            {
                "intent": "consult",
                "scope": "shopping",
                "evidence": message,
                "recommendation_requested": False,
            }
        )
        return httpx.Response(
            200,
            json={
                "candidates": [{"content": {"parts": [{"text": proposal}]}, "finishReason": "STOP"}]
            },
        )

    async def run():
        async with httpx.AsyncClient(
            base_url="https://test.invalid/", transport=httpx.MockTransport(respond)
        ) as client:
            settings = replace(Settings(), provider="nvidia", commerce_flash_lite_backup=True)
            state = SimpleNamespace(
                ollama=client,
                commerce_google=client,
                metrics=SimpleNamespace(increment=lambda *a: None),
            )
            chat = ChatService(state, settings)
            record = ShoppingState(storefront_id="clothing")
            token = usage_context.set((b, "user"))
            try:
                plan, meta = await chat.shopping_plan(record, message)
                assert plan.intent == "consult" and meta["planner_backup_model"] == FLASH_LITE_MODEL
                with pytest.raises(ModelQuotaExceeded):
                    await chat.shopping_plan(record, message)
                assert len(calls) == 1
            finally:
                usage_context.reset(token)

    asyncio.run(run())


@pytest.mark.parametrize("value", ["0", "-1", "1.5", "bad"])
def test_fail_closed_on_invalid_limit(ledger, monkeypatch, value):
    monkeypatch.setenv("COMMERCE_DECISION_RPM", value)
    with pytest.raises(ValueError):
        UsageBudget(ledger)


@pytest.mark.parametrize("model,tpm", [(DECISION_MODEL, 50000), (FLASH_LITE_MODEL, 250000)])
def test_token_window_reconciliation_isolation_and_restart(ledger, monkeypatch, model, tpm):
    now = datetime(2026, 7, 1, 6, 59, 50, tzinfo=timezone.utc).timestamp()
    monkeypatch.setattr("app.usage_budget.time.time", lambda: now)
    b = UsageBudget(ledger)
    ticket = b.reserve("a", "google", model, "llm", input_tokens=tpm)
    other = FLASH_LITE_MODEL if model == DECISION_MODEL else DECISION_MODEL
    assert b.reserve("b", "google", other, "llm", input_tokens=1)
    with pytest.raises(ModelQuotaExceeded, match="Input tokens") as full:
        b.reserve("b", "google", model, "llm", input_tokens=1)
    assert full.value.headers["Retry-After"] == "60"
    b.finish(ticket, {"prompt_eval_count": 120, "eval_count": tpm})
    now += 20
    unknown = b.reserve("b", "google", model, "llm", input_tokens=tpm - 120)
    b.finish(unknown, {})
    b = UsageBudget(ledger)
    with pytest.raises(ModelQuotaExceeded) as full:
        b.reserve("b", "google", model, "llm", input_tokens=120)
    assert full.value.headers["Retry-After"] == "40"
    with pytest.raises(ModelQuotaExceeded) as full:
        b.reserve("b", "google", model, "llm", input_tokens=121)
    assert full.value.headers["Retry-After"] == "60"
    now += 40
    assert b.reserve("b", "google", model, "llm", input_tokens=120)


def test_concurrent_input_reservations_and_larger_actual_usage(ledger, monkeypatch):
    monkeypatch.setenv("COMMERCE_DECISION_TPM", "100")
    budget = UsageBudget(ledger)

    def attempt(i):
        try:
            return budget.reserve(str(i), "google", DECISION_MODEL, "llm", input_tokens=30)
        except ModelQuotaExceeded:
            return None

    with ThreadPoolExecutor(max_workers=6) as workers:
        tickets = [t for t in workers.map(attempt, range(10)) if t]
    assert len(tickets) == 3
    budget.finish(tickets[0], {"prompt_eval_count": 50})
    with pytest.raises(ModelQuotaExceeded):
        budget.reserve("another", "google", DECISION_MODEL, "llm", input_tokens=1)
    with ledger.connect() as db:
        assert db.execute("SELECT count(*) FROM provider_usage").fetchone()[0] == 3


@pytest.mark.parametrize("month,day,start_hour,hours", [(3, 8, 8, 23), (11, 1, 7, 25)])
def test_google_dst_and_utc_user_budget(ledger, monkeypatch, month, day, start_hour, hours):
    monkeypatch.setenv("COMMERCE_DECISION_RPD", "1")
    monkeypatch.setenv("API_USER_DAILY_PROVIDER_CALLS", "1")
    now = datetime(2026, month, day, start_hour, tzinfo=timezone.utc).timestamp()
    monkeypatch.setattr("app.usage_budget.time.time", lambda: now)
    budget = UsageBudget(ledger)

    def reserve(owner, model=DECISION_MODEL):
        return budget.reserve(owner, "google", model, "llm", input_tokens=10)

    reserve("a")
    with pytest.raises(ModelQuotaExceeded) as full:
        reserve("b")
    assert full.value.headers["Retry-After"] == str(hours * 3600)
    now += (24 - start_hour) * 3600
    # UTC user limits reset while the same Pacific quota day continues.
    reserve("a", FLASH_LITE_MODEL)
    with pytest.raises(ModelQuotaExceeded):
        reserve("b")
    now += (hours - 24 + start_hour) * 3600
    with pytest.raises(HTTPException, match="Daily provider usage"):
        reserve("a")
    assert reserve("b")


def test_oversized_request_never_reaches_google(ledger, monkeypatch):
    monkeypatch.setenv("COMMERCE_DECISION_TPM", "120")
    budget = UsageBudget(ledger)
    token = usage_context.set((budget, "user"))
    chat = SimpleNamespace(settings=Settings())
    try:
        with pytest.raises(HTTPException) as error:
            asyncio.run(decisions(chat, {"input": "short"}, {"schema": "語" * 100}))
        assert error.value.status_code == 413
        assert not budget.summary()["providers"]
    finally:
        usage_context.reset(token)


def test_google_dispatch_uses_reported_input_counts_and_skips_full_model(ledger, monkeypatch):
    monkeypatch.setenv("COMMERCE_DECISION_TPM", "1000")
    monkeypatch.setenv("COMMERCE_FLASH_LITE_TPM", "5000")
    budget = UsageBudget(ledger)
    calls = []

    def handler(request):
        calls.append(request.url.path)
        if request.url.path.endswith("/decisions"):
            return httpx.Response(
                200,
                json={
                    "answers": {},
                    "usage": {"total_input_tokens": 999, "total_output_tokens": 0},
                },
            )
        return httpx.Response(
            200,
            json={
                "candidates": [{"content": {"parts": [{"text": "{}"}]}, "finishReason": "STOP"}],
                "usageMetadata": {"promptTokenCount": 4999, "candidatesTokenCount": 18},
            },
        )

    async def run():
        async with httpx.AsyncClient(
            base_url="https://test.invalid/", transport=httpx.MockTransport(handler)
        ) as client:
            chat = SimpleNamespace(
                settings=Settings(), state=SimpleNamespace(commerce_google=client)
            )
            context = usage_context.set((budget, "test"))
            try:
                await decisions(chat, {}, {})
                with pytest.raises(ModelQuotaExceeded):
                    await decisions(chat, {}, {})
                await flash_lite_answer(chat, "", {}, 50)
                with pytest.raises(ModelQuotaExceeded):
                    await flash_lite_answer(chat, "", {}, 50)
            finally:
                usage_context.reset(context)

    asyncio.run(run())
    assert len(calls) == 2
    assert {r["reported_input_tokens"] for r in budget.summary()["providers"]} == {999, 4999}
