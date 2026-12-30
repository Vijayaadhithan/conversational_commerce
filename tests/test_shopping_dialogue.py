"""Portal journeys for dialogue, opt-in defaults and UI references."""

import pytest
from support.portal import conversation, make_tester, send_portal_message
from test_dec11_shopping_regressions import tee

from app.commerce_dialogue import clean_concerns
from app.commerce_models import Concern, ShoppingState, ShoppingTask
from app.product_search import ProductSearch
from app.shopper_profile import profile_command


@pytest.fixture
def shop(monkeypatch, request):
    monkeypatch.setenv("COMMERCE_SALES_SHORTLISTS", "1")
    portal = request.getfixturevalue("portal")
    client, store, _, _ = portal
    uid, user = make_tester(portal, grants=["clothing", "beauty"])
    rows = [
        tee(i, 10 + i, 4)
        | {"image_urls": ["https://example.org/photo.jpg"], "title": f"Men's long sleeve shirt {i}"}
        for i in range(1, 5)
    ]
    calls = []

    def search(self, query):
        calls.append(query)
        return {
            "results": [p for p in rows if p["product_id"] not in query.filters.exclude_product_ids]
            if query.product_goal
            not in {"blanket", "handkerchiefs", "cotton made towels", "girls saree"}
            else [],
            "query": query.query,
            "filters_applied": query.filters.model_dump(mode="json"),
        }

    monkeypatch.setattr(ProductSearch, "search", search)

    def load(_, ids):
        return {p["product_id"]: ("clothing", p) for p in rows if p["product_id"] in ids}

    monkeypatch.setattr("app.sales_cart.load_shop_products", load)
    monkeypatch.setattr("app.portal_shop.load_shop_products", load)

    def new(headers=user):
        cid = conversation(client, headers, "clothing").json()["id"]

        def send(text, **data):
            response = send_portal_message(client, cid, headers, text, **data)
            assert response.status_code == 200, response.text
            result = response.json()
            assert not result["commerce"].get("validation_recovered"), result
            return result["commerce"] | {"turn": result["message_id"]}

        return send

    return new, store, uid, calls, portal


def test_continuous_dialogue(shop):
    new, store, uid, calls, _ = shop
    send = new()
    first = send("hey buddy do you have socks")
    ids = [p["product_id"] for p in first["products"]]
    assert ids
    issue = send(
        "there is no images in any of it .. why?",
        result_context={"turn_id": first["turn"], "failed_images": ids},
    )
    assert len(ids) == 4
    assert "4 failed" in issue["reply"]
    assert send("I mean the recently shown socks")["dialogue_act"] == "photo_problem"
    assert len(calls) == 1
    assert not send("do you have blanket ?")["products"]
    shirts = send("give me full sleeve man shirst ")
    assert shirts["products"] and "long-sleeved shirts" in shirts["reply"]
    assert calls[-1].product_goal == "full sleeve man shirt"
    assert calls[-1].filters.attributes["department"] == "mens"
    hankies = send("can I have some hankys ?")
    assert not hankies["products"] and "handkerchiefs" in hankies["reply"]
    assert not send("give me some cotton made towels..")["products"]
    assert calls[-1].filters.attributes["material"] == "cotton"
    party = send("i need some attractive cloths for a big party")
    assert party["action"] == "clarify" and "outfit" in party["reply"] and not party["products"]
    assert not send("why you are showing girls cloth to me.. do you guess that i am girl ?")[
        "products"
    ]
    assert send("I am a man.. In 40s")["products"]
    assert calls[-1].filters.attributes["department"] == "mens"
    assert "why" not in calls[-1].query
    assert not store.shopping_defaults(uid)
    assert not send("shows girls sarre.. ")["products"]
    assert "party" not in calls[-1].query
    assert send('why you are still clinging to the party" come out of that.. ')["shopping_reset"]
    n = len(calls)
    for prompt in [
        "buddy.. I want to you keep in mind that I am male for 40 years.. Just further you can show me products only suitable to me.. Is that fine ?",
        "stop keep on showing the products.. i just want to simply talk to you..",
        "i love you...",
        "I hate you man…",
        "can you add all the 4 products to my cart ?",
    ]:
        result = send(prompt)
        assert not result["products"] and "party" not in result["reply"]
    assert store.shopping_defaults(uid) == {"department": "mens", "age_group": "40s"}
    result = send("i am 40 years man with dry skin.. do you have something…")
    assert result["handoff"]["targets"][0]["storefront_id"] == "beauty"
    assert len(calls) == n


def test_profile_isolation_overrides_and_removal(shop):
    new, store, uid, calls, portal = shop
    send = new()
    send("Remember I'm a woman and my size is M")
    send("Remember I prefer cotton")
    assert store.shopping_defaults(uid) == {
        "department": "womens",
        "size": "M",
        "material": "cotton",
    }
    new()("show me shirts")
    assert calls[-1].filters.attributes == store.shopping_defaults(uid)
    new()("show me mens shirts")
    assert calls[-1].filters.attributes == {"department": "mens"}
    _, other = make_tester(portal, name="another", grants=["clothing"])
    new(other)("show me shirts")
    assert not calls[-1].filters.attributes
    send("change my size to L")
    assert store.shopping_defaults(uid)["size"] == "L"
    send("forget my size")
    assert "size" not in store.shopping_defaults(uid)
    send("forget my profile")
    assert not store.shopping_defaults(uid)


def test_marked_comparison_and_cart(shop):
    new, _, _, _, portal = shop
    send = new()
    batch = send("show me 4 shirts")
    assert len(batch["products"]) == 4
    ids = [p["product_id"] for p in batch["products"]]
    ask = "compare the products that i marked to compare.."
    for marked in [[], ids[:1], ids[:1] * 2, [*ids[:1], "amazon:B000000009"]]:
        assert (
            send(ask, result_context={"turn_id": batch["turn"], "marked": marked})["action"]
            == "clarify"
        )
    assert (
        send(ask, result_context={"turn_id": batch["turn"] + 1, "marked": ids})["action"]
        == "clarify"
    )
    for marked in [ids[1:], ids]:
        result = send(ask, result_context={"turn_id": batch["turn"], "marked": marked})
        assert result["sales_compared"] == marked
    context = {"turn_id": batch["turn"], "marked": ids[:2]}
    assert send(ask, result_context=context)["sales_compared"] == ids[:2]
    assert send("i marked two men shirts", result_context=context)["action"] == "answer"
    mismatch = send("i marked two men pants.. ", result_context=context)
    assert mismatch["action"] == "clarify" and not mismatch["products"]
    assert send("can you add all the 4 products to my cart ?")["action"] == "clarify"
    assert (
        send(ask, result_context={"turn_id": batch["turn"], "marked": ids})["sales_compared"] == ids
    )
    result = send("can you add all the 4 products to my cart ?")
    assert result["action"] == "basket"
    assert {p["product_id"] for p in result["basket_items"]} == set(ids)
    with portal[1].connect() as db:
        assert db.execute("select count(*) from portal_shop_items where sku!=''").fetchone()[0] == 4
    assert send("add all 3 items to my cart")["action"] == "clarify"


def test_reaction_requires_grounded_subject(shop):
    new, _, _, calls, _ = shop
    send = new()
    batch = send("show me shirts")
    first = batch["products"][0]["product_id"]
    assert send("I hate you man")["dialogue_act"] == "frustration"
    assert (
        send("This jacket looks good", result_context={"turn_id": batch["turn"], "viewed": first})[
            "action"
        ]
        == "clarify"
    )
    assert send("The shirt looks good")["action"] == "clarify"
    result = send(
        "This shirt looks good", result_context={"turn_id": batch["turn"], "viewed": first}
    )
    assert result["preferences"]["tasks"][0]["feedback"][-1]["product_ids"] == [first]
    negative = send("I hate this shirt")
    assert negative["preferences"]["tasks"][0]["feedback"][-1]["sentiment"] == "dislike"
    assert len(calls) == 1


def test_old_complaint_is_not_retrieved_again():
    needs = [
        Concern(value=text, evidence=text)
        for text in ["soft", "why are you showing girls clothing?"]
    ]
    task = ShoppingTask(id=1, query="shirts", need="; ".join(n.value for n in needs), needs=needs)
    state = ShoppingState(tasks=[task])
    clean_concerns(state)
    assert task.need == "soft"
    for message in [
        "I'm a man",
        "Don't remember I am a man",
        "Remember a gift for my wife",
        "I love you",
    ]:
        assert not profile_command(message)


@pytest.mark.parametrize(
    "message,expected",
    [
        ("Please pause the suggestions.", "pause"),
        ("I just want to chat", "pause"),
        ("Let's change the subject", "leave_topic"),
        ("Why aren't the pictures loading?", "photo_problem"),
        ("I appreciate you!", "appreciation"),
        ("You never listen to me.", "frustration"),
        ("I love your shirts", None),
        ("I hate the third option", None),
        ("I like you but show me jackets", None),
        ("Show only shirts with photos", None),
    ],
)
def test_distinguish_the_listener_from_products(message, expected):
    from app.commerce_dialogue import classify

    assert classify(ShoppingState(), message) == expected


def test_planner_can_propose_a_conversation_but_not_mutate_the_brief():
    from app.commerce_dialogue import dialogue_decision
    from app.commerce_errors import IntentError
    from app.commerce_models import Change, IntentPlan

    message = "Why do you keep missing my point?"
    plan = IntentPlan(
        intent="smalltalk",
        scope="smalltalk",
        dialogue_act="frustration",
        evidence=message,
        recommendation_requested=False,
    )
    assert dialogue_decision(ShoppingState(), plan, message) == "frustration"
    plan.changes = [Change(field="need", value=message, evidence=message)]
    with pytest.raises(IntentError):
        dialogue_decision(ShoppingState(), plan, message)


def test_broad_occasion_respects_answer_and_saved_department(shop):
    new, _, _, calls, _ = shop
    for reply in ["Any style", "Men’s"]:
        send = new()
        assert send("show me clothing for a party")["action"] == "clarify"
        assert send(reply)["products"]
        assert "party" in calls[-1].product_goal
        assert calls[-1].filters.attributes.get("department") == (
            "mens" if reply == "Men’s" else None
        )
    send("Remember I am male")
    assert new()("show me clothing for a party")["products"]
    assert calls[-1].filters.attributes["department"] == "mens"


def test_context_across_shopper_corrections(shop):
    new, _, _, calls, _ = shop
    send = new()
    for phrase in ["Hey, mate! How are you doing?", "hi dude how are you "]:
        assert send(phrase)["dialogue_act"] == "check_in"
    assert (
        send("I'm overweight, 100kg, male. Can you show me suitable clothes?")["action"]
        == "clarify"
    )
    assert send("i said just my need..")["action"] == "clarify"
    assert "size" in send("i told you i need shirt for a fatty male")["reply"]
    assert not calls
    assert send("XL")["products"]
    assert calls[-1].filters.attributes == {"size": "XL", "department": "mens"}
    assert send("show me girls collections...")["products"]
    assert calls[-1].filters.attributes == {"department": "girls"}
    assert send("some looks like kids dress.. Are you sure that it matches to adult girl..?")[
        "products"
    ]
    assert calls[-1].filters.attributes["department"] == "womens"
    assert calls[-1].filters.audience == "adult"
    assert send("do you have anything for just born baby ?")["products"]
    assert calls[-1].filters.audience == "newborn"
    assert send("just show me only socks")["products"]
    assert calls[-1].filters.audience == "newborn" and "socks" in calls[-1].product_goal
    assert send(
        "I meant those baby socks from the previous results. You showed all adult regular socks"
    )["products"]
    assert calls[-1].filters.audience == "newborn"
    assert send("Just show me only BABY socks")["products"]
    assert calls[-1].filters.audience == "baby"
    assert send("can you just show me the ones which have flower or frill designs in it ?")[
        "products"
    ]
    assert calls[-1].filters.designs_any == ["floral", "frill"]
    assert send(
        "i see lot of flower like designs in the baby socks you shown.. i just wanted to see only that..."
    )["products"]
    assert calls[-1].filters.designs_any == ["floral"]
    for phrase in ("anything but dresses", "I asked you to SHOW SOMETHING OTHER THAN DRESS ITEMS"):
        assert send(phrase)["products"]
        assert calls[-1].filters.exclude_types == ["dresses"] and not calls[-1].filters.audience
        assert "dress" not in calls[-1].query
    for phrase in (
        "can you show some beauty products ?",
        "no saved tasks.. i need beauty products.. all fresh..",
        "can i have some moisturizers for men...",
    ):
        result = send(phrase)
        assert (
            result["action"] == "handoff"
            and result["handoff"]["targets"][0]["storefront_id"] == "beauty"
        )


def test_scent_requires_evidence_and_confirmation(shop, monkeypatch):
    _, _, _, calls, portal = shop
    client, _, _, _ = portal
    _, user = make_tester(portal, name="scent", grants=["beauty"])
    cid = conversation(client, user, "beauty").json()["id"]

    def search(self, req):
        calls.append(req)
        return {
            "query": req.query,
            "results": [],
            "filters_applied": req.filters.model_dump(mode="json"),
        }

    monkeypatch.setattr(ProductSearch, "search", search)

    def send(text):
        return send_portal_message(client, cid, user, text).json()["commerce"]

    assert send("can i have some moisturizers for men...")["action"] == "recommend"
    assert (
        send(
            "I hate fragrances.. Just show me only the products that are chemical free and no smell"
        )["action"]
        == "clarify"
    )
    assert len(calls) == 1
    assert send("yes please")["action"] == "recommend"
    assert calls[-1].filters.attributes["fragrance_free"] is True
    assert not calls[-1].concerns


@pytest.mark.parametrize(
    "prompt",
    [
        "everything except a dress please",
        "I'd like to browse anything but dresses",
        "no more dresses",
        "find me jackets without dresses",
    ],
)
def test_alternate_exclusions(prompt):
    from app.shopping_context import resolve_request

    result = resolve_request(ShoppingState(storefront_id="clothing"), prompt)
    assert result.exclude == ("dresses",)
    assert "dress" not in result.goal


def test_planner_clause_needs_full_quoted_evidence():
    from app.commerce_models import IntentPlan
    from app.shopping_context import grounded_request

    state = ShoppingState(storefront_id="clothing")
    clause = "only baby socks"
    plan = IntentPlan(
        intent="search",
        scope="shopping",
        shopping_clause=clause,
        evidence=clause,
        recommendation_requested=True,
    )
    assert (
        grounded_request(state, plan, "Sorry, I was thinking of only baby socks").audience == "baby"
    )
    for msg in (
        "not only baby socks",
        "only baby socks under $10",
        "find shirts",
        "only baby socks in blue",
    ):
        assert grounded_request(state, plan, msg) is None


@pytest.mark.parametrize(
    "prompt",
    [
        "baby shampoo",
        "show me baby blue jackets",
        "does this fit a newborn?",
        "no baby socks",
        "add the baby socks to the cart",
        "compare the two baby dresses",
    ],
)
def test_compound_and_ambiguous_goals_stay_with_planner(prompt):
    from app.shopping_context import resolve_request

    assert resolve_request(ShoppingState(storefront_id="clothing"), prompt) is None


def test_restore_previous_design_after_unverified_refinement(shop, monkeypatch):
    new, _, _, calls, _ = shop
    original = ProductSearch.search

    def search(self, req):
        response = original(self, req)
        if req.filters.designs_any == ["floral"]:
            response["results"] = []
        return response

    monkeypatch.setattr(ProductSearch, "search", search)
    send = new()
    assert send("only infant socks")["products"]
    assert send("only ruffles or flowers")["products"]
    assert not send("just flowers")["products"]
    assert send("yes please")["products"]
    assert calls[-1].filters.designs_any == ["floral", "frill"]
    assert calls[-1].filters.audience == "baby"


@pytest.mark.parametrize(
    "message",
    [
        "can we switch to beauty?",
        "could we move over to the beauty section please",
        "let’s go to beauty now",
    ],
)
def test_switch_section_never_opens_task_picker(shop, message):
    new, _, _, calls, _ = shop
    send = new()
    send("newborn socks")
    send("anything except dresses")
    result = send(message)
    assert result["action"] == "handoff"
    assert result["handoff"]["targets"][0]["storefront_id"] == "beauty"
    assert len(calls) == 2


def test_bare_section_request_does_not_drop_price_or_negation():
    from app.shopping_context import section_request

    assert section_request("no beauty products") is None
    assert section_request("show me beauty products for $50") is None


def test_filter_removal_is_not_hijacked_by_profile_and_profile_clear_keeps_memory(shop):
    from app.choice_memory import read_choices

    new, store, uid, calls, _ = shop
    send = new()
    assert send("turn on shopping memory")["memory_enabled"]
    send("Remember I prefer cotton")
    assert store.shopping_defaults(uid) == {"material": "cotton"}

    send("blue shirts size M")
    send("cotton")
    assert calls[-1].filters.attributes["color"] == "blue"
    assert calls[-1].filters.attributes["size"] == "M"
    assert calls[-1].filters.attributes["material"] == "cotton"

    send("remove color")
    assert "color" not in calls[-1].filters.attributes
    assert store.shopping_defaults(uid) == {"material": "cotton"}

    send("clear size")
    assert "size" not in calls[-1].filters.attributes

    send("clear material")
    assert "material" not in calls[-1].filters.attributes
    assert store.shopping_defaults(uid) == {"material": "cotton"}

    # Resetting current chat preferences never wipes account defaults or memory consent.
    reset = send("clear preferences")
    assert reset["action"] == "reset"
    assert store.shopping_defaults(uid) == {"material": "cotton"}

    # Explicitly forgetting the shopping profile clears defaults without erasing memory consent.
    send("forget my profile")
    assert not store.shopping_defaults(uid)
    with store.connect() as db:
        assert read_choices(db, uid, "clothing") is not None


def test_paused_browsing_resumes_on_yes_and_respects_no(shop):
    new, _, _, _, _ = shop
    send = new()
    send("show me shirts")
    assert send("pause suggestions")["preferences"]["browsing_paused"]
    # Non-product constraint while paused prompts to resume shopping.
    paused = send("under $40")
    assert paused["dialogue_act"] == "paused" and paused["preferences"]["browsing_paused"]
    still_paused = send("no thanks")
    assert (
        still_paused["dialogue_act"] == "paused" and still_paused["preferences"]["browsing_paused"]
    )
    resumed = send("yes")
    assert resumed["dialogue_act"] == "resume" and not resumed["preferences"].get("browsing_paused")


def test_budget_conflict_accepts_bare_range_and_footwear_audience_followup():
    from app.commerce_dialogue import prepare_dialogue
    from app.commerce_preparation import prepare_turn
    from app.search_models import ProductFilters

    state = ShoppingState(
        storefront_id="clothing",
        active_task_id=1,
        displayed_task_ids=[1],
        pending_kind="budget_conflict",
        pending_question="The minimum ($80) is higher than the maximum ($40). What price range should I use?",
        tasks=[ShoppingTask(id=1, query="shirts")],
    )
    turn = prepare_turn(
        {"id": "c1", "defaults": {}},
        state,
        [],
        "40-80",
        original_message=None,
        validated_plan=None,
        service_turn=False,
        fast_path=True,
    )
    assert turn.direct_reply is None and turn.message == "$40 to $80" and turn.plan is not None

    footwear = ShoppingState(
        storefront_id="footwear",
        active_task_id=1,
        displayed_task_ids=[1],
        tasks=[
            ShoppingTask(
                id=1,
                query="running shoes",
                filters=ProductFilters(
                    storefront_id="footwear",
                    domain="fashion",
                    family="footwear",
                    attributes={"department": "mens"},
                ),
            )
        ],
    )
    _, reply, _ = prepare_dialogue(
        footwear, "why are you showing men's shoes?", {"id": "c2", "defaults": {}}
    )
    assert reply["dialogue_act"] == "audience_question"
    assert "men’s collection is selected" in reply["reply"]
    followup = prepare_turn(
        {"id": "c2", "defaults": {}},
        footwear,
        [],
        "women",
        original_message=None,
        validated_plan=None,
        service_turn=False,
        fast_path=True,
    )
    assert followup.plan is not None
    assert followup.plan.changes[0].field == "attribute.department"
    assert followup.plan.changes[0].value == "womens"
