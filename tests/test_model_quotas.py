"""Independent provider limits are enforced before dispatch under the SQLite write lock."""

import asyncio
import json
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from types import SimpleNamespace

import httpx
import pytest
from fastapi import HTTPException

from app.chat_service import ChatService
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
        first.reserve(str(n), provider, model, "llm")
    now += 59.5
    second = UsageBudget(ledger)
    target = "writer" if provider == "nvidia" else model
    with pytest.raises(ModelQuotaExceeded, match="Per-minute") as error:
        second.reserve("another", provider, target, "llm")
    assert error.value.headers["Retry-After"] == "1"
    now += 0.5
    assert second.reserve("another", provider, target, "llm")


@pytest.mark.parametrize("model,daily", [(DECISION_MODEL, 10000), (FLASH_LITE_MODEL, 500)])
def test_real_daily_boundaries_are_independent(ledger, monkeypatch, model, daily):
    now = 86400 * 20000 + 86390
    monkeypatch.setattr("app.usage_budget.time.time", lambda: now)
    b = UsageBudget(ledger)
    b.reserve("user", "google", model, "llm")
    # Seed prior reservations without issuing thousands of requests.
    with ledger.connect() as db:
        db.executemany(
            "INSERT INTO provider_usage SELECT ?,owner,day,provider,model,operation,created_at-600,status,reserved_microusd,charged_microusd,prompt_tokens,completion_tokens FROM provider_usage LIMIT 1",
            [(str(i),) for i in range(daily - 1)],
        )
    b = UsageBudget(ledger)
    with pytest.raises(ModelQuotaExceeded, match="Daily") as exc:
        b.reserve("other", "google", model, "llm")
    assert exc.value.headers["Retry-After"] == "10"
    other = DECISION_MODEL if model == FLASH_LITE_MODEL else FLASH_LITE_MODEL
    assert b.reserve("other", "google", other, "llm")
    assert b.reserve("other", "nvidia", "primary", "llm")
    now += 10
    assert b.reserve("other", "google", model, "llm")


def test_independent_limits_retain_user_and_other_provider_budgets(ledger, monkeypatch):
    monkeypatch.setenv("API_USER_DAILY_PROVIDER_CALLS", "2")
    b = UsageBudget(ledger)
    b.reserve("user", "voyage", "ranking", "rerank")
    b.reserve("user", "nvidia", "planner", "llm")
    with pytest.raises(HTTPException, match="Daily provider usage"):
        b.reserve("user", "google", DECISION_MODEL, "llm")
    with pytest.raises(HTTPException, match="Daily provider usage"):
        b.reserve("other", "voyage", "ranking", "rerank")
    assert b.reserve("other", "google", DECISION_MODEL, "llm")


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
