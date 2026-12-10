"""Literal preference evidence, browsing decisions, and constraint preservation."""

from decimal import Decimal

import pytest
from fastapi.testclient import TestClient
from support.commerce import Search, change, commerce, harness, new, plan

from app.commerce import IntentError, handle_turn
from app.commerce_models import IntentPlan, ShoppingState, ShoppingTask
from app.main import create_app
from app.product_search import ProductFilters


@pytest.mark.parametrize(
    "extracted",
    [
        change("need", "less chemical", "kess chemincal"),
        change("attribute.fragrance_free", True, "kess chemincal"),
        change("query", "gentle moisturizer", "kess chemincal"),
    ],
)
def test_reported_typo_followup_preserves_context_without_inventing_claims(tmp_path, extracted):
    first = "i need a prduct that lightens my face"
    followup = "something that is kess chemincal"
    plans = {
        first: plan("clarify", first, change("need", "lightens my face", "lightens my face")),
        followup: plan("refine", followup, extracted),
        "show options": plan("search", "show options"),
    }
    config, app, _ = harness(tmp_path, plans)
    with TestClient(app) as client:
        search = app.state.product_search = Search()
        session = new(client)
        commerce(client, session, first)
        result = commerce(client, session, followup)
        assert result["action"] == "clarify" and "ingredient" in result["reply"]
        task = result["preferences"]["tasks"][0]
        assert "lightens my face" in task["need"] and "kess chemincal" in task["need"]
        assert "less chemical" not in task["need"] and task["filters"]["attributes"] == {}
        assert not search.calls
        result = commerce(client, session, "show options")
        assert result["products"] and search.calls[-1].filters.family == "skin_care"
        assert "kess chemincal" in search.calls[-1].query
        expected = client.get(f"/conversations/{session}/preferences").json()
    with TestClient(create_app(config)) as restarted:
        assert restarted.get(f"/conversations/{session}/preferences").json() == expected


def test_model_paraphrase_stores_literal_preference_not_its_interpretation():
    message = "my skin feels tight after washing"
    proposal = IntentPlan.model_validate(
        plan("refine", message, change("need", "dry skin", message))
    )
    state, _ = handle_turn({}, proposal, message, Search().search)
    assert state.active().need == message
    assert state.active().needs[0].evidence == message


def test_repeated_wrapped_concern_is_not_duplicated():
    message = "i need a prduct that lightens my face"
    state = ShoppingState(tasks=[ShoppingTask(id=1, need="lightens my face")], active_task_id=1)
    state, _ = handle_turn(
        state.model_dump(),
        IntentPlan.model_validate(plan("refine", message, change("need", message, message))),
        message,
        Search().search,
    )
    assert len(state.active().needs) == 1


@pytest.mark.parametrize(
    "message",
    [
        "give me soem products with the above conditions",
        "what would you pick for me?",
        "anything matching what we discussed?",
        "okay go ahead",
        "I would like a few choices based on that",
        "give me products that are less chemical",
    ],
)
def test_semantic_browse_decision_uses_saved_concerns_without_magic_words(tmp_path, message):
    _, app, calls = harness(
        tmp_path, {message: plan("refine", message, recommendation_requested=True)}
    )
    with TestClient(app) as client:
        search = app.state.product_search = Search()
        session = new(client)
        state = ShoppingState(
            tasks=[
                ShoppingTask(
                    id=1,
                    need="lightens my face; kess chemincal",
                    filters=ProductFilters(max_price="20", brand="Acme"),
                )
            ],
            active_task_id=1,
            pending_kind="preference_detail",
            pending_question="Which ingredient do you mean? You can browse related listings.",
        )
        app.state.store.commit_commerce_turn(
            session, "something that is kess chemincal", state, {"reply": state.pending_question}, 0
        )
        result = commerce(client, session, message)
        assert result["action"] == "recommend" and result["products"]
        assert len(calls) == 1 and len(search.calls) == 1
        request = search.calls[0]
        assert "lightens my face" in request.query and "kess chemincal" in request.query
        assert request.filters.family == "skin_care" and request.filters.attributes == {}
        assert request.filters.max_price == Decimal("20") and request.filters.brand == "Acme"
        assert "recommendation_requested" in calls[0]["format"]["required"]
        assert (
            result["preferences"]["tasks"][0]["sources"]["query"]["source"]
            == "concern_guided_discovery"
        )


@pytest.mark.parametrize("query", ["", "moisturizer"])
@pytest.mark.parametrize(
    "message",
    [
        "Don't suggest products yet",
        "What does 'show options' do?",
        "Before you recommend anything, what does fragrance-free mean?",
        "What does under $20 mean?",
    ],
)
def test_semantic_refusal_or_discussion_does_not_trigger_keyword_retrieval(query, message):
    state = ShoppingState(
        tasks=[ShoppingTask(id=1, query=query, need="dry skin")],
        active_task_id=1,
        pending_kind="skin_profile",
    )
    search = Search()
    proposal = IntentPlan(intent="search", evidence=message, recommendation_requested=False)
    updated, result = handle_turn(state.model_dump(), proposal, message, search.search)
    assert result["action"] == "clarify" and not search.calls
    assert updated.active().query == query and updated.active().need == "dry skin"
    assert updated.active().filters == state.active().filters


def test_browse_decision_does_not_waive_unsupported_requirements():
    state = ShoppingState(
        tasks=[ShoppingTask(id=1, need="dry skin", unsupported=["delivery by tomorrow"])],
        active_task_id=1,
    )
    message = "give me something matching all that"
    search = Search()
    updated, result = handle_turn(
        state.model_dump(),
        IntentPlan(intent="search", evidence=message, recommendation_requested=True),
        message,
        search.search,
    )
    assert (
        result["action"] == "clarify" and updated.pending_kind == "unsupported" and not search.calls
    )
    assert updated.active().unsupported == ["delivery by tomorrow"]


def test_browse_decision_still_needs_enough_context_to_choose_a_category():
    message = "give me some options"
    search = Search()
    updated, result = handle_turn(
        {},
        IntentPlan(intent="search", evidence=message, recommendation_requested=True),
        message,
        search.search,
    )
    assert result["action"] == "clarify" and updated.active().query == "" and not search.calls


def test_concerns_wrapped_as_product_requests_still_use_one_task_and_validate_fields():
    state = ShoppingState(
        tasks=[
            ShoppingTask(
                id=1,
                query="skin care",
                need="lightens my face; kess chemincal",
                filters=ProductFilters(domain="beauty", family="skin_care"),
            )
        ],
        active_task_id=1,
    )
    message = "that lighten my face, reduce pimble, and so on"
    proposal = IntentPlan.model_validate(
        plan(
            "refine",
            message,
            recommendation_requested=False,
            requests=[
                {
                    "evidence": "lighten my face",
                    "changes": [change("query", "serum", "lighten my face")],
                },
                {
                    "evidence": "reduce pimble",
                    "changes": [change("need", "reduce pimble", "reduce pimble")],
                },
            ],
        )
    )
    search = Search()
    updated, result = handle_turn(state.model_dump(), proposal, message, search.search)
    assert result["action"] == "clarify" and not search.calls and len(updated.tasks) == 1
    assert "reduce pimble" in updated.active().need and updated.active().query == "skin care"
    invalid = IntentPlan.model_validate(
        plan(
            "refine",
            message,
            requests=[
                {
                    "evidence": "reduce pimble",
                    "changes": [change("brand", "Invented", "reduce pimble")],
                }
            ],
        )
    )
    with pytest.raises(IntentError):
        handle_turn(state.model_dump(), invalid, message, search.search)


@pytest.mark.parametrize("amount", ["$20", "20 USD", "USD 20", "20 dollars", "20$"])
def test_browsing_accepts_quoted_currency_format_without_relaxing_budget(amount):
    message = "oily skin, under $20, show me options"
    state = ShoppingState(
        tasks=[ShoppingTask(id=1, need="lightens my face; kess chemincal")], active_task_id=1
    )
    proposal = IntentPlan.model_validate(
        plan(
            "refine",
            message,
            change("max_price", amount, "under $20"),
            recommendation_requested=True,
        )
    )
    search = Search()
    updated, result = handle_turn(state.model_dump(), proposal, message, search.search)
    assert result["action"] == "recommend" and search.calls[-1].filters.max_price == Decimal(
        "19.99"
    )
    assert "lightens my face" in updated.active().need
    invalid = IntentPlan.model_validate(
        plan(
            "refine",
            message,
            change("max_price", "$200", "under $20"),
            recommendation_requested=True,
        )
    )
    with pytest.raises(IntentError):
        handle_turn(state.model_dump(), invalid, message, search.search)


def test_extracted_amounts_do_not_leave_budget_words_as_concerns():
    message = "shampoo under $15 and moisturizer under $25"
    proposal = IntentPlan.model_validate(
        plan(
            "search",
            message,
            requests=[
                {"evidence": "shampoo under $15", "changes": [change("max_price", "$15", "$15")]},
                {
                    "evidence": "moisturizer under $25",
                    "changes": [change("max_price", "$25", "$25")],
                },
            ],
        )
    )
    state, result = handle_turn({}, proposal, message, Search().search)
    assert result["action"] == "multi" and all(not task.need for task in state.tasks)
    assert [task.filters.max_price for task in state.tasks] == [Decimal("14.99"), Decimal("24.99")]


@pytest.mark.parametrize("product", ["lipstick", "razor blades", "handbag"])
def test_single_request_wrapper_is_validated_as_one_task(product):
    message = f"Recommend {product} under $25"
    proposal = IntentPlan.model_validate(
        plan(
            "search",
            message,
            recommendation_requested=True,
            requests=[{"evidence": message, "changes": [change("query", product, product)]}],
        )
    )
    search = Search()
    state, result = handle_turn({}, proposal, message, search.search)
    assert len(state.tasks) == 1 and state.active().query == product
    assert search.calls[-1].filters.max_price == Decimal("24.99")


@pytest.mark.parametrize("concern_value", ["dandruf", "dandruff"])
@pytest.mark.parametrize("amount", ["30", "30$"])
def test_shampoo_with_wrapped_concerns_is_one_request(tmp_path, concern_value, amount):
    message = "hair fall need a shampoo and dandruf under 30$"
    proposal = plan(
        "search",
        message,
        recommendation_requested=True,
        requests=[
            {
                "evidence": "hair fall need a shampoo",
                "changes": [
                    change("query", "shampoo", "shampoo"),
                    change("need", "hair fall", "hair fall"),
                ],
            },
            {
                "evidence": "dandruf under 30$",
                "changes": [
                    change("need", concern_value, "dandruf"),
                    change("max_price", amount, "under 30$"),
                ],
            },
        ],
    )
    _, app, calls = harness(tmp_path, {message: proposal})
    with TestClient(app) as client:
        search = app.state.product_search = Search()
        result = commerce(client, new(client), message)
        assert result["action"] == "recommend"
        assert len(calls) == len(search.calls) == 1
        tasks = result["preferences"]["tasks"]
        assert len(tasks) == 1 and tasks[0]["query"] == "shampoo"
        assert {item["value"] for item in tasks[0]["needs"]} == {"hair fall", "dandruf"}
        request = search.calls[0]
        assert request.filters.family == "hair_care"
        assert request.filters.max_price == Decimal("29.99")
        assert request.filters.attributes == {}
        assert "hair fall" in request.query and "dandruf" in request.query


@pytest.mark.parametrize(
    "extra",
    [
        {"evidence": "dandruff", "changes": []},
        {"evidence": "dandruf", "changes": [change("max_price", "30", "under 30$")]},
        {"evidence": "dandruf", "changes": [change("brand", "Invented", "dandruf")]},
    ],
)
def test_single_product_wrapper_recovery_keeps_evidence_validation(extra):
    message = "hair fall need a shampoo and dandruf under 30$"
    proposal = IntentPlan.model_validate(
        plan(
            "search",
            message,
            recommendation_requested=True,
            requests=[
                {"evidence": "shampoo", "changes": [change("query", "shampoo", "shampoo")]},
                extra,
            ],
        )
    )
    search = Search()
    with pytest.raises(IntentError):
        handle_turn({}, proposal, message, search.search)
    assert not search.calls


@pytest.mark.parametrize("recipient,department", [("adult women", "womens"), ("adult men", "mens")])
def test_explicit_recipient_omission_recovered_without_reasking(recipient, department):
    message = f"Recommend shoes for {recipient} under $75"
    proposal = IntentPlan(intent="search", evidence=message, recommendation_requested=True)
    search = Search()
    state, result = handle_turn({}, proposal, message, search.search)
    assert result["action"] == "recommend"
    assert state.active().recipient == recipient
    assert search.calls[-1].filters.attributes["department"] == department


def test_no_match_retains_impossible_budget_and_named_product():
    message = "Recommend a moisturizer under $0.01"
    state, result = handle_turn(
        {},
        IntentPlan(intent="clarify", evidence=message, recommendation_requested=True),
        message,
        Search().search,
    )
    assert result["action"] == "recommend" and not result["products"]
    assert "no moisturizer listings" in result["reply"]
    assert state.active().filters.max_price == Decimal("0.00")


def test_allergy_question_explains_limits_without_changing_saved_constraints():
    saved = ShoppingState(
        tasks=[ShoppingTask(id=1, query="moisturizer", filters=ProductFilters(max_price="20"))],
        active_task_id=1,
    )
    message = "Would these be guaranteed safe for my allergies?"
    state, result = handle_turn(
        saved.model_dump(), IntentPlan(intent="clarify", evidence=message), message, Search().search
    )
    assert "cannot guarantee allergy safety" in result["reply"]
    assert state.tasks == saved.tasks and state.pending_kind == "evidence_limit"


def test_facial_product_goal_is_kept_separately_from_soft_concerns():
    message = "Recommend a face moisturizer for dry skin"
    proposal = IntentPlan.model_validate(
        plan("search", message, change("query", "moisturizer", "moisturizer"))
    )
    search = Search()
    state, _ = handle_turn({}, proposal, message, search.search)
    assert search.calls[-1].product_goal == "face moisturizer"
    assert "dry skin" in search.calls[-1].concerns


@pytest.mark.parametrize("domain,family", [("beauty", "apparel"), ("apparel", "mens")])
def test_product_mapping_repairs_model_taxonomy_codes(domain, family):
    message = "Recommend a cotton shirt with pockets for adult men under $30"
    proposal = IntentPlan.model_validate(
        plan(
            "search",
            message,
            change("query", "cotton shirt", "cotton shirt"),
            change("need", "with pockets", "with pockets"),
            change("domain", domain, "shirt"),
            change("family", family, "men"),
        )
    )
    search = Search()
    state, _ = handle_turn({}, proposal, message, search.search)
    assert state.active().filters.domain == "fashion" and state.active().filters.family == "apparel"
    assert search.calls[-1].product_goal == "cotton shirt with pockets"


def test_explicit_definition_resolves_vague_preference_with_audit_evidence():
    from app.commerce_models import Concern

    saved = ShoppingState(
        tasks=[
            ShoppingTask(
                id=1,
                query="skin care",
                need="brighten my face; less chemical",
                needs=[
                    Concern(value="brighten my face", evidence="brighten my face"),
                    Concern(value="less chemical", evidence="less chemical"),
                ],
            )
        ],
        active_task_id=1,
        pending_kind="preference_detail",
    )
    message = "I mean fragrance-free, show me products"
    proposal = IntentPlan(intent="search", evidence=message, recommendation_requested=True)
    state, _ = handle_turn(saved.model_dump(), proposal, message, Search().search)
    assert state.active().need == "brighten my face"
    assert state.active().filters.attributes["fragrance_free"] is True
    assert state.active().sources["resolved_preference"]["evidence"] == message


def test_model_comparator_arithmetic_is_accepted_only_when_code_reproduces_it():
    message = "moisturizer under $10"
    proposal = IntentPlan.model_validate(
        plan("search", message, change("max_price", "9.99", "under $10"))
    )
    state, _ = handle_turn({}, proposal, message, Search().search)
    assert state.active().filters.max_price == Decimal("9.99")
    proposal = IntentPlan.model_validate(
        plan("search", message, change("max_price", "8.99", "under $10"))
    )
    with pytest.raises(IntentError):
        handle_turn({}, proposal, message, Search().search)


def test_empty_search_labels_previous_products_before_comparison():
    message = "moisturizer under $20"
    state, _ = handle_turn(
        {}, IntentPlan(intent="search", evidence=message), message, Search().search
    )
    assert state.active().shown
    message = "Under $0.01 instead"
    state, _ = handle_turn(
        state.model_dump(), IntentPlan(intent="refine", evidence=message), message, Search().search
    )
    assert state.active().shown
    message = "Compare the first two"
    state, result = handle_turn(
        state.model_dump(), IntentPlan(intent="compare", evidence=message), message, Search().search
    )
    assert (
        result["action"] == "compare"
        and "not confirmed to match your current requirements" in result["reply"]
    )
