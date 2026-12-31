"""Natural responses are reviewed before display and retain atomic replay/state contracts."""

import asyncio
import json
from dataclasses import replace
from types import SimpleNamespace

import httpx
import pytest
from fastapi import HTTPException
from fastapi.testclient import TestClient
from support.commerce import APPROVED, Search, fake_chat, frames, new, plan, seeded, sentence

from app.commerce_answer import natural_answer, select_listing_highlight
from app.commerce_answer_context import GroundedAnswer, answer_facts, validate_answer
from app.commerce_discovery import question
from app.commerce_google import decisions, flash_lite_answer
from app.commerce_models import IntentPlan, ShoppingState
from app.commerce_performance import StageTimer
from app.commerce_replies import recommendation_reply
from app.config import Settings
from app.main import Store, create_app
from app.request_runtime import usage_context
from app.usage_budget import UsageBudget


def recommendation():
    state, _ = seeded()
    return state, {
        "action": "recommend",
        "reply": "Original grounded result",
        "products": state.active().shown,
        "search": {},
    }


def test_generated_answer_has_allowlisted_evidence_and_code_rendered_products():
    state, value = recommendation()
    chat, calls = fake_chat(
        [sentence("Option 1 has related listing text; suitability is unverified.", "p1"), APPROVED]
    )
    before = state.model_dump()
    usage = asyncio.run(natural_answer(chat, state, "Why these?", value))
    assert value["answer_generation"]["status"] == "generated" and len(calls) == len(usage) == 2
    citation_schema = calls[0]["format"]["$defs"]["AnswerSentence"]["properties"]["evidence_ids"]
    assert citation_schema["items"]["enum"] == list(answer_facts(state, value))
    assert "1. Moisturizer for dry skin 1" in value["reply"] and "$5 USD" in value["reply"]
    assert state.model_dump() == before
    assert (
        value["answer_generation"]["evidence"]["p1"]["product_id"]
        == state.active().shown[0]["product_id"]
    )


@pytest.mark.parametrize(
    "candidate",
    [
        sentence("This costs $9999.", "p1"),
        sentence("Buy it at https://fake.example", "p1"),
        sentence("It cures everything.", "made-up"),
        {"sentences": [{"text": "hello", "evidence_ids": []}]},
    ],
)
def test_invalid_evidence_numbers_links_and_schema_fall_back_before_review(candidate):
    state, value = recommendation()
    chat, calls = fake_chat([candidate])
    asyncio.run(natural_answer(chat, state, "help", value))
    assert value["reply"] == "Original grounded result" and len(calls) == 1
    assert value["answer_generation"]["status"] == "fallback"


@pytest.mark.parametrize("field", list(APPROVED))
def test_semantic_review_rejection_never_changes_reply_or_state(field):
    state, value = recommendation()
    chat, _ = fake_chat(
        [sentence("This is excellent for sensitive skin.", "p1"), {**APPROVED, field: False}]
    )
    before = state.model_dump()
    asyncio.run(natural_answer(chat, state, "help", value))
    assert value["reply"] == "Original grounded result" and state.model_dump() == before
    assert value["answer_generation"]["failure_stage"] == "review_verdict"


@pytest.mark.parametrize("nvidia_failure", [None, 503, 504])
@pytest.mark.parametrize("approved", [True, False])
def test_decision_reviews_primary_or_backup_and_rejects_uncertain_answers(nvidia_failure, approved):
    state, value = recommendation()
    candidate = sentence("Option 1 has listing wording about dry skin.", "p1")
    primary = HTTPException(nvidia_failure) if nvidia_failure else candidate
    chat, calls = fake_chat(
        [primary], provider="nvidia", commerce_decision_review=True, commerce_flash_lite_backup=True
    )
    google_calls = []

    def respond(request):
        body = json.loads(request.content)
        google_calls.append(request.url.path)
        if request.url.path.endswith(":generateContent"):
            assert "recent_dialogue" not in body["contents"][0]["parts"][0]["text"]
            assert body["generationConfig"]["responseMimeType"] == "application/json"
            return httpx.Response(
                200,
                json={
                    "candidates": [
                        {
                            "content": {"parts": [{"text": json.dumps(candidate)}]},
                            "finishReason": "STOP",
                        }
                    ],
                    "usageMetadata": {"promptTokenCount": 30, "candidatesTokenCount": 12},
                },
            )
        assert json.loads(body["input"])["candidate"] == candidate
        assert set(body["questions"]) == set(APPROVED)
        return httpx.Response(
            200,
            json={
                "answers": {
                    key: {"type": "noul", "noul": 0.95 if key != "supported" or approved else 0.79}
                    for key in body["questions"]
                },
                "usage": {"total_input_tokens": 40, "total_output_tokens": 0},
            },
        )

    async def run():
        async with httpx.AsyncClient(
            base_url="https://google.example/v1beta/", transport=httpx.MockTransport(respond)
        ) as client:
            chat.state = SimpleNamespace(commerce_google=client)
            return await natural_answer(chat, state, "Why these?", value)

    usage = asyncio.run(run())
    assert [call["format"]["title"] for call in calls] == ["GroundedAnswer"]
    assert google_calls[-1] == "/v1beta/decisions"
    assert len(google_calls) == (2 if nvidia_failure else 1)
    assert value["answer_generation"]["status"] == ("generated" if approved else "fallback")
    assert (value["reply"] == "Original grounded result") is not approved
    assert any(row.get("eval_count") == 0 for row in usage)


def test_flash_writer_can_use_remaining_budget_after_immediate_quota_rejection(monkeypatch):
    state, value = recommendation()
    chat, _ = fake_chat(
        [HTTPException(503), APPROVED],
        provider="nvidia",
        commerce_flash_lite_backup=True,
        commerce_answer_timeout=8,
        commerce_decision_review=False,
    )

    async def slow_backup(*args):
        await asyncio.sleep(3.1)
        return {
            "done": True,
            "message": {
                "content": json.dumps(
                    sentence("Option 1 has listing wording about dry skin.", "p1")
                )
            },
        }

    monkeypatch.setattr("app.commerce_answer.flash_lite_answer", slow_backup)
    asyncio.run(natural_answer(chat, state, "Why these?", value))
    assert value["answer_generation"]["status"] == "generated"
    assert value["answer_generation"]["writer_backup_model"] == "gemini-3.5-flash-lite"


def test_decision_cooldown_and_persistent_daily_limit_leave_flash_available(tmp_path, monkeypatch):
    monkeypatch.setenv("COMMERCE_DECISION_RPD", "1")
    store = Store(tmp_path / "local.sqlite3")
    budget = UsageBudget(store)
    chat, _ = fake_chat([])
    calls = []

    def respond(request):
        calls.append(request.url.path)
        if request.url.path.endswith(":generateContent"):
            return httpx.Response(
                200,
                json={
                    "candidates": [{"content": {"parts": [{"text": "{}"}]}, "finishReason": "STOP"}]
                },
            )
        return httpx.Response(429, headers={"Retry-After": "5"})

    async def run():
        async with httpx.AsyncClient(
            base_url="https://google.example/v1beta/", transport=httpx.MockTransport(respond)
        ) as client:
            chat.state = SimpleNamespace(commerce_google=client)
            context = usage_context.set((budget, "shopper"))
            try:
                with pytest.raises(HTTPException, match="Gemini quota reached"):
                    await decisions(chat, {}, {})
                with pytest.raises(HTTPException, match="Provider temporarily unavailable"):
                    await decisions(chat, {}, {})
                assert (await flash_lite_answer(chat, "", {}, 50))["done"]
                assert budget.reserve("shopper", "nvidia", "primary", "llm")
            finally:
                usage_context.reset(context)
            context = usage_context.set((UsageBudget(store), "another-shopper"))
            try:
                with pytest.raises(HTTPException, match="Daily model quota reached"):
                    await decisions(chat, {}, {})
                assert (await flash_lite_answer(chat, "", {}, 50))["done"]
            finally:
                usage_context.reset(context)

    asyncio.run(run())
    assert calls == [
        "/v1beta/decisions",
        *["/v1beta/models/gemini-3.5-flash-lite:generateContent"] * 2,
    ]


def test_budget_and_timeout_fall_back_without_partial_text():
    state, value = recommendation()
    chat, calls = fake_chat([], context_size=2100)
    asyncio.run(natural_answer(chat, state, "help", value))
    assert not calls and value["reply"] == "Original grounded result"
    assert value["answer_generation"]["failure_stage"] == "generation_context"
    chat, calls = fake_chat([TimeoutError("private error")])
    asyncio.run(natural_answer(chat, state, "help", value))
    assert len(calls) == 1 and "private" not in json.dumps(value)
    assert value["answer_generation"]["failure_stage"] == "generation_request"


def test_natural_question_is_saved_as_the_actual_pending_question():
    state = ShoppingState()
    value = question(state, "Who are these for?", "recipient")
    chat, _ = fake_chat([sentence("Who will be wearing these?", "result"), APPROVED])
    asyncio.run(natural_answer(chat, state, "I'd like shoes", value))
    assert state.pending_question == value["reply"] == "Who will be wearing these?"
    assert state.pending_kind == "recipient"


def test_protected_removal_question_never_goes_through_generation():
    state = ShoppingState()
    value = question(state, "Continue without the unsupported requirement?", "unsupported")
    chat, calls = fake_chat([])
    assert asyncio.run(natural_answer(chat, state, "yes", value)) == []
    assert not calls and value["answer_generation"]["status"] == "not_applicable"


def test_one_question_limit_is_checked_without_trusting_the_reviewer():
    state = ShoppingState()
    value = question(state, "Who is it for?", "recipient")
    with pytest.raises(ValueError):
        validate_answer(
            GroundedAnswer.model_validate(sentence("Who is it for? What size?", "result")),
            answer_facts(state, value),
            "clarify",
        )


@pytest.mark.parametrize(
    "provider,decision_review",
    [
        ("ollama", False),
        ("google", False),
        ("groq", False),
        ("openrouter", False),
        ("nvidia", False),
        ("nvidia", True),
    ],
)
@pytest.mark.parametrize("accepted", [True, False])
def test_natural_sse_replay_and_history_use_only_the_reviewed_reply(
    tmp_path, monkeypatch, provider, decision_review, accepted
):
    calls = []
    if provider != "ollama":
        monkeypatch.setenv(provider.upper() + "_API_KEY", "test-only-key")
        monkeypatch.delenv(provider.upper() + "_API_KEY_FILE", raising=False)
    if decision_review:
        monkeypatch.setenv("GOOGLE_API_KEY", "separate-test-key")
        monkeypatch.delenv("GOOGLE_API_KEY_FILE", raising=False)

    def handler(request):
        body = json.loads(request.content)
        if decision_review and request.url.path == "/v1beta/decisions":
            assert request.url.host == "generativelanguage.googleapis.com"
            assert request.headers["x-goog-api-key"] == "separate-test-key"
            assert "authorization" not in request.headers
            calls.append("AnswerReview")
            return httpx.Response(
                200,
                json={
                    "answers": {
                        key: {
                            "type": "noul",
                            "noul": 0.99 if key != "supported" or accepted else 0.04,
                        }
                        for key in body["questions"]
                    }
                },
            )
        assert "x-goog-api-key" not in request.headers
        title = (
            body["format"]["title"]
            if provider == "ollama"
            else json.loads(body["messages"][0]["content"].split("JSON Schema: ", 1)[1])["title"]
        )
        calls.append(title)
        value = {
            "IntentPlan": plan("search", "moisturizer", recommendation_requested=True),
            "GroundedAnswer": sentence(
                "Option 1 has related listing wording; suitability is unverified.", "p1"
            ),
            "AnswerReview": {**APPROVED, "supported": accepted},
        }[title]
        if provider == "ollama":
            return httpx.Response(
                200, json={"done": True, "message": {"content": json.dumps(value)}}
            )
        return httpx.Response(
            200,
            json={
                "choices": [{"finish_reason": "stop", "message": {"content": json.dumps(value)}}]
            },
        )

    config = replace(
        Settings(),
        database=str(tmp_path / "natural.sqlite3"),
        commerce_natural=True,
        commerce_fast_path=False,
        commerce_decision_review=decision_review,
        provider=provider,
    )
    with TestClient(create_app(config, httpx.MockTransport(handler))) as client:
        client.app.state.product_search = Search()
        cid = new(client)
        url = f"/conversations/{cid}/messages"
        headers = {"Accept": "text/event-stream", "Idempotency-Key": "natural-replay"}
        events = frames(client.post(url, json={"message": "moisturizer"}, headers=headers).text)
        assert events[-1][0] == "done", events
        result = events[-1][1]
        assert result["commerce"]["answer_generation"]["status"] == (
            "generated" if accepted else "fallback"
        )
        if not accepted:
            assert "Option 1 has related listing wording" not in json.dumps(events)
        assert "".join(data["text"] for name, data in events if name == "delta") == result["reply"]
        replay = client.post(url, json={"message": "moisturizer"}, headers=headers)
        assert frames(replay.text)[-1][1] == result
        assert calls == ["IntentPlan", "GroundedAnswer", "AnswerReview"]
        history = client.get(url).json()["messages"]
        assert history[-1]["content"] == result["reply"] and len(history) == 2


def test_answer_evidence_compacts_duplicates_without_losing_partial_support():
    state, value = recommendation()
    value["products"][0]["concern_evidence"] = [
        {
            "concern": "understated for a wedding",
            "support": "weak",
            "status": "listing_mention",
            "evidence": [
                {"text": "Understated black cord.", "field": "/features/0", "support": "positive"}
            ],
            "components": [{"concern": "wedding", "support": "unknown", "evidence": []}],
        }
    ]
    facts = answer_facts(state, value)
    assert facts["p1"]["evidence"][0]["support"] == "weak"
    assert facts["p1"]["evidence"][0]["evidence"][0]["text"] == "Understated black cord."
    assert "components" not in facts["p1"]["evidence"][0]
    assert facts["result"]["recommendation_context"] == value["reply"]


def test_recommendation_writing_is_bounded_but_inspection_keeps_selected_evidence():
    state, value = recommendation()
    assert len(value["products"]) >= 3
    assert list(answer_facts(state, value)) == ["result", "state", "p1", "p2"]
    value["action"] = "compare"
    assert "p3" in answer_facts(state, value)
    state.active().sources["max_price"] = {
        "value": "29.99",
        "evidence": "under $30",
        "source": "user_numeric_comparator",
    }
    assert (
        answer_facts(state, value)["result"]["budget_evidence"]["max_price"]["evidence"]
        == "under $30"
    )


@pytest.mark.parametrize(
    "selection,confidence",
    [("h2", None), ("invented", None), ("h2", 0.94), ("h2", 0.6), ("none", 0.94)],
)
def test_one_call_selects_a_listing_quote_and_keeps_the_stream_prefix(
    monkeypatch, selection, confidence
):
    state, commerce = recommendation()
    task = state.active()
    message = "something softer instead"
    intent = IntentPlan(intent="refine", evidence=message, feedback="dislike")
    for row, wording in zip(
        commerce["products"][:2], ["Cotton fabric.", "Soft, brushed cotton."], strict=True
    ):
        row["concern_evidence"] = [
            {
                "concern": "soft",
                "support": "positive",
                "status": "listing_mention",
                "evidence": [{"text": wording, "support": "positive"}],
            }
        ]
    original = (
        recommendation_reply(task, commerce["products"], intent, cards_in_ui=True, message=message)
        + "\nAdditional committed note."
    )
    commerce["reply"] = original
    chat, calls = fake_chat(
        [{"highlight": selection}], commerce_decision_highlights=confidence is not None
    )
    if confidence is not None:

        async def decide(_chat, context, questions):
            assert context["request"] == message
            assert set(questions["highlight"]["criteria"]) == {"h1", "h2", "none"}
            calls.append({"format": {"title": "ListingHighlight"}})
            return {
                "highlight": {"type": "choice", "choice": selection, "confidence": confidence}
            }, {"prompt_eval_count": 10}

        monkeypatch.setattr("app.commerce_answer.decisions", decide)
    emitted = []

    def emit(name, value):
        assert not calls
        emitted.append((name, value))

    usage = asyncio.run(
        select_listing_highlight(chat, task, intent, message, commerce, StageTimer(), emit=emit)
    )
    assert len(calls) == 1 and usage["prompt_eval_count"] == 10
    assert calls[0]["format"]["title"] == "ListingHighlight"
    assert emitted[0][0] == "delta"
    assert commerce["reply"].startswith(emitted[0][1]["text"])
    assert commerce["reply"].endswith("Additional committed note.")
    assert "I've left out the options you rejected." in commerce["reply"]
    if selection == "h2" and (confidence is None or confidence >= 0.7):
        assert commerce["answer_generation"]["method"] == "selected_listing_highlight"
        assert "Soft, brushed cotton." in commerce["reply"]
        assert "Cotton fabric." not in commerce["reply"]
    elif selection == "none":
        assert commerce["answer_generation"]["reason"] == "no_relevant_highlight"
        assert "Cotton fabric." not in commerce["reply"]
        assert "Soft, brushed cotton." not in commerce["reply"]
    else:
        assert commerce["answer_generation"]["status"] == "fallback"
        assert commerce["reply"] == original


def test_listing_reply_skips_the_model_when_no_highlight_can_improve_it():
    state, commerce = recommendation()
    intent = IntentPlan(intent="refine", evidence="softer")
    chat, calls = fake_chat([])
    result = asyncio.run(
        select_listing_highlight(chat, state.active(), intent, "softer", commerce, StageTimer())
    )
    assert result is None and not calls
    assert commerce["answer_generation"]["status"] == "skipped"
    assert commerce["reply"] == "Original grounded result"


def test_rejects_a_reply_that_repeats_an_earlier_complaint():
    state, value = recommendation()
    complaint = "Why are you still showing the same products again?"
    chat, calls = fake_chat([sentence("You asked " + complaint, "p1")])
    asyncio.run(
        natural_answer(
            chat, state, "Show different options", value, [{"role": "user", "content": complaint}]
        )
    )
    assert value["reply"] == "Original grounded result"
    assert value["answer_generation"]["failure_stage"] == "evidence_validation"
    assert len(calls) == 1


def test_answer_facts_include_brand_rating_demo_stock_and_validator_allows_disclaimers():
    state, value = recommendation()
    row1, row2 = value["products"][0], value["products"][1]
    value["products"] = [row1, row2]
    row1["price"] = {"amount": "30.00", "currency": "USD", "status": "historical"}
    row2["price"] = {"amount": "40.00", "currency": "USD", "status": "historical"}
    row1["brand"] = {"value": "Acme Skin", "field": "/brand"}
    row1["rating"] = {"average": 4.5, "count": 1240}
    row1["demo_inventory"] = {"status": "in_stock", "quantity": 5, "variants": [{"sku": "S1"}]}
    value["action"] = "compare"
    facts = answer_facts(state, value, "compare option 1 and option 2")
    assert facts["p1"]["brand"] == {"value": "Acme Skin", "field": "/brand"}
    assert facts["p1"]["rating"] == {"average": 4.5, "count": 1240}
    assert facts["p1"]["demo_inventory"] == {"status": "in_stock", "quantity": 5}

    for text, ids in [
        ("Option 1 from Acme Skin is $30 with a 4.5 rating across 1,240 ratings.", ["p1"]),
        ("Option 1 is $10 less than option 2 in historical USD.", ["p1", "p2", "result"]),
        ("I cannot confirm whether option 1 is in stock right now.", ["p1"]),
        ("The listing does not confirm option 1 is safe for your allergies.", ["p1"]),
        ("Comfort is not guaranteed by the listing.", ["p1"]),
        ("Option 1 is shown in stock in the demo (5 units).", ["p1"]),
    ]:
        ans = GroundedAnswer.model_validate({"sentences": [{"text": text, "evidence_ids": ids}]})
        assert validate_answer(ans, facts, "compare") == text

    for bad_text in [
        "Option 1 is in stock right now.",
        "Option 1 is guaranteed to soothe dry skin.",
        "Option 1 is safe for your allergies.",
        "I am unsure, but option 1 is in stock.",
        "It has no fragrance but is in stock.",
        "It is not oily and is safe for your allergies.",
        "No fragrance and guaranteed to work.",
        "Option 1 costs $35.",
    ]:
        ans = GroundedAnswer.model_validate(
            {"sentences": [{"text": bad_text, "evidence_ids": ["p1"]}]}
        )
        with pytest.raises(ValueError):
            validate_answer(ans, facts, "compare")

    facts["p1"]["demo_inventory"] = {"status": "sold_out", "quantity": 0}
    facts["p1"]["product_id"] = "amazon:B000000459"
    for text in ("Option 1 is in stock in the demo.", "Option 1 has 459 ratings."):
        ans = GroundedAnswer.model_validate({"sentences": [{"text": text, "evidence_ids": ["p1"]}]})
        with pytest.raises(ValueError):
            validate_answer(ans, facts, "compare")
