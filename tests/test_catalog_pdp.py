"""Tests for full e-commerce PDP profile generation, migration seeding, and browse payloads."""

import hashlib
import json

from support.catalog import make_source, product

from app import catalog
from app.catalog_browse import catalog_browse, catalog_product
from app.catalog_pdp import build_pdp_profile, clean_brand_name, pdp_presentation


def test_clean_brand_name_strips_store_wrappers_and_rejects_generic():
    assert clean_brand_name(None, "Visit the Nike Store") == "Nike"
    assert clean_brand_name("Brand: Levi's", None) == "Levi's"
    assert clean_brand_name("Generic", "Unbranded") is None
    assert clean_brand_name(None, "Randall B. Monsen (Author)") is None


def test_build_pdp_profile_produces_all_sections_across_all_storefronts():
    cases = [
        ("fashion", "apparel", "Men's Slim Fit Cotton Oxford Shirt Navy"),
        ("beauty", "skin_care", "Gentle Fragrance-Free Hyaluronic Acid Facial Moisturizer 2 fl oz"),
        ("fashion", "footwear", "Women's Trail Running Sneakers Waterproof Cushioning"),
        ("fashion", "watches", "Classic Stainless Steel Chronograph Quartz Watch"),
    ]
    for domain, family, title in cases:
        rec = product()
        rec["title"] = title
        rec["category"] = {
            "domain": domain,
            "family": family,
            "basis": "title_rule",
            "evidence": {"field": "/title", "text": title},
        }
        rec["brand"] = None
        rec["store"] = "Visit the DemoBrand Store"
        rec["content"] = {
            "description": [],
            "features": ["Breathable construction", "Durable everyday finish"],
        }
        rec["content_source_fields"] = {
            "description": [],
            "features": ["/features/0", "/features/1"],
        }
        rec["rating"] = {"average": 4.7, "count": 120}

        profile = build_pdp_profile(rec)
        assert profile["resolved_brand"] == "DemoBrand"
        assert profile["short_title"]
        assert profile["short_description"]
        assert len(profile["full_description"]) >= 1
        assert len(profile["highlights"]) >= 2
        assert len(profile["how_to_use_or_care"]) >= 1
        assert len(profile["category_path"]) >= 2
        assert profile["price_tier"] in {"budget", "mid_range", "premium", "luxury"}
        assert "Top Rated" in profile["badges"]
        assert len(profile["specifications"]) >= 2
        assert profile["review_summary"]["rating_tier"] == "exceptional"
        assert profile["fulfillment"]["return_window_days"] == 30
        assert profile["provenance"]["description"] == "rule_extracted"


def test_pdp_presentation_preserves_explicit_raw_description():
    rec = product()
    rec["content"]["description"] = ["An explicit listing description."]
    pres = pdp_presentation(rec)
    assert pres["description"] == "An explicit listing description."
    assert pres["short_description"] == "An explicit listing description."
    assert pres["full_description"] == ["An explicit listing description."]
    assert pres["provenance"]["description"] == "raw_listing"


def test_catalog_product_includes_full_pdp_fields_and_legacy_keys():
    rec = product()
    rec["brand"] = None
    rec["store"] = "Visit the Acme Store"
    profile = build_pdp_profile(rec)
    payload = catalog_product(rec["product_id"], rec, 12, [], profile=profile)
    assert payload["brand"] == {"value": "Acme"}
    assert payload["short_description"] == profile["short_description"]
    assert payload["full_description"] == profile["full_description"]
    assert payload["specifications"] == profile["specifications"]
    assert payload["fulfillment"]["source"] == "storefront_demo"


def test_import_loads_precomputed_pdp_profiles_and_browse_returns_them(scratch_database, tmp_path):
    rec = product("B000000101")
    rec["category"] = {
        "domain": "fashion",
        "family": "apparel",
        "basis": "title_rule",
        "evidence": {"field": "/title", "text": "Shirt"},
    }
    rec["title"] = "Classic Cotton Oxford Shirt"
    make_source(tmp_path, [rec])

    pointer = json.loads((tmp_path / "current.json").read_text())
    manifest_path = tmp_path / pointer["manifest"]
    run_dir = manifest_path.parent
    manifest = json.loads(manifest_path.read_text())

    custom_profile = build_pdp_profile(
        rec,
        subcategory="shirts_tops",
        llm_override={
            "short_description": "Crisp tailored cotton oxford shirt built for daily comfort.",
            "full_description": [
                "Crisp tailored cotton oxford shirt built for daily comfort and versatile layering.",
                "Finished with clean stitching and breathable woven fabric suited for office or casual wear.",
            ],
            "highlights": [
                "100% breathable woven cotton",
                "Structured collar for polished styling",
                "Reinforced seams for everyday wear",
            ],
        },
    )
    pdp_file = run_dir / "pdp_profiles.jsonl"
    pdp_bytes = (
        json.dumps({"product_id": rec["product_id"], "profile": custom_profile}) + "\n"
    ).encode("utf-8")
    pdp_file.write_bytes(pdp_bytes)
    manifest["outputs"]["pdp_profiles.jsonl"] = {
        "sha256": hashlib.sha256(pdp_bytes).hexdigest(),
        "bytes": len(pdp_bytes),
    }
    manifest_path.write_text(json.dumps(manifest))

    with (
        catalog.connect_database(scratch_database) as db,
        catalog.validated_source(tmp_path) as source,
    ):
        catalog.apply_migrations(db)
        try:
            catalog.import_catalog(db, source)
            db.commit()
            count = db.execute("SELECT count(*) FROM commerce.catalog_pdp_profiles").fetchone()[0]
            assert count == 1

            page = catalog_browse(scratch_database, "clothing", 0, None, None)
            assert len(page["products"]) == 1
            first = page["products"][0]
            assert (
                first["short_description"]
                == "Crisp tailored cotton oxford shirt built for daily comfort."
            )
            assert first["provenance"]["description"] == "llm_grounded"
            assert first["subcategory"] == "shirts_tops"
        finally:
            db.execute("DROP SCHEMA IF EXISTS commerce CASCADE")
            db.commit()
