"""Shopping requirement validation, literal evidence, and rejection recovery."""

from decimal import Decimal

import pytest
from fastapi.testclient import TestClient
from support.catalog import product
from support.commerce import Search, change, commerce, harness, new, plan, send

from app.commerce import handle_turn, number_text
from app.commerce_models import IntentPlan, ShoppingState, ShoppingTask
from app.product_search import ProductFilters


@pytest.mark.parametrize(
    "bad_change",
    [
        change("max_price", None, "moisturizer"),
        change("max_price", "10", "moisturizer"),
        change("brand", "Invented", "moisturizer"),
        change("family", True, "moisturizer"),
        change("domain", True, "moisturizer"),
        change("need", "eczema", "moisturizer"),
        change("attribute.fragrance_free", True, "unscented"),
        change("attribute.fragrance_free", False, "unscented"),
        change("query", "moisturizer for acne", "moisturizer"),
    ],
)
def test_untrusted_extraction_cannot_invent_or_remove_preferences(tmp_path, bad_change):
    message = "moisturizer unscented"
    _, app, _ = harness(tmp_path, {message: plan("search", message, bad_change)})
    with TestClient(app) as client:
        search = app.state.product_search = Search()
        session = new(client)
        result = commerce(client, session, message)
        assert result["action"] == "clarify" and result["validation_recovered"]
        assert not search.calls
        assert len(client.get(f"/conversations/{session}/messages").json()["messages"]) == 2
        saved = client.get(f"/conversations/{session}/preferences").json()
        assert saved["state_version"] == 1 and saved["preferences"]["tasks"] == []


@pytest.mark.parametrize(
    "output",
    [
        "not json",
        '{"intent":"search","intent":"reset","evidence":"moisturizer"}',
        '{"intent":"search","evidence":"moisturizer","unknown":true}',
    ],
)
def test_malformed_plan_recovers_to_clarification_without_preferences(tmp_path, output):
    _, app, _ = harness(tmp_path, {"moisturizer": output})
    with TestClient(app) as client:
        session = new(client)
        result = send(client, session, "moisturizer")
        assert result.status_code == 200
        assert result.json()["commerce"]["validation_recovered"]
        assert result.json()["commerce"]["intent_attempts"] == 2
        saved = client.get(f"/conversations/{session}/preferences").json()
        assert saved["state_version"] == 1 and saved["preferences"]["tasks"] == []


def test_unsupported_requirement_needs_explicit_relaxation(tmp_path):
    message, yes = "moisturizer in stock under 500 INR", "yes"
    _, app, _ = harness(
        tmp_path,
        {
            message: plan(
                "search",
                message,
                change("query", "moisturizer", "moisturizer"),
                change("max_price", "500", "under 500 INR"),
            ),
            yes: plan("refine", yes),
        },
    )
    with TestClient(app) as client:
        search = app.state.product_search = Search()
        session = new(client)
        blocked = commerce(client, session, message)
        assert blocked["action"] == "clarify" and "cannot verify" in blocked["reply"]
        assert not search.calls
        assert commerce(client, session, yes)["products"]
        # The INR amount was never treated as a USD maximum.
        assert search.calls[-1].filters.max_price is None


def test_word_numbers_and_negative_amounts():
    assert number_text("under twenty-five dollars") == "under 25 dollars"
    assert number_text("under -20 dollars") == "under -20 dollars"
    message = "moisturizer under twenty dollars"
    saved, _ = handle_turn(
        {},
        IntentPlan.model_validate(
            plan("search", message, change("query", "moisturizer", "moisturizer"))
        ),
        message,
        Search().search,
    )
    assert saved.active().filters.max_price == Decimal("19.99")


@pytest.mark.parametrize(
    "message,field,value,evidence",
    [
        ("Not fragrance-free", "attribute.fragrance_free", True, "fragrance-free"),
        ("Avoid Acme", "brand", "Acme", "Acme"),
        ("Not red", "attribute.color", "red", "red"),
        ("Don't remove my budget", "max_price", None, "Don't remove my budget"),
        ("US size 8", "attribute.size", "8", "8"),
    ],
)
def test_negation_and_sizing_system_cannot_be_lost(tmp_path, message, field, value, evidence):
    _, app, _ = harness(
        tmp_path, {message: plan("refine", message, change(field, value, evidence))}
    )
    with TestClient(app) as client:
        session = new(client)
        state = ShoppingState(
            tasks=[
                ShoppingTask(
                    id=1,
                    query="moisturizer",
                    filters=ProductFilters(
                        max_price="20",
                        brand="Acme",
                        attributes={"fragrance_free": True, "color": "red", "size": "8"},
                    ),
                )
            ],
            active_task_id=1,
        )
        app.state.store.commit_commerce_turn(session, "initial", state, {"reply": "saved"}, 0)
        result = commerce(client, session, message)
        assert result["action"] == "clarify" and result["validation_recovered"]
        saved = client.get(f"/conversations/{session}/preferences").json()
        assert saved["state_version"] == 2
        assert saved["preferences"]["tasks"][0]["filters"] == state.active().filters.model_dump(
            mode="json"
        )


def test_partial_reset_instruction_cannot_erase_all_requirements(tmp_path):
    message = "Forget my budget"
    _, app, _ = harness(tmp_path, {message: plan("reset", message)})
    with TestClient(app) as client:
        session = new(client)
        assert commerce(client, session, message)["validation_recovered"]


def test_inherited_restatement_keeps_original_source_and_is_not_a_new_change():
    original = {"value": "dry skin", "evidence": "I have dry skin", "source": "user"}
    state = ShoppingState(
        tasks=[ShoppingTask(id=1, need="dry skin", sources={"need": original})], active_task_id=1
    )
    message = "Show me a moisturizer"
    proposal = IntentPlan.model_validate(
        plan(
            "search",
            message,
            change("query", "moisturizer", "moisturizer"),
            change("need", "dry skin", "dry skin"),
        )
    )
    state, result = handle_turn(state.model_dump(), proposal, message, Search().search)
    assert result["products"] and state.active().sources["need"] == original
    assert all(change.field != "need" for change in proposal.changes)


def test_literal_goal_recovery_and_missing_concern_evidence():
    message = "Now I also need a shirt"
    proposal = IntentPlan(intent="new_task", evidence=message)
    state, result = handle_turn({}, proposal, message, Search().search)
    assert state.active().query == "shirt" and result["action"] == "recommend"
    message = "moisturizer"
    proposal = IntentPlan.model_validate(plan("search", message, change("query", message, message)))
    row = product()
    row["listing_evidence"] = [{"text": "Example moisturizer", "field": "/title"}]
    state = ShoppingState(tasks=[ShoppingTask(id=1, need="dry skin")], active_task_id=1)
    _, result = handle_turn(state.model_dump(), proposal, message, lambda _: {"results": [row]})
    assert any(
        "do not explicitly confirm suitability" in text
        for text in result["products"][0]["why_recommended"]
    )


def test_legacy_concern_and_required_filters_survive_multi_need_update():
    state = ShoppingState(
        tasks=[
            ShoppingTask(
                id=1,
                query="moisturizer",
                need="dry skin",
                filters=ProductFilters(
                    max_price="20", brand="Acme", attributes={"fragrance_free": True}
                ),
                sources={"need": {"value": "dry skin", "evidence": "dry skin", "source": "user"}},
            )
        ],
        active_task_id=1,
    )
    message = "also dark spots and uneven skin tone"
    proposal = IntentPlan.model_validate(
        plan(
            "refine",
            message,
            change("need", "dark spots", "dark spots"),
            change("need", "uneven skin tone", "uneven skin tone"),
        )
    )
    search = Search()
    state, _ = handle_turn(state.model_dump(), proposal, message, search.search)
    assert [item.value for item in state.active().needs] == [
        "dry skin",
        "dark spots",
        "uneven skin tone",
    ]
    assert state.active().needs[0].evidence == "dry skin"
    assert search.calls[-1].filters.max_price == Decimal("20")
    assert search.calls[-1].filters.brand == "Acme"
    assert search.calls[-1].filters.attributes == {"fragrance_free": True}


def test_multi_need_validation_still_rejects_invented_evidence_atomically(tmp_path):
    message = "lighten my face and reduce pimble"
    _, app, _ = harness(
        tmp_path,
        {
            message: plan(
                "clarify",
                message,
                change("need", "lighten my face", "lighten my face"),
                change("need", "cure eczema", "cure eczema"),
            )
        },
    )
    with TestClient(app) as client:
        session = new(client)
        assert commerce(client, session, message)["validation_recovered"]
        assert (
            client.get(f"/conversations/{session}/preferences").json()["preferences"]["tasks"] == []
        )
        assert len(client.get(f"/conversations/{session}/messages").json()["messages"]) == 2


def test_removing_one_concern_does_not_clear_the_others():
    message = "dry skin and dark spots"
    proposal = IntentPlan.model_validate(
        plan(
            "clarify",
            message,
            change("need", "dry skin", "dry skin"),
            change("need", "dark spots", "dark spots"),
        )
    )
    state, _ = handle_turn({}, proposal, message, Search().search)
    message = "remove my dark spots concern"
    proposal = IntentPlan.model_validate(plan("refine", message, change("need", None, message)))
    state, _ = handle_turn(state.model_dump(), proposal, message, Search().search)
    assert [item.value for item in state.active().needs] == ["dry skin"]


def test_conflicting_scalar_filters_are_still_rejected(tmp_path):
    message = "under $20 or under $30"
    _, app, _ = harness(
        tmp_path,
        {
            message: plan(
                "refine",
                message,
                change("max_price", "20", "under $20"),
                change("max_price", "30", "under $30"),
            )
        },
    )
    with TestClient(app) as client:
        session = new(client)
        assert commerce(client, session, message)["validation_recovered"]
        assert (
            client.get(f"/conversations/{session}/preferences").json()["preferences"]["tasks"] == []
        )


def test_one_repair_attempt_revalidates_without_saving_partial_state(tmp_path):
    message = "moisturizer under $20"
    answers = [
        plan(
            "search",
            message,
            change("query", "moisturizer", "moisturizer"),
            change("brand", "Invented", "moisturizer"),
        ),
        plan("search", message, change("query", "moisturizer", "moisturizer")),
    ]
    _, app, calls = harness(tmp_path, {message: answers})
    with TestClient(app) as client:
        search = app.state.product_search = Search()
        session = new(client)
        result = commerce(client, session, message)
        assert result["intent_attempts"] == 2 and len(calls) == 2 and len(search.calls) == 1
        assert any(
            "Validation feedback" in item["content"]
            for item in calls[-1]["messages"]
            if item["role"] == "system"
        )
        assert result["preferences"]["tasks"][0]["filters"]["brand"] is None
        assert search.calls[-1].filters.max_price == Decimal("19.99")
        assert len(client.get(f"/conversations/{session}/messages").json()["messages"]) == 2
        assert client.get(f"/conversations/{session}/preferences").json()["state_version"] == 1


def test_repeated_concern_wrongly_labelled_reset_preserves_task():
    message = "lighten my face, reduce pimble"
    state, _ = handle_turn(
        {},
        IntentPlan.model_validate(
            plan(
                "clarify",
                message,
                change("need", "lighten my face", "lighten my face"),
                change("need", "reduce pimble", "reduce pimble"),
            )
        ),
        message,
        Search().search,
    )
    state.active().filters.max_price = Decimal("20")
    proposal = IntentPlan(intent="reset", evidence=message)
    state, result = handle_turn(state.model_dump(), proposal, message, Search().search)
    assert result["action"] == "clarify" and len(state.tasks) == 1
    assert len(state.active().needs) == 2 and state.active().filters.max_price == Decimal("20")


def test_profile_answer_ignores_old_subspan_restatements_and_inferred_taxonomy():
    message = "lighten my face and reduce pimble"
    state, _ = handle_turn(
        {},
        IntentPlan.model_validate(plan("clarify", message, change("need", message, message))),
        message,
        Search().search,
    )
    message = "oily skin under $20 show options"
    proposal = IntentPlan.model_validate(
        plan(
            "refine",
            message,
            change("need", "lighten my face", "lighten my face"),
            change("domain", "beauty", "oily skin"),
            change("family", "skin_care", "oily skin"),
        )
    )
    search = Search()
    state, result = handle_turn(state.model_dump(), proposal, message, search.search)
    assert result["action"] == "recommend" and search.calls[-1].filters.domain == "beauty"
    assert search.calls[-1].filters.family == "skin_care" and search.calls[
        -1
    ].filters.max_price == Decimal("19.99")
    assert state.active().needs[0].value == "lighten my face and reduce pimble"
    assert state.active().sources["domain"]["source"] == "concern_guided_discovery"


def test_ambiguous_concern_removal_with_exception_keeps_all_until_clarified():
    message = "dry skin and dark spots"
    state, _ = handle_turn(
        {},
        IntentPlan.model_validate(
            plan(
                "clarify",
                message,
                change("need", "dry skin", "dry skin"),
                change("need", "dark spots", "dark spots"),
            )
        ),
        message,
        Search().search,
    )
    message = "remove all concerns except dry skin"
    state, result = handle_turn(
        state.model_dump(),
        IntentPlan.model_validate(plan("refine", message, change("need", None, message))),
        message,
        Search().search,
    )
    assert result["action"] == "clarify" and {item.value for item in state.active().needs} == {
        "dry skin",
        "dark spots",
    }


def test_task_scoped_filter_edits_and_budget_interruption_preserve_other_fields():
    from app.commerce_intent import budget_refinement_plan, direct_plan

    first = ShoppingTask(
        id=1,
        query="black running shoes",
        filters=ProductFilters(max_price="99.99", attributes={"size": "US 9", "color": "black"}),
    )
    state = ShoppingState(tasks=[first], active_task_id=1)
    search = Search()
    message = "Wait, under $50, same size"
    state, _ = handle_turn(
        state.model_dump(), budget_refinement_plan(state, message), message, search.search
    )
    assert state.active().filters.max_price == Decimal("49.99")
    state.tasks.append(ShoppingTask(id=2, query="boots", filters=ProductFilters(max_price=80)))
    state.active_task_id = 2
    for text, color in [
        ("For task 1, remove color", None),
        ("For task 1, set color to black", "black"),
    ]:
        state, _ = handle_turn(state.model_dump(), direct_plan(text), text, search.search)
        assert search.calls[-1].product_goal == "running shoes"
        assert search.calls[-1].filters.attributes.get("color") == color
        assert search.calls[-1].filters.attributes["size"] == "US 9"
        assert state.active().filters.max_price == Decimal("49.99")
        assert state.tasks[1].filters.max_price == 80
    for text, amount in [
        ("For task 1, set maximum price to $39.99", Decimal("39.99")),
        ("For task 1, remove maximum price", None),
    ]:
        state, _ = handle_turn(state.model_dump(), direct_plan(text), text, search.search)
        assert search.calls[-1].filters.max_price == amount
        assert search.calls[-1].filters.attributes == {"size": "US 9", "color": "black"}


@pytest.mark.parametrize(
    ("evidence", "value", "valid"),
    [
        ("US size 9", "US 9", True),
        ("size 9 UK", "UK 9", True),
        ("EU size 39.5", "39.5 EU", True),
        ("US size 9", "US 9.5", False),
        ("US 9.5", "US 9", False),
        ("US size 9.", "US 9", True),
        ("US size 9", "UK 9", False),
        ("not US size 9", "US 9", False),
    ],
)
def test_shopping_size_evidence_preserves_literal_system_and_number(evidence, value, valid):
    from app.commerce_errors import IntentError
    from app.commerce_preferences import apply_changes

    task = ShoppingTask(id=1, query="running shoes")
    message = "Running shoes, " + evidence
    proposal = IntentPlan.model_validate(
        plan("refine", message, change("attribute.size", value, evidence))
    )
    if valid:
        apply_changes(task, proposal, message)
        assert task.filters.attributes["size"] == value
    else:
        with pytest.raises(IntentError):
            apply_changes(task, proposal, message)
