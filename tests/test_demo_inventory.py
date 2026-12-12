import pytest
from support.catalog import make_source, product

from app import catalog
from app.catalog_browse import catalog_browse, catalog_product
from app.commerce_flow import handle_turn
from app.commerce_intent import filter_edit_plan
from app.commerce_models import IntentPlan
from app.demo_inventory import inventory_payload, inventory_question, seeded_inventory
from app.portal_shop import load_shop_products
from app.search_filters import filter_sql, product_goal_sql
from app.search_models import ProductFilters


def test_catalog_product_limits_gallery_images_without_changing_browse_payload():
    record = product()
    photos = [f"https://example.com/photo-{index}.jpg" for index in range(10)]
    record["image_urls"] = photos
    product_id = record["product_id"]
    assert catalog_product(product_id, record, None, None)["image_urls"] == photos[:1]
    assert (
        catalog_product(product_id, record, None, None, image_limit=8)["image_urls"] == photos[:8]
    )


def test_inventory_is_repeatable_and_preserves_listing_option_boundaries():
    record = product()
    record["category"] = {"domain": "fashion", "family": "apparel"}
    record["title"] = "Women's cotton shirt"
    record["attributes"] = {}
    statuses = set()
    for index in range(100):
        record["product_id"] = f"amazon:B{index:09d}"
        quantity, variants = seeded_inventory(record)
        assert (quantity, variants) == seeded_inventory(record)
        assert len({variant["sku"] for variant in variants}) == 4
        assert [variant["options"]["size"] for variant in variants] == ["S", "M", "L", "XL"]
        assert sum(variant["quantity"] for variant in variants) == quantity
        statuses.add(inventory_payload(quantity, variants)["status"])
    assert statuses == {"in_stock", "low_stock", "sold_out"}

    record["attributes"] = {
        "size": {"value": "Small"},
        "color": {"value": "Black"},
        "size_options": {"value": "Small, Medium, Small"},
        "color_options": {"value": "Black, Blue"},
    }
    assert [variant["options"] for variant in seeded_inventory(record)[1]] == [
        {"size": "S", "color": "Black"},
        {"size": "M"},
    ]


@pytest.mark.parametrize("scoped", [True, False])
def test_inventory_answer_only_uses_scoped_demo_data(scoped):
    row = product()
    row["demo_inventory"] = inventory_payload(*seeded_inventory(row))
    state = {
        "storefront_id": "beauty" if scoped else None,
        "active_task_id": 1,
        "tasks": [{"id": 1, "query": "moisturizer", "shown": [row]}],
    }
    message = "Is option 1 in stock?"
    assert inventory_question(message)
    assert not inventory_question("Is option 1 in stock on Amazon?")
    _, response = handle_turn(state, IntentPlan(intent="answer", evidence=message), message, None)
    assert response["action"] == "answer"
    assert ("Simulated demo inventory" in response["reply"]) == scoped
    assert (response.get("answer_source") == "simulated_demo_inventory") == scoped


def test_availability_filter_is_an_explicit_scoped_edit():
    message = "For task 1, set availability to in stock"
    edit = filter_edit_plan(message)
    assert edit.changes[0].field == "demo_in_stock"
    assert edit.changes[0].value is True
    assert filter_edit_plan("For task 1, remove availability").changes[0].value is None
    state = {"active_task_id": 1, "tasks": [{"id": 1, "query": "moisturizer"}]}
    _, response = handle_turn(state, edit, message, None)
    assert response["action"] == "clarify"


def test_catalog_eligibility_requires_department_waist_and_both_rating_minimums(
    scratch_database, tmp_path
):
    specs = [
        ("Men's jeans W34/L32", "Mens", 4.5, 10),
        ("Women's jeans 34W x 32L", "Mens", 4.8, 20),
        ("Jeans for Men and Women 34W x 32L", "Mens", 4.5, 10),
        ("Men's jeans W36/L32", "Men's", 4.6, 12),
        ("Men's jeans 34x32", "Men's", 4.49, 15),
        ("Men's jeans 34-inch waist", "Mens", 4.6, 9),
        ("Men's jeans W34 L32", "Mens", None, 100),
        ("Men's jeans W34 L32", "Mens", 4.6, None),
        ("Men's jeans 34W x 30L", "Men", 4.7, 11),
        ("Men's shirt W34", "Mens", 4.8, 20),
    ]
    records = []
    for index, (title, department, average, count) in enumerate(specs, 1):
        row = product(f"B{index:09d}")
        row.update(
            title=title,
            category={**row["category"], "domain": "fashion", "family": "apparel"},
            attributes={
                "department": {"value": department, "field": "/title", "status": "listing_claim"}
            },
            rating={"average": average, "count": count},
        )
        records.append(row)
    make_source(tmp_path, records)
    with (
        catalog.connect_database(scratch_database) as db,
        catalog.validated_source(tmp_path) as source,
    ):
        with db.transaction(force_rollback=True):
            catalog.apply_migrations(db)
            catalog.import_catalog(db, source)
            for size, expected in (
                ("W34", ["amazon:B000000001", "amazon:B000000009"]),
                ("W34 L32", ["amazon:B000000001"]),
                ("W35", []),
            ):
                filters = ProductFilters(
                    storefront_id="clothing",
                    department_exclusive=True,
                    attributes={"department": "mens", "size": size},
                    min_rating="4.5",
                    min_rating_count=10,
                )
                clause, params = filter_sql(filters)
                goal, goal_params = product_goal_sql("men's pants")
                matches = db.execute(
                    "SELECT p.product_id FROM commerce.catalog_products p WHERE p.import_id=%s"
                    + clause
                    + goal
                    + " ORDER BY p.product_id",
                    [source.import_id, *params, *goal_params],
                ).fetchall()
                assert [row[0] for row in matches] == expected


def test_selected_color_accepts_pack_units_and_rejects_ambiguous_titles(scratch_database, tmp_path):
    from app.product_search import available_relaxation

    rows = []
    for index, title in enumerate(
        [
            "Socks, Blue 1 pr",
            "Blue Brand Socks",
            "Socks White/Blue",
            "Socks striped Blue",
            "Socks BLACK XL",
        ],
        1,
    ):
        row = product(f"B{index:09d}")
        row.update(
            title=title,
            category={**row["category"], "domain": "fashion", "family": "apparel"},
            attributes={},
        )
        rows.append(row)
    make_source(tmp_path, rows)
    with (
        catalog.connect_database(scratch_database) as db,
        catalog.validated_source(tmp_path) as source,
    ):
        with db.transaction(force_rollback=True):
            catalog.apply_migrations(db)
            catalog.import_catalog(db, source)
            filters = ProductFilters(
                storefront_id="clothing", attributes={"color": "black or blue"}
            )
            clause, params = filter_sql(filters)
            found = db.execute(
                "SELECT p.title FROM commerce.catalog_products p WHERE p.import_id=%s" + clause,
                [source.import_id, *params],
            ).fetchall()
            assert {r[0] for r in found} == {"Socks, Blue 1 pr", "Socks BLACK XL"}
            filters.attributes["color"] = "red"
            assert available_relaxation(db, source.import_id, filters, "", []) == "color"
            assert available_relaxation(db, source.import_id, filters, " AND false", []) is None


def test_catalog_import_and_backfill_share_inventory_with_browse_and_filters(
    scratch_database, tmp_path
):
    row = product("B000000003")
    records = [row, *(product(f"B{value:09d}") for value in range(4, 1009))]
    make_source(tmp_path, records)
    with (
        catalog.connect_database(scratch_database) as db,
        catalog.validated_source(tmp_path) as source,
    ):
        catalog.apply_migrations(db)
        catalog.import_catalog(db, source)
        db.commit()

        assert db.execute("SELECT count(*) FROM commerce.demo_inventory").fetchone() == (
            len(records),
        )
        # Reproduce an existing published snapshot before inventory has been seeded.
        db.execute("DELETE FROM commerce.demo_inventory")
        assert catalog.apply_migrations(db) == len(records)
        assert catalog.apply_migrations(db) == 0
        assert catalog.verify_catalog(db, source) == len(records)
        db.commit()

        page = catalog_browse(scratch_database, "beauty", 0, None, None, 12, True)
        assert len(page["products"]) == 12 and page["next_cursor"]
        assert all(item["demo_inventory"]["quantity"] > 0 for item in page["products"])
        first = page["products"][0]
        assert first["description"] == "An explicit listing description."
        document, quantity, variants = db.execute(
            """SELECT p.document, d.quantity, d.variants FROM commerce.catalog_products p
               JOIN commerce.demo_inventory d USING (import_id, product_id) WHERE p.product_id=%s""",
            (first["product_id"],),
        ).fetchone()
        assert document["availability"] is None
        assert first["demo_inventory"] == inventory_payload(quantity, variants)
        hydrated = load_shop_products(scratch_database, {first["product_id"], "amazon:MISSING000"})
        assert hydrated == {first["product_id"]: ("beauty", first)}

        db.execute(
            """UPDATE commerce.demo_inventory SET quantity=3, variants='[
               {"options": {"size": "M", "color": "Blue"}, "quantity": 3},
               {"options": {"size": "S", "color": "Black"}, "quantity": 0}
            ]'::jsonb WHERE product_id=%s""",
            (row["product_id"],),
        )

        def matching_variants(size, color, in_stock):
            clause, params = filter_sql(
                ProductFilters(
                    storefront_id="beauty",
                    demo_in_stock=in_stock,
                    attributes={"size": size, "color": color},
                )
            )
            return db.execute(
                "SELECT p.product_id FROM commerce.catalog_products p WHERE p.product_id=%s"
                + clause,
                [row["product_id"], *params],
            ).fetchall()

        assert matching_variants("Medium", "Blue", True) == [(row["product_id"],)]
        assert matching_variants("Small", "Black", False) == [(row["product_id"],)]
        assert matching_variants("Small", "Black", True) == []
        assert matching_variants("Medium", "Black", False) == []
