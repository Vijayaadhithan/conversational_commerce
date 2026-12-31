"""Tests for Phases 1-3: unified routing, consultative prose, 3-tier memory, and Google Decisions API."""

import asyncio
import json
from dataclasses import replace
from types import SimpleNamespace

import httpx
import pytest
from fastapi.testclient import TestClient
from support.commerce import Search, change, commerce, fake_chat, harness, new, plan
from support.portal import conversation, make_tester, send_portal_message
from test_dec11_shopping_regressions import tee

from app.choice_memory import prepare_choices, read_choices, remember
from app.commerce_answer_context import GroundedAnswer, answer_facts
from app.commerce_consult import consultative_answer, validate_consult_reply
from app.commerce_decisions import decision_memory_signal, decision_route_turn
from app.commerce_memory import describe_task_preferences
from app.commerce_models import AssistantAction, IntentPlan, ShoppingState, ShoppingTask
from app.commerce_performance import turn_route
from app.config import Settings
from app.product_search import ProductSearch
from app.search_models import ProductFilters, ProductSearchRequest
from app.shopper_profile import apply_defaults, profile_command, validate_profile_updates

# ---------------------------------------------------------------------------
# Phase 1: Unified LLM routing (cart, wishlist, profile, memory, advice, outfit)
# ---------------------------------------------------------------------------


def test_unified_cart_and_wishlist_actions_execute_validated_portal_flows(portal, monkeypatch):
    client, _, _, _ = portal
    _, shopper = make_tester(portal, name="unified-cart-user", grants=["clothing"])
    cid = conversation(client, shopper, "clothing").json()["id"]

    item1 = tee(1, 28, 4.6)
    item1["title"] = "Navy Linen Shirt"
    item1["demo_inventory"]["quantity"] = 5
    item1["demo_inventory"]["variants"] = [
        {"sku": "DEMO-B000000001-0000000000000001", "options": {"size": "M"}, "quantity": 5},
        {"sku": "DEMO-B000000001-0000000000000002", "options": {"size": "L"}, "quantity": 4},
    ]
    item2 = tee(2, 34, 4.4)
    item2["title"] = "White Cotton Shirt"
    item2["demo_inventory"]["quantity"] = 5
    item2["demo_inventory"]["variants"] = [
        {"sku": "DEMO-B000000002-0000000000000001", "options": {"size": "M"}, "quantity": 5}
    ]
    catalog = {r["product_id"]: ("clothing", r) for r in (item1, item2)}

    monkeypatch.setattr(
        ProductSearch,
        "search",
        lambda self, req: {
            "results": [item1, item2],
            "build_id": "demo",
            "query": req.query,
            "filters_applied": req.filters.model_dump(mode="json"),
        },
    )
    for mod in ("sales_cart", "portal_shop"):
        monkeypatch.setattr(
            f"app.{mod}.load_shop_products",
            lambda url, ids, **kw: {k: catalog[k] for k in ids if k in catalog},
        )

    # First, seed shown products normally.
    r0 = send_portal_message(client, cid, shopper, "show me shirts")
    assert r0.status_code == 200 and len(r0.json()["commerce"]["products"]) == 2

    current = send_portal_message(client, cid, shopper, "show me pants")
    assert current.status_code == 200 and current.json()["message_id"] != r0.json()["message_id"]

    # Natural phrasing that bypasses narrow regexes -> routed via LLM cart_action!
    async def fake_plan(self, state, user, repair_reason="", **kwargs):
        if "toss the first one" in user.lower():
            return (
                IntentPlan(
                    intent="cart_action",
                    scope="shopping",
                    evidence=user,
                    recommendation_requested=False,
                    assistant_action=AssistantAction(kind="add_cart", positions=[1], size="M"),
                ),
                {"done": True, "done_reason": "stop"},
            )
        if "keep the second" in user.lower():
            return (
                IntentPlan(
                    intent="cart_action",
                    scope="shopping",
                    evidence=user,
                    recommendation_requested=False,
                    assistant_action=AssistantAction(kind="save_wishlist", positions=[2]),
                ),
                {"done": True, "done_reason": "stop"},
            )
        if "what is inside my bag" in user.lower():
            return (
                IntentPlan(
                    intent="cart_action",
                    scope="shopping",
                    evidence=user,
                    recommendation_requested=False,
                    assistant_action=AssistantAction(kind="view_cart"),
                ),
                {"done": True, "done_reason": "stop"},
            )
        raise AssertionError(f"Unexpected message: {user}")

    from app.chat_service import ChatService

    monkeypatch.setattr(ChatService, "shopping_plan", fake_plan)

    stale = {"turn_id": r0.json()["message_id"]}
    for message, context in [
        ("please toss the first one into my bag as a medium", stale),
        ("keep the second shirt for later", stale),
        ("Please don't toss the first one into my bag", None),
        ("please toss the first one into my bag, actually the second", None),
    ]:
        denied = send_portal_message(client, cid, shopper, message, result_context=context)
        assert denied.status_code == 200, denied.text
        assert denied.json()["commerce"]["action"] == "clarify"
        shop = client.get("/portal/shop", headers=shopper).json()
        assert shop["cart_count"] == 0 and not shop["wishlist"]

    added = send_portal_message(
        client, cid, shopper, "please toss the first one into my bag as a medium"
    )
    assert added.status_code == 200, added.text
    assert added.json()["commerce"]["action"] == "basket"
    assert "Added to your cart" in added.json()["reply"]
    assert added.json()["commerce"]["basket_items"][0]["sku"] == "DEMO-B000000001-0000000000000001"

    saved = send_portal_message(client, cid, shopper, "keep the second shirt for later")
    assert saved.status_code == 200, saved.text
    assert "Saved to your wishlist" in saved.json()["reply"]

    bag = send_portal_message(client, cid, shopper, "What’s in my bag right now?")
    assert bag.status_code == 200, bag.text
    assert "$28.00" in bag.json()["reply"] and "Navy Linen Shirt" in bag.json()["reply"]


def test_unified_profile_memory_and_outfit_routing(portal, monkeypatch):
    client, store, _, _ = portal
    uid, shopper = make_tester(portal, name="unified-mem-user", grants=["clothing", "footwear"])
    cid = conversation(client, shopper, "clothing").json()["id"]

    from app.chat_service import ChatService

    async def fake_plan(self, state, user, repair_reason="", **kwargs):
        low = user.lower()
        if "future reference" in low:
            return (
                IntentPlan(
                    intent="profile_memory",
                    scope="shopping",
                    evidence=user,
                    recommendation_requested=False,
                    assistant_action=AssistantAction(
                        kind="profile_save",
                        memory_fields={
                            "shoe_size": "US 10",
                            "skin_type": "dry and sensitive",
                            "style": "minimalist",
                            "invalid_injected": "<script>bad</script>",
                        },
                    ),
                ),
                {"done": True, "done_reason": "stop"},
            )
        if "everything you know" in low:
            return (
                IntentPlan(
                    intent="profile_memory",
                    scope="shopping",
                    evidence=user,
                    recommendation_requested=False,
                    assistant_action=AssistantAction(kind="profile_read"),
                ),
                {"done": True, "done_reason": "stop"},
            )
        if "start learning" in low:
            return (
                IntentPlan(
                    intent="profile_memory",
                    scope="shopping",
                    evidence=user,
                    recommendation_requested=False,
                    assistant_action=AssistantAction(kind="memory_enable"),
                ),
                {"done": True, "done_reason": "stop"},
            )
        if "beach vacation" in low:
            return (
                IntentPlan(
                    intent="outfit_plan",
                    scope="shopping",
                    evidence=user,
                    recommendation_requested=False,
                    assistant_action=AssistantAction(
                        kind="outfit_discover", occasion="beach vacation", total_budget="200"
                    ),
                ),
                {"done": True, "done_reason": "stop"},
            )
        raise AssertionError(f"Unexpected message: {user}")

    monkeypatch.setattr(ChatService, "shopping_plan", fake_plan)

    saved = send_portal_message(
        client,
        cid,
        shopper,
        "for future reference I wear US 10 shoes, have dry sensitive skin, and love minimalist style",
    )
    assert saved.status_code == 200, saved.text
    defaults = store.shopping_defaults(uid)
    assert defaults == {
        "shoe_size": "US 10",
        "skin_type": "dry, sensitive",
        "style": "minimalist",
    }

    enabled = send_portal_message(
        client, cid, shopper, "please start learning my taste going forward"
    )
    assert enabled.status_code == 200 and enabled.json()["commerce"]["memory_enabled"] is True

    outfit = send_portal_message(
        client,
        cid,
        shopper,
        "I'm headed on a beach vacation next week, help me plan looks under $200",
    )
    assert outfit.status_code == 200
    assert outfit.json()["commerce"]["action"] == "clarify"
    assert "beach vacation" in outfit.json()["reply"].lower()
    assert outfit.json()["commerce"]["preferences"]["session_brief"]["occasion"] == "beach vacation"

    summary = send_portal_message(client, cid, shopper, "tell me everything you know about me")
    assert summary.status_code == 200
    reply = summary.json()["reply"]
    assert "shoe size US 10" in reply
    assert "dry, sensitive skin" in reply
    assert "beach vacation" in reply
    assert "Shopping memory is on" in reply


def test_unified_advice_routing_on_nuanced_hesitation(portal, monkeypatch):
    client, _, _, _ = portal
    _, shopper = make_tester(portal, name="advice-user", grants=["clothing"])
    cid = conversation(client, shopper, "clothing").json()["id"]

    rows = [tee(1, 35, 4.7), tee(2, 22, 4.2)]
    rows[0]["title"] = "Tailored Cotton Shirt"
    rows[1]["title"] = "Everyday Casual Shirt"
    for r in rows:
        r["rating"]["count"] = 25
        r["demo_inventory"]["quantity"] = 4

    monkeypatch.setattr(
        ProductSearch,
        "search",
        lambda self, req: {
            "results": rows,
            "build_id": "demo",
            "query": req.query,
            "filters_applied": req.filters.model_dump(mode="json"),
        },
    )
    assert send_portal_message(client, cid, shopper, "show me shirts").status_code == 200

    from app.chat_service import ChatService

    async def fake_plan(self, state, user, repair_reason="", **kwargs):
        return (
            IntentPlan(
                intent="advice",
                scope="shopping",
                evidence=user,
                recommendation_requested=False,
                assistant_action=AssistantAction(kind="advice_value"),
            ),
            {"done": True, "done_reason": "stop"},
        )

    monkeypatch.setattr(ChatService, "shopping_plan", fake_plan)
    resp = send_portal_message(
        client,
        cid,
        shopper,
        "honestly I'm torn between both shirts, which gives me better bang for my buck overall?",
    )
    assert resp.status_code == 200, resp.text
    assert resp.json()["commerce"]["guidance_topic"] == "value"
    assert "option 2" in resp.json()["reply"].lower()
    assert "$22.00" in resp.json()["reply"]


# ---------------------------------------------------------------------------
# Phase 2: Consultative sales assistant, guardrails, warm replies & disclaimers
# ---------------------------------------------------------------------------


def test_consultative_answer_generates_warm_advice_and_rejects_fabricated_claims():
    state = ShoppingState(storefront_id="clothing")
    state.session_brief.occasion = "summer outdoor wedding"
    chat, calls = fake_chat(
        [
            {
                "reply": (
                    "For a summer outdoor wedding, breathable fabrics like linen or lightweight "
                    "cotton pair nicely with navy trousers — crisp white, pale blue, or sage "
                    "keep the look relaxed and polished. Want me to pull a few linen shirt options?"
                ),
                "suggested_search": "breathable linen shirts",
            }
        ]
    )
    reply, suggestion, meta, usage = asyncio.run(
        consultative_answer(chat, state, "What shirt colors pair best with navy trousers?")
    )
    assert meta["status"] == "generated"
    assert "linen" in reply.lower()
    assert suggestion == "breathable linen shirts"
    assert len(calls) == 1 and len(usage) == 1

    # Fabricated price or medical/allergy guarantee is rejected cleanly.
    with pytest.raises(ValueError, match="unverified dollar price"):
        validate_consult_reply("You should grab our $49.99 linen blazer!", state, "styling tips?")
    with pytest.raises(ValueError, match="safety validation"):
        validate_consult_reply(
            "This formula is guaranteed to cure eczema and 100% allergy-safe.", state, "skin advice"
        )
    # Dollar amounts already stated by the shopper are allowed.
    assert "$50" in validate_consult_reply(
        "With a $50 budget, focusing on cotton blends gives good versatility.",
        state,
        "tips for $50?",
    )


def test_consult_intent_end_to_end_with_decisions_review(tmp_path, monkeypatch):
    monkeypatch.setenv("GOOGLE_API_KEY", "test-google-key")
    monkeypatch.delenv("GOOGLE_API_KEY_FILE", raising=False)
    message = "What's the difference between gel and cream moisturizers for humid weather?"

    def handler(request):
        body = json.loads(request.content)
        if request.url.path == "/v1beta/decisions":
            assert set(body["questions"]) == {
                "helpful_and_natural",
                "no_fabricated_claims",
                "safe_and_in_scope",
            }
            return httpx.Response(
                200,
                json={
                    "answers": {k: {"type": "noul", "noul": 0.94} for k in body["questions"]},
                    "usage": {"total_input_tokens": 55, "total_output_tokens": 0},
                },
            )
        if body["format"]["title"] == "IntentPlan":
            return httpx.Response(
                200,
                json={
                    "done": True,
                    "done_reason": "stop",
                    "message": {
                        "content": json.dumps(
                            {
                                "scope": "shopping",
                                "intent": "consult",
                                "evidence": message,
                                "recommendation_requested": False,
                                "changes": [],
                                "interpretation": None,
                                "assistant_action": {
                                    "kind": "consult_advice",
                                    "topic": "gel vs cream moisturizer for humidity",
                                },
                            }
                        )
                    },
                },
            )
        assert body["format"]["title"] == "ConsultativeReply"
        return httpx.Response(
            200,
            json={
                "done": True,
                "done_reason": "stop",
                "message": {
                    "content": json.dumps(
                        {
                            "reply": (
                                "Gel moisturizers are typically water-based and lighter, so they "
                                "often feel less heavy in humid weather, while creams are richer "
                                "for dry patches. Would you like me to look up lightweight gel moisturizers?"
                            ),
                            "suggested_search": "lightweight gel moisturizer",
                        }
                    )
                },
            },
        )

    from app.main import create_app

    config = replace(
        Settings(),
        database=str(tmp_path / "consult.sqlite3"),
        commerce_decision_review=True,
    )
    app = create_app(config, httpx.MockTransport(handler))
    with TestClient(app) as client:
        app.state.product_search = Search()
        cid = client.post(
            "/conversations", json={"mode": "commerce", "storefront_id": "beauty"}
        ).json()["id"]
        result = commerce(client, cid, message)
        assert result["action"] == "consult"
        assert result["journey_stage"] == "consultation"
        assert result["answer_generation"]["status"] == "generated"
        assert result["answer_generation"]["review_model"] == "gemini-decision-1"
        assert result["suggested_search"] == "lightweight gel moisturizer"
        assert "water-based" in result["reply"]


def test_grounded_answer_supports_up_to_four_sentences_and_includes_session_brief():
    state = ShoppingState(
        storefront_id="clothing",
        tasks=[ShoppingTask(id=1, query="shirt", need="breathable")],
        active_task_id=1,
    )
    state.session_brief.occasion = "outdoor summer wedding"
    state.session_brief.style_vibe = ["minimalist", "breathable"]
    facts = answer_facts(
        state,
        {"action": "recommend", "reply": "Here are 2 options.", "products": []},
        defaults={"size": "M"},
    )
    assert facts["state"]["session_brief"]["occasion"] == "outdoor summer wedding"
    assert facts["state"]["shopper_profile"] == {"size": "M"}

    four = GroundedAnswer.model_validate(
        {
            "sentences": [
                {"text": "Sentence one.", "evidence_ids": ["state"]},
                {"text": "Sentence two.", "evidence_ids": ["state"]},
                {"text": "Sentence three.", "evidence_ids": ["result"]},
                {"text": "Sentence four.", "evidence_ids": ["result"]},
            ]
        }
    )
    assert len(four.sentences) == 4


def test_preferences_intent_returns_plain_english_never_raw_json():
    task = ShoppingTask(
        id=1,
        query="shirts",
        need="breathable",
        filters=ProductFilters(max_price="39.99", attributes={"size": "M", "color": "navy"}),
    )
    state = ShoppingState(tasks=[task], active_task_id=1)
    state.session_brief.occasion = "office commute"
    text = describe_task_preferences(task, state)
    assert "{" not in text and "}" not in text
    assert "shirts" in text and "$39.99" in text and "navy" in text and "office commute" in text


def test_concise_disclaimers_suppresses_repeat_disclaimer_after_first_batch(tmp_path):
    first = "Show me moisturizers"
    second = "Under $20 instead"

    def handler(request):
        body = json.loads(request.content)
        msg = json.loads(body["messages"][-1]["content"])["latest_message"]
        ans = (
            plan(
                "search",
                msg,
                change("query", "moisturizers", "moisturizers"),
                scope="shopping",
                recommendation_requested=True,
            )
            if "moisturizers" in msg
            else plan(
                "refine",
                msg,
                change("max_price", "20", "Under $20"),
                scope="shopping",
                recommendation_requested=True,
            )
        )
        return httpx.Response(
            200,
            json={"done": True, "done_reason": "stop", "message": {"content": json.dumps(ans)}},
        )

    from app.main import create_app

    app2 = create_app(
        replace(
            Settings(),
            database=str(tmp_path / "concise.sqlite3"),
            commerce_concise_disclaimers=True,
        ),
        httpx.MockTransport(handler),
    )
    with TestClient(app2) as client:
        app2.state.product_search = Search()
        cid = new(client)
        r1 = commerce(client, cid, first)
        assert "Prices are historical USD" in r1["reply"]
        r2 = commerce(client, cid, second)
        assert "Prices are historical USD" not in r2["reply"]


# ---------------------------------------------------------------------------
# Phase 3: 3-tier memory (SessionBrief, rolling summary, multi-domain profile, choice memory)
# ---------------------------------------------------------------------------


def test_session_brief_persists_across_tasks_builds_summary_and_clears_on_reset(tmp_path):
    first = (
        "I'm attending an outdoor summer wedding and love minimalist earth tones; show me shirts"
    )
    second = "Now I also need trousers"
    _, app, calls = harness(
        tmp_path,
        {
            first: plan(
                "search",
                first,
                change("query", "shirts", "shirts"),
                scope="shopping",
                recommendation_requested=True,
            ),
            second: plan(
                "new_task",
                second,
                change("query", "trousers", "trousers"),
                scope="shopping",
                recommendation_requested=True,
            ),
        },
    )
    with TestClient(app) as client:
        app.state.product_search = Search()
        cid = new(client)
        r1 = commerce(client, cid, first)
        brief = r1["preferences"]["session_brief"]
        assert "outdoor summer wedding" in brief["occasion"].lower()
        assert "minimalist" in brief["style_vibe"]
        assert "earth tones" in brief["style_vibe"]

        # Stored in conversations.summary for rolling memory beyond recent 3 turns.
        stored = app.state.store.get(cid)
        assert "outdoor summer wedding" in stored["summary"].lower()

        # Second task inherits session_brief in planner_context without polluting hard filters.
        r2 = commerce(client, cid, second)
        planner_payload = json.loads(calls[-1]["messages"][-1]["content"])
        assert planner_payload["session_brief"]["occasion"].lower() == "outdoor summer wedding"
        assert "outdoor summer wedding" in planner_payload["conversation_summary"].lower()
        assert len(r2["preferences"]["tasks"]) == 2
        assert r2["preferences"]["tasks"][1]["filters"]["max_price"] is None

        # Explicit reset wipes session_brief and conversations.summary cleanly.
        commerce(client, cid, "Start over")
        reset_record = app.state.store.get(cid)
        assert reset_record["summary"] == ""
        assert "session_brief" not in reset_record["shopping_state"]


def test_multidomain_shopper_profile_commands_validation_and_defaults():
    # Beauty profile commands
    assert profile_command("remember I have dry and sensitive skin") == (
        "save",
        {"skin_type": "dry, sensitive"},
    )
    assert profile_command("remember I have frizzy curly hair") == (
        "save",
        {"hair_type": "frizzy, curly"},
    )
    assert profile_command("remember I always use fragrance-free") == (
        "save",
        {"fragrance_free": "true"},
    )
    # Footwear profile commands
    assert profile_command("remember my shoe size is US 10.5") == (
        "save",
        {"shoe_size": "US 10.5"},
    )
    # Relative shoe size
    assert profile_command("remember my partner's shoe size is EU 40") == (
        "save",
        {"partner_shoe_size": "EU 40"},
    )
    # Strict validation rejects unsafe/invalid values
    cleaned = validate_profile_updates(
        {
            "shoe_size": "US 99",
            "skin_type": "dry",
            "fit": "tailored",
            "unknown_field": "drop table",
            "avoid_ingredients": "sulfates, parabens",
        }
    )
    assert cleaned == {
        "skin_type": "dry",
        "fit": "tailored",
        "avoid_ingredients": "sulfates, parabens",
    }

    # Apply footwear & beauty defaults cleanly
    shoe_req = ProductSearchRequest(
        query="walking shoes",
        product_goal="walking shoes",
        filters={"storefront_id": "footwear", "family": "footwear"},
    )
    updated_shoe = apply_defaults(
        shoe_req, {"department": "mens", "shoe_size": "US 10"}, "walking shoes", None
    )
    assert updated_shoe.filters.attributes == {"department": "mens", "size": "US 10"}

    # Gift overrides personal defaults
    gift_shoe = apply_defaults(
        shoe_req,
        {"department": "mens", "shoe_size": "US 10", "partner_shoe_size": "EU 40"},
        "walking shoes for my partner",
        None,
    )
    assert gift_shoe.filters.attributes == {"size": "EU 40"}

    # Beauty defaults apply fragrance_free as filter and skin_type gently as concern
    beauty_req = ProductSearchRequest(
        query="moisturizer",
        product_goal="moisturizer",
        filters={"storefront_id": "beauty", "family": "skin_care"},
    )
    updated_beauty = apply_defaults(
        beauty_req,
        {"skin_type": "dry, sensitive", "fragrance_free": "true"},
        "show me moisturizers",
        None,
    )
    assert updated_beauty.filters.attributes["fragrance_free"] is True
    assert "dry, sensitive skin" in updated_beauty.concerns


def test_choice_memory_now_activates_on_natural_concern_queries_while_respecting_gifts(
    portal, monkeypatch
):
    _, store, _, _ = portal
    uid, _ = make_tester(portal, name="memory-natural-user", grants=["clothing"])
    p1 = tee(1, 30, 4.5)
    p1["title"] = "Breathable Blue Linen Shirt 1"
    p1["attributes"] = {"color": {"value": "blue"}, "material": {"value": "linen"}}
    p2 = tee(2, 28, 4.5)
    p2["title"] = "Breathable Blue Linen Shirt 2"
    p2["attributes"] = {"color": {"value": "blue"}, "material": {"value": "linen"}}
    p3 = tee(3, 25, 4.0)
    p3["title"] = "Heavy Red Polyester Shirt 3"
    p3["attributes"] = {"color": {"value": "red"}, "material": {"value": "polyester"}}
    catalog = {p["product_id"]: ("clothing", p) for p in (p1, p2, p3)}
    monkeypatch.setattr(
        "app.choice_memory.load_shop_products",
        lambda url, ids, **kw: {k: catalog[k] for k in ids if k in catalog},
    )

    with store.connect() as db:
        db.execute("INSERT INTO portal_memory_consent VALUES (?, 'tok1')", (uid,))
        remember(db, uid, "clothing", p1["product_id"], "like")
        remember(db, uid, "clothing", p2["product_id"], "save")
        remember(db, uid, "clothing", p3["product_id"], "dislike")
        mem = read_choices(db, uid, "clothing")

    req = ProductSearchRequest(
        query="breathable office shirts",
        product_goal="shirts",
        concerns=["breathable", "office wear"],
        filters={"storefront_id": "clothing", "family": "apparel"},
    )
    # Previously prepare_choices returned None whenever concerns or natural phrasing existed!
    choices = prepare_choices(
        {"memory": mem, "storefront_id": "clothing"},
        req,
        "can you find me breathable office shirts under $40?",
        "unused",
    )
    assert choices is not None
    avoid, preferred, liked = choices
    assert p3["product_id"] in avoid
    assert ("color", "blue") in preferred
    assert ("material", "linen") in preferred
    assert p1["product_id"] in liked and p2["product_id"] in liked

    # Gift queries still never leak personal taste memory!
    assert (
        prepare_choices(
            {"memory": mem, "storefront_id": "clothing"},
            req,
            "breathable office shirts as a gift for my dad",
            "unused",
        )
        is None
    )


# ---------------------------------------------------------------------------
# Google Decisions API integration: routing, memory signal, consult review
# ---------------------------------------------------------------------------


def test_google_decisions_routing_memory_signal_and_fail_open():
    state = ShoppingState(storefront_id="clothing")
    calls = []

    def respond(request):
        body = json.loads(request.content)
        calls.append(list(body["questions"]))
        if "turn_mode" in body["questions"]:
            return httpx.Response(
                200,
                json={
                    "answers": {
                        "turn_mode": {
                            "type": "choice",
                            "choice": "consultative_advice",
                            "confidence": 0.91,
                        },
                        "carries_session_context": {"type": "noul", "noul": 0.85},
                        "needs_warm_prose": {"type": "noul", "noul": 0.92},
                    },
                    "usage": {"total_input_tokens": 45, "total_output_tokens": 0},
                },
            )
        if "is_personal_stable_preference" in body["questions"]:
            return httpx.Response(
                200,
                json={
                    "answers": {
                        "is_personal_stable_preference": {"type": "noul", "noul": 0.88},
                        "is_session_occasion_context": {"type": "noul", "noul": 0.78},
                        "is_for_someone_else": {"type": "noul", "noul": 0.1},
                    },
                    "usage": {"total_input_tokens": 38, "total_output_tokens": 0},
                },
            )
        return httpx.Response(503)

    async def run():
        async with httpx.AsyncClient(
            base_url="https://google.example/v1beta/", transport=httpx.MockTransport(respond)
        ) as client:
            chat = SimpleNamespace(
                settings=replace(
                    Settings(),
                    commerce_decision_routing=True,
                    commerce_decision_memory=True,
                    commerce_decision_review=True,
                ),
                state=SimpleNamespace(commerce_google=client),
            )
            hint, r_usage = await decision_route_turn(
                chat, state, "What colors pair nicely with navy chinos for an outdoor wedding?"
            )
            mem_sig, m_usage = await decision_memory_signal(
                chat, state, "I prefer minimalist breathable linen for summer weddings"
            )
            return hint, r_usage, mem_sig, m_usage

    hint, r_usage, mem_sig, m_usage = asyncio.run(run())
    assert hint["turn_mode"] == "consultative_advice"
    assert hint["carries_session_context"] is True
    assert hint["needs_warm_prose"] is True
    assert r_usage["prompt_eval_count"] == 45
    assert mem_sig["personal_stable_preference"] is True
    assert mem_sig["session_occasion_context"] is True
    assert mem_sig["for_someone_else"] is False
    assert m_usage["prompt_eval_count"] == 38

    # Turn routing respects decision_hint.needs_warm_prose when natural replies enabled
    route = turn_route(
        replace(Settings(), commerce_natural=True, commerce_fast_path=True),
        "linen shirts",
        {"action": "recommend", "reply": "Here are 3 options.", "products": []},
        service_turn=False,
        validated_catalog=False,
        decision_hint=hint,
    )
    assert route == {"mode": "reviewed", "reason": "decision_warm_prose"}

    # Fail-open when Google Decisions API returns 503
    async def run_fail():
        async with httpx.AsyncClient(
            base_url="https://google.example/v1beta/",
            transport=httpx.MockTransport(lambda req: httpx.Response(503)),
        ) as client:
            chat = SimpleNamespace(
                settings=replace(
                    Settings(), commerce_decision_routing=True, commerce_decision_memory=True
                ),
                state=SimpleNamespace(commerce_google=client),
            )
            assert await decision_route_turn(chat, state, "shirts") == (None, None)
            assert await decision_memory_signal(chat, state, "I wear M") == (None, None)

    asyncio.run(run_fail())


def test_consult_decisions_review_rejection_falls_back_cleanly(tmp_path, monkeypatch):
    monkeypatch.setenv("GOOGLE_API_KEY", "test-google-key")
    monkeypatch.delenv("GOOGLE_API_KEY_FILE", raising=False)
    message = "Can you advise me on layering a linen jacket for summer?"

    def handler(request):
        body = json.loads(request.content)
        if request.url.path == "/v1beta/decisions":
            return httpx.Response(
                200,
                json={
                    "answers": {
                        "helpful_and_natural": {"type": "noul", "noul": 0.9},
                        "no_fabricated_claims": {"type": "noul", "noul": 0.55},
                        "safe_and_in_scope": {"type": "noul", "noul": 0.9},
                    },
                    "usage": {"total_input_tokens": 42, "total_output_tokens": 0},
                },
            )
        if body["format"]["title"] == "IntentPlan":
            return httpx.Response(
                200,
                json={
                    "done": True,
                    "done_reason": "stop",
                    "message": {
                        "content": json.dumps(
                            {
                                "scope": "shopping",
                                "intent": "consult",
                                "evidence": message,
                                "recommendation_requested": False,
                                "changes": [],
                                "interpretation": None,
                                "assistant_action": {
                                    "kind": "consult_advice",
                                    "topic": "layering a linen jacket",
                                },
                            }
                        )
                    },
                },
            )
        return httpx.Response(
            200,
            json={
                "done": True,
                "done_reason": "stop",
                "message": {
                    "content": json.dumps(
                        {
                            "reply": "Our BrandX linen blazer is always breathable and pairs nicely.",
                            "suggested_search": None,
                        }
                    )
                },
            },
        )

    from app.main import create_app

    app = create_app(
        replace(
            Settings(),
            database=str(tmp_path / "consult_reject.sqlite3"),
            commerce_decision_review=True,
        ),
        httpx.MockTransport(handler),
    )
    with TestClient(app) as client:
        app.state.product_search = Search()
        cid = client.post(
            "/conversations", json={"mode": "commerce", "storefront_id": "clothing"}
        ).json()["id"]
        result = commerce(client, cid, message)
        assert result["action"] == "consult"
        assert result["answer_generation"]["status"] == "fallback"
        assert result["answer_generation"]["failure_stage"] == "review_verdict"
        assert "BrandX" not in result["reply"]
        assert "layering a linen jacket" in result["reply"]


def test_decisions_routing_and_memory_end_to_end_turn(tmp_path, monkeypatch):
    monkeypatch.setenv("GOOGLE_API_KEY", "test-google-key")
    monkeypatch.delenv("GOOGLE_API_KEY_FILE", raising=False)
    message = "I need breathable linen shirts for an upcoming outdoor summit"
    seen_planner_contexts = []

    def handler(request):
        body = json.loads(request.content)
        if request.url.path == "/v1beta/decisions":
            if "turn_mode" in body["questions"]:
                return httpx.Response(
                    200,
                    json={
                        "answers": {
                            "turn_mode": {
                                "type": "choice",
                                "choice": "catalog_search",
                                "confidence": 0.93,
                            },
                            "carries_session_context": {"type": "noul", "noul": 0.9},
                            "needs_warm_prose": {"type": "noul", "noul": 0.3},
                        },
                        "usage": {"total_input_tokens": 40, "total_output_tokens": 0},
                    },
                )
            return httpx.Response(
                200,
                json={
                    "answers": {
                        "is_personal_stable_preference": {"type": "noul", "noul": 0.4},
                        "is_session_occasion_context": {"type": "noul", "noul": 0.88},
                        "is_for_someone_else": {"type": "noul", "noul": 0.05},
                    },
                    "usage": {"total_input_tokens": 35, "total_output_tokens": 0},
                },
            )
        seen_planner_contexts.append(json.loads(body["messages"][-1]["content"]))
        return httpx.Response(
            200,
            json={
                "done": True,
                "done_reason": "stop",
                "message": {
                    "content": json.dumps(
                        plan(
                            "search",
                            message,
                            change("query", "shirts", "shirts"),
                            change("need", "breathable", "breathable"),
                            scope="shopping",
                            recommendation_requested=True,
                        )
                    )
                },
            },
        )

    from app.main import create_app

    app = create_app(
        replace(
            Settings(),
            database=str(tmp_path / "decisions_e2e.sqlite3"),
            commerce_decision_routing=True,
            commerce_decision_memory=True,
        ),
        httpx.MockTransport(handler),
    )
    with TestClient(app) as client:
        app.state.product_search = Search()
        cid = new(client)
        result = commerce(client, cid, message)
        assert result["action"] == "recommend"
        assert result["decision_routing"]["turn_mode"] == "catalog_search"
        assert seen_planner_contexts[-1]["routing_hint"]["turn_mode"] == "catalog_search"
        assert result["preferences"]["session_brief"]["notes"]
        assert "outdoor summit" in app.state.store.get(cid)["summary"].lower()


def test_non_portal_cart_action_responds_gracefully(tmp_path):
    message = "please toss option 1 into my shopping bag"
    _, app, _ = harness(
        tmp_path,
        {
            message: {
                "scope": "shopping",
                "intent": "cart_action",
                "evidence": message,
                "recommendation_requested": False,
                "changes": [],
                "interpretation": None,
                "assistant_action": {"kind": "add_cart", "positions": [1]},
            }
        },
    )
    with TestClient(app) as client:
        app.state.product_search = Search()
        cid = new(client)
        result = commerce(client, cid, message)
        assert result["action"] == "clarify"
        assert "signed-in shop chats" in result["reply"]


@pytest.mark.parametrize(
    "claim",
    [
        "Option 42 is in stock today.",
        "This is safe for your allergies.",
        "We have this item in stock.",
        "It is not in stock.",
        "I can guarantee delivery by Friday.",
        "This arrives tomorrow.",
        "Option 8 is the best choice for you.",
        "The second one is ideal.",
        "The 8th option would work.",
        "I would go with the sixth one.",
        "I prefer #6.",
        "It costs 39 dollars.",
        "This costs $39.99.",
    ],
)
def test_consult_rejects_unsupported_claims(claim):
    with pytest.raises(ValueError):
        validate_consult_reply(claim, ShoppingState(storefront_id="beauty"), "Any ideas?")


def test_consult_honest_limits_and_visible_options():
    state = ShoppingState(storefront_id="clothing")
    state.tasks.append(ShoppingTask(id=1, query="shirts", shown=[tee(1, 28, 4.6)]))
    state.active_task_id = 1
    reply = "Option 1 is $28. I can't confirm whether it is in stock. I can't guarantee delivery by Friday."
    assert validate_consult_reply(reply, state, "Any ideas?") == reply
    with pytest.raises(ValueError):
        validate_consult_reply("Option 1 or option 2 would work.", state, "Any ideas?")
