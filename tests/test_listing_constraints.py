"""Cross-section continuity, evidence completeness, and actual SQL eligibility."""

from decimal import Decimal

import pytest
from fastapi.testclient import TestClient
from psycopg.types.json import Jsonb
from pydantic import ValidationError
from support.commerce import change, commerce, harness, plan

from app.catalog import connect_database
from app.commerce_errors import IntentError
from app.commerce_models import IntentPlan, ShoppingState, ShoppingTask
from app.commerce_preferences import apply_changes
from app.commerce_storefront import route_request
from app.search_filters import filter_sql
from app.search_models import ProductFilters
from app.shopping_context import resolve_request


class Recorder:
    def __init__(self):
        self.calls = []

    def search(self, request):
        self.calls.append(request)
        return dict(
            results=[],
            eligible_products=0,
            query=request.query,
            filters_applied=request.filters.model_dump(mode="json"),
        )


def open_session(app, client, scope, goal=None, family=None, **filters):
    session = client.post(
        "/conversations", json={"mode": "commerce", "storefront_id": scope}
    ).json()["id"]
    if goal:
        task = ShoppingTask(
            id=1, query=goal, filters=ProductFilters(storefront_id=scope, family=family, **filters)
        )
        state = ShoppingState(
            storefront_id=scope, tasks=[task], active_task_id=1, displayed_task_ids=[1]
        )
        app.state.store.commit_commerce_turn(session, "initial", state, {"reply": "saved"}, 0)
    return session


def test_newborn_pattern_correction_and_explicit_removal(tmp_path):
    _, app, model = harness(tmp_path, {})
    with TestClient(app) as client:
        app.state.product_search = search = Recorder()
        cid = open_session(app, client, "clothing")

        def send(text):
            c = commerce(client, cid, text)
            assert c["action"] == "recommend" and not c.get("validation_recovered")
            return search.calls[-1].filters

        assert send("show me newborn clothing under $24").audience == "newborn"
        f = send("Just socks in polka dots")
        assert search.calls[-1].product_goal == "socks"
        assert f.listing_terms == [["polka dots"]] and f.max_price == Decimal("23.99")
        assert send("only the cotton ones").attributes["material"] == "cotton"
        assert send("without pom poms").excluded_terms == ["pom poms"]
        assert send("replace polka dots with pinstripes").listing_terms == [["pinstripes"]]
        f = send("drop the pinstripes filter")
        assert not f.listing_terms and f.excluded_terms == ["pom poms"] and f.audience == "newborn"
        assert f.max_price == Decimal("23.99") and f.attributes["material"] == "cotton"
        assert not model


@pytest.mark.parametrize(
    "section,family,goal,detail,other",
    [
        ("clothing", "apparel", "socks", "polka dots", "sequins"),
        ("footwear", "footwear", "boots", "side zippers", "laces"),
        ("beauty", "skin_care", "moisturizers", "pump dispenser", "glitter"),
        ("fashion", "bags", "backpack", "magnetic closure", "tassels"),
    ],
)
def test_same_edit_across_sections(tmp_path, section, family, goal, detail, other):
    _, app, calls = harness(tmp_path, {})
    with TestClient(app) as client:
        app.state.product_search = search = Recorder()
        cid = open_session(app, client, section, goal, family, max_price="31.00")
        for text in [f"only the ones with {detail}", f"without {other}", "under $20 instead"]:
            assert commerce(client, cid, text)["action"] == "recommend"
        req = search.calls[-1]
        assert req.filters.family == family and req.product_goal == goal
        assert req.filters.max_price == Decimal("19.99")
        assert req.filters.listing_terms == [[detail]] and req.filters.excluded_terms == [other]
        assert not calls


def test_explicit_budget_for_unrelated_task_keeps_source_untouched(tmp_path):
    _, app, _ = harness(tmp_path, {})
    with TestClient(app) as client:
        app.state.product_search = search = Recorder()
        cid = open_session(
            app,
            client,
            "beauty",
            "moisturizers",
            "skin_care",
            attributes={"fragrance_free": True},
            max_price="42.00",
            listing_terms=[["pump"]],
        )
        c = commerce(client, cid, "show me shampoo instead, same budget")
        assert c["action"] == "recommend"
        req = search.calls[-1]
        assert req.product_goal == "shampoo" and req.filters.family == "hair_care"
        assert (
            req.filters.max_price == 42
            and not req.filters.attributes
            and not req.filters.listing_terms
        )
        assert len(c["preferences"]["tasks"]) == 2 and c["preferences"]["tasks"][0]["filters"][
            "listing_terms"
        ] == [["pump"]]


def test_handoff_carries_only_the_explicitly_requested_price():
    task = ShoppingTask(
        id=1,
        query="shirts",
        filters=ProductFilters(
            max_price="24.99", attributes={"size": "XL"}, listing_terms=[["pinstripes"]]
        ),
    )
    state = ShoppingState(storefront_id="clothing", tasks=[task], active_task_id=1)
    for text in ["show me boots", "show me boots with the same budget"]:
        p = IntentPlan(intent="search", evidence=text, recommendation_requested=True)
        _, res = route_request(state, p, text)
        target = res["handoff"]["targets"][0]
        assert target["storefront_id"] == "footwear"
        assert ("24.99" in target["message"]) == ("same" in text)
        assert not any(x in target["message"] for x in ["pinstripes", "XL"])


def test_planner_omitted_constraint_is_recovered_from_latest_message(tmp_path):
    msg = "The trouble is visibility on my commute, so please narrow those down to the ones with reflective piping"
    _, app, calls = harness(
        tmp_path, {msg: plan("new_task", msg, scope="shopping", recommendation_requested=True)}
    )
    with TestClient(app) as client:
        app.state.product_search = search = Recorder()
        cid = open_session(
            app, client, "footwear", "sneakers", "footwear", attributes={"size": "9"}, max_price=60
        )
        c = commerce(client, cid, msg)
        assert calls and c["action"] == "recommend" and len(c["preferences"]["tasks"]) == 1
        assert search.calls[-1].filters.listing_terms == [["reflective piping"]]
        assert search.calls[-1].filters.attributes["size"] == "9"


@pytest.mark.parametrize(
    "text,field,phrase,valid",
    [
        ("A concealed hem is essential", "require_listing", "concealed hem", True),
        ("only with pleats", "require_listing", "silk", False),
        ("without leather", "require_listing", "leather", False),
        ("with suede", "exclude_listing", "suede", False),
        ("avoid leather", "exclude_listing", "leather", True),
        ("must have a pump", "require_listing", "pump", True),
        ("fragrance free only", "require_listing", "fragrance free", False),
    ],
)
def test_model_proposals_must_be_grounded(text, field, phrase, valid):
    task = ShoppingTask(id=1, query="shoes")
    p = IntentPlan.model_validate(
        plan("refine", text, change(field, phrase, text), recommendation_requested=True)
    )
    if not valid:
        with pytest.raises(IntentError):
            apply_changes(task, p, text, storefront_id="footwear")
    else:
        apply_changes(task, p, text, storefront_id="footwear")
        assert task.filters.listing_terms == [[phrase]] or task.filters.excluded_terms == [phrase]


def test_ambiguous_and_transactional_turns_are_not_single_edits():
    state = ShoppingState(
        storefront_id="fashion", active_task_id=1, tasks=[ShoppingTask(id=1, query="bags")]
    )
    for msg in [
        "add those with zippers to the cart",
        "does this have a buckle?",
        "compare those with buckles",
        "I like those with buckles",
        "don't show any more",
    ]:
        assert resolve_request(state, msg) is None
    state.displayed_task_ids = [1, 2]
    assert resolve_request(state, "only those with zippers") is None


@pytest.mark.parametrize(
    "title,attr,eligible",
    [
        ("Polka-dot newborn sock with grips", {}, True),
        ("Stars socks with grips", {}, True),
        ("Stars printed socks", {}, False),
        ("Floral socks with grips", {}, False),
        ("Polka dots with grips and a bow", {}, False),
        ("Infant socks with no grips", {"pattern": {"value": "polka dots"}}, False),
        ("Infant socks with grips", {"pattern": {"value": "polka dots"}}, True),
        ("Infant socks with grips", {"pattern": {"field": "stars", "value": "plain"}}, False),
        ("Infant socks with grips", {"pattern": {"value": "starship"}}, False),
    ],
)
def test_sql_any_all_exclusion_and_negation(scratch_database, title, attr, eligible):
    filters = ProductFilters(
        listing_terms=[["polka dots", "stars"], ["grips"]], excluded_terms=["bows"]
    )
    suffix, params = filter_sql(filters)
    with connect_database(scratch_database) as db:
        count = db.execute(
            "SELECT count(*) FROM (SELECT %s::text title, %s::jsonb attributes, '{}'::jsonb document) p WHERE true"
            + suffix,
            [title, Jsonb(attr), *params],
        ).fetchone()[0]
    assert bool(count) == eligible


@pytest.mark.parametrize("invalid", [".*", "abc|def", "abc\0def", "a" * 71, "()"])
def test_regex_and_invalid_phrases_are_rejected(invalid):
    with pytest.raises(ValidationError):
        ProductFilters(listing_terms=[[invalid]])


def test_real_journey_contract_on_empty_catalogue(tmp_path):
    from scripts.check_context_retention import check

    _, app, calls = harness(tmp_path, {})
    with TestClient(app) as client:
        app.state.product_search = Recorder()
        check(client)
        assert not calls


def test_conflicting_edit_clarifies_without_dropping_saved_requirements(tmp_path):
    _, app, _ = harness(tmp_path, {})
    with TestClient(app) as client:
        app.state.product_search = search = Recorder()
        cid = open_session(
            app, client, "fashion", "backpacks", "bags", max_price=20, listing_terms=[["buckles"]]
        )
        answer = commerce(client, cid, "without buckles")
        assert answer["action"] == "clarify" and not search.calls
        f = answer["preferences"]["tasks"][0]["filters"]
        assert f["listing_terms"] == [["buckles"]] and not f.get("excluded_terms")
        result = commerce(client, cid, "zippers instead of buckles")
        assert result["action"] == "recommend"
        assert (
            search.calls[-1].filters.listing_terms == [["zippers"]]
            and search.calls[-1].filters.max_price == 20
        )


def test_partial_pattern_cannot_discard_second_feature(tmp_path):
    _, app, _ = harness(tmp_path, {})
    with TestClient(app) as client:
        app.state.product_search = search = Recorder()
        cid = open_session(app, client, "clothing", "socks", "apparel", audience="baby")
        c = commerce(client, cid, "only baby socks with ruffles and embroidery")
        assert c["action"] == "recommend"
        filters = search.calls[-1].filters
        assert (
            filters.listing_terms == [["embroidery"]]
            and filters.designs_any == ["frill"]
            and filters.audience == "baby"
        )


def test_provider_uses_saved_filter_names_without_authority_to_clear():
    task = ShoppingTask(
        id=1, query="boots", filters=ProductFilters(max_price=70, listing_terms=[["zippers"]])
    )
    msg = "Narrow it down to ones with rubber soles"
    proposal = IntentPlan.model_validate(
        plan(
            "refine",
            msg,
            change("listing_terms", ["rubber soles"], "rubber soles"),
            recommendation_requested=True,
        )
    )
    apply_changes(task, proposal, msg, storefront_id="footwear")
    assert task.filters.listing_terms == [["zippers"], ["rubber soles"]]
    for value in [[], ["heels", "wedges"], [["heels"]]]:
        with pytest.raises(ValidationError):
            IntentPlan.model_validate(plan("refine", msg, change("listing_terms", value, msg)))
    for command in [
        "Drop just that requirement",
        "Do not drop zippers",
        "remove everything except zippers",
        "keep zippers but drop rubber soles",
    ]:
        proposal = IntentPlan.model_validate(
            plan(
                "refine",
                command,
                change("remove_listing", "zippers", command),
                recommendation_requested=True,
            )
        )
        with pytest.raises(IntentError):
            apply_changes(task, proposal, command, storefront_id="footwear")
    command = "Please remove zippers"
    proposal = IntentPlan.model_validate(
        plan(
            "refine",
            command,
            change("remove_listing", "zippers", command),
            recommendation_requested=True,
        )
    )
    apply_changes(task, proposal, command, storefront_id="footwear")
    assert task.filters.listing_terms == [["rubber soles"]] and task.filters.max_price == 70


def test_planner_cannot_narrow_an_or_expression_to_one_alternative():
    msg = "I need jackets with buckles or snaps"
    p = IntentPlan.model_validate(
        plan(
            "refine",
            msg,
            change("require_listing", "buckles", "with buckles"),
            recommendation_requested=True,
        )
    )
    task = ShoppingTask(id=1, query="jackets")
    apply_changes(task, p, msg, storefront_id="clothing")
    assert task.filters.listing_terms == [["buckles", "snaps"]]


def test_reactions_and_optional_remarks_are_not_mandatory():
    msg = "Ideally something with side zippers"
    p = IntentPlan.model_validate(plan("refine", msg, recommendation_requested=True))
    task = ShoppingTask(id=1, query="boots")
    apply_changes(task, p, msg, storefront_id="footwear")
    assert not task.filters.listing_terms


@pytest.mark.parametrize(
    "phrase",
    [
        "a rubber sole is an absolute must for me",
        "reflective piping is mandatory",
        "a magnetic clasp is essential",
        "detachable straps are non-negotiable",
    ],
)
def test_planner_cannot_demote_a_required_feature(phrase):
    text = "For commuting, " + phrase + ". Could you narrow those down?"
    feature = phrase.split(" is ")[0].split(" are ")[0].removeprefix("a ")
    p = IntentPlan.model_validate(
        plan("refine", text, change("need", feature, feature), recommendation_requested=True)
    )
    task = ShoppingTask(
        id=1, query="boots", filters=ProductFilters(max_price=50, listing_terms=[["buckles"]])
    )
    apply_changes(task, p, text, storefront_id="footwear")
    assert task.filters.listing_terms == [["buckles"], [feature]] and task.filters.max_price == 50
    assert not task.needs


@pytest.mark.parametrize(
    "description,expected",
    [("Rubber sole", True), ("Synthetic sole", False), ("Without a rubber sole", False)],
)
def test_listing_feature_bullets_are_evidence(scratch_database, description, expected):
    suffix, params = filter_sql(ProductFilters(listing_terms=[["rubber soles"]]))
    with connect_database(scratch_database) as db:
        n = db.execute(
            "SELECT count(*) FROM (SELECT 'Boots' title, '{}'::jsonb attributes, %s::jsonb document) p WHERE true"
            + suffix,
            [Jsonb({"content": {"features": [description]}}), *params],
        ).fetchone()[0]
    assert bool(n) == expected


def test_natural_feature_corrections_gift_and_handoff(tmp_path):
    _, app, model = harness(tmp_path, {})
    with TestClient(app) as client:
        app.state.product_search = search = Recorder()
        cid = open_session(
            app,
            client,
            "footwear",
            "boots",
            "footwear",
            max_price="69.99",
            listing_terms=[["zippers"]],
            attributes={"color": "black"},
        )
        commerce(client, cid, "Only ones with rubber soles too")
        assert search.calls[-1].filters.listing_terms == [["zippers"], ["rubber soles"]]
        count = len(search.calls)
        repeated = commerce(client, cid, "with rubber soles instead of rubber soles too")
        assert repeated["action"] == "answer" and "rubber soles" in repeated["reply"]
        assert len(search.calls) == count
        commerce(client, cid, "Actually zippers aren't a must, keep everything else")
        f = search.calls[-1].filters
        assert f.listing_terms == [["rubber soles"]] and f.attributes == {"color": "black"}
        c = commerce(client, cid, "What about sandals for my sister at the same budget?")
        task = c["preferences"]["tasks"][-1]
        assert task["recipient"] == "my sister" and not task["need"]
        assert task["filters"]["max_price"] == "69.99" and not task["filters"]["attributes"]
        cid = open_session(app, client, "clothing", "shirts", "apparel", max_price="39.99")
        c = commerce(client, cid, "Actually show me running shoes at the same budget.")
        assert c["action"] == "handoff" and "39.99" in c["handoff"]["targets"][0]["message"]
        assert not model


def test_shared_filters_then_scoped_permission(tmp_path):
    _, app, model = harness(tmp_path, {})
    with TestClient(app) as client:
        app.state.product_search = search = Recorder()
        cid = open_session(app, client, "beauty")
        tasks = [
            ShoppingTask(
                id=i,
                query=name,
                filters=ProductFilters(storefront_id="beauty", family="hair_care", max_price=cap),
            )
            for i, (name, cap) in enumerate([("shampoo", 25), ("conditioner", 15)], 1)
        ]
        state = ShoppingState(
            tasks=tasks, active_task_id=2, displayed_task_ids=[1, 2], storefront_id="beauty"
        )
        app.state.store.commit_commerce_turn(cid, "initial", state, {"reply": "saved"}, 0)
        for text in ["make both fragrance-free", "only fragrance-free for both"]:
            c = commerce(client, cid, text)
            assert c["action"] == "multi" and all(
                r.filters.attributes == {"fragrance_free": True} for r in search.calls[-2:]
            )
        c = commerce(
            client,
            cid,
            "Actually the conditioner can have fragrance. Keep the shampoo fragrance-free.",
        )
        assert c["action"] == "multi"
        assert search.calls[-2].filters.attributes == {"fragrance_free": True}
        assert search.calls[-1].filters.attributes == {}
        assert [r.filters.max_price for r in search.calls[-2:]] == [25, 15]
        assert not model


@pytest.mark.parametrize(
    "title,expected",
    [("Beach Wedding Anklet Barefoot Sandals Foot Jewelry", 0), ("Black Walking Sandals", 1)],
)
def test_sandal_identity(scratch_database, title, expected):
    from app.search_filters import product_goal_sql

    suffix, params = product_goal_sql("sandals")
    with connect_database(scratch_database) as db:
        assert (
            db.execute(
                "SELECT count(*) FROM (SELECT %s::text title, '{}'::jsonb attributes) p WHERE true"
                + suffix,
                [title, *params],
            ).fetchone()[0]
            == expected
        )
