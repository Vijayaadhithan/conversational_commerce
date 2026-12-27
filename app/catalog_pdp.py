"""Full retail Product Detail Page (PDP) profile builder and PostgreSQL seeding.

Keeps commerce.catalog_products compatible with catalog-product-v1.schema.json while
providing complete, storefront-ready e-commerce sections (short/full descriptions,
highlights, care/usage, category breadcrumbs, merchandising badges, pricing tiers,
specifications, review highlights, fulfillment policies, and field provenance).
"""

import json
from pathlib import Path

from psycopg.types.json import Jsonb

from app.catalog_content import (
    build_badges,
    build_fulfillment,
    build_review_summary,
    build_specifications,
    clean_lines,
    extract_care_and_usage,
    extract_whats_included,
    option_axes,
    synthesize_grounded_description,
    trim_sentence,
)
from app.catalog_fields import (
    attr_value,
    build_category_path,
    clean_brand_name,
    clean_text,
    compute_compare_at,
    compute_price_tier,
    make_short_title,
    normalize_color_family,
    price_decimal,
)
from app.storefronts import FAMILY_STOREFRONT

PDP_VERSION = "ecommerce-pdp-v1"


def build_pdp_profile(record, *, subcategory=None, llm_override=None):
    """Build a complete, deterministic full-retail PDP profile from a v1 catalog record."""
    family = (record.get("category") or {}).get("family", "")
    storefront = FAMILY_STOREFRONT.get(family, "fashion")
    raw_brand = (
        (record.get("brand") or {}).get("value") if isinstance(record.get("brand"), dict) else None
    )
    brand = clean_brand_name(raw_brand, record.get("store"))
    brand_source = "raw_listing" if raw_brand else ("rule_extracted" if brand else "missing")

    content = record.get("content") or {}
    source_fields = record.get("content_source_fields") or {}
    raw_desc = clean_lines(content.get("description"), min_len=20, max_items=6)
    raw_feat = clean_lines(content.get("features"), min_len=8, max_items=6)
    desc_was_enriched = any(
        isinstance(f, str) and f.startswith("/enriched/")
        for f in (source_fields.get("description") or ())
    )
    feat_was_enriched = any(
        isinstance(f, str) and f.startswith("/enriched/")
        for f in (source_fields.get("features") or ())
    )

    highlights = list(raw_feat)
    if len(highlights) < 3:
        # Derive clean scannable highlights from structured attributes if raw features are sparse
        for label, key in (
            ("Material", "material"),
            ("Color", "color"),
            ("Style", "style"),
            ("Fit", "fit"),
            ("Skin Type", "skin_type"),
            ("Hair Type", "hair_type"),
            ("Benefits", "benefits"),
            ("Size / Volume", "volume"),
        ):
            val = attr_value(record, key)
            if val:
                bullet = f"{label}: {val}"
                if bullet.casefold() not in {h.casefold() for h in highlights}:
                    highlights.append(bullet)
            if len(highlights) >= 4:
                break

    if raw_desc and not desc_was_enriched:
        full_description = raw_desc[:4]
        desc_source = "raw_listing"
    else:
        full_description = (
            raw_desc[:4]
            if raw_desc and desc_was_enriched
            else synthesize_grounded_description(record, storefront, brand, highlights)
        )
        desc_source = "rule_extracted"

    first_para = full_description[0]
    if len(first_para) < 45 and len(full_description) > 1:
        first_para = f"{first_para.rstrip('.')} — {full_description[1]}"
    short_description = trim_sentence(first_para, 220)
    short_title = make_short_title(record.get("title", ""))
    category_path = build_category_path(record, storefront, subcategory=subcategory)
    care_usage, care_source = extract_care_and_usage(record, storefront, [*raw_feat, *raw_desc])
    whats_included = extract_whats_included([*raw_feat, *raw_desc], record.get("title", ""))

    price = price_decimal(record)
    price_tier = compute_price_tier(storefront, price)
    compare_at, discount_pct = compute_compare_at(record.get("product_id", ""), price)
    badges = build_badges(record, price_tier)
    specs = build_specifications(record, brand, storefront)
    review_summary = build_review_summary(record, storefront)
    fulfillment = build_fulfillment(storefront, price)
    color_family = normalize_color_family(attr_value(record, "color"))

    provenance = {
        "brand": brand_source,
        "description": desc_source,
        "features": "raw_listing" if (raw_feat and not feat_was_enriched) else "rule_extracted",
        "how_to_use_or_care": care_source,
        "category_path": "raw_listing"
        if len(record.get("categories") or []) >= 2
        else "rule_extracted",
        "review_summary": "demo_derived",
        "fulfillment": "storefront_demo",
    }

    profile = {
        "pdp_version": PDP_VERSION,
        "storefront_id": storefront,
        "subcategory": subcategory
        or (attr_value(record, "product_type") or family).lower().replace(" ", "_"),
        "short_title": short_title,
        "resolved_brand": brand,
        "category_path": category_path,
        "short_description": short_description,
        "full_description": full_description,
        "highlights": highlights[:6],
        "how_to_use_or_care": care_usage,
        "whats_included": whats_included,
        "color_family": color_family,
        "price_tier": price_tier,
        "compare_at_price": compare_at,
        "discount_percent": discount_pct,
        "badges": badges,
        "option_axes": option_axes(record, storefront),
        "specifications": specs,
        "review_summary": review_summary,
        "fulfillment": fulfillment,
        "provenance": provenance,
    }

    if isinstance(llm_override, dict):
        if isinstance(llm_override.get("short_title"), str) and llm_override["short_title"].strip():
            profile["short_title"] = clean_text(llm_override["short_title"])[:80]
        if (
            isinstance(llm_override.get("short_description"), str)
            and llm_override["short_description"].strip()
        ):
            profile["short_description"] = trim_sentence(llm_override["short_description"], 240)
            profile["provenance"]["description"] = "llm_grounded"
        if isinstance(llm_override.get("full_description"), list):
            clean_paras = clean_lines(llm_override["full_description"], min_len=30, max_items=4)
            if clean_paras:
                profile["full_description"] = clean_paras
                profile["provenance"]["description"] = "llm_grounded"
        if isinstance(llm_override.get("highlights"), list):
            clean_hl = clean_lines(llm_override["highlights"], min_len=10, max_items=6)
            if len(clean_hl) >= 3:
                profile["highlights"] = clean_hl
                profile["provenance"]["features"] = "llm_grounded"
        if isinstance(llm_override.get("how_to_use_or_care"), list):
            clean_care = clean_lines(llm_override["how_to_use_or_care"], min_len=10, max_items=3)
            if clean_care:
                profile["how_to_use_or_care"] = clean_care
                profile["provenance"]["how_to_use_or_care"] = "llm_grounded"

    return profile


def pdp_presentation(document, profile=None):
    """Return enriched storefront presentation fields while keeping legacy keys intact."""
    p = profile if isinstance(profile, dict) else build_pdp_profile(document)
    return {
        "short_title": p.get("short_title"),
        "short_description": p.get("short_description"),
        "description": p.get("short_description") or (p.get("full_description") or [None])[0],
        "full_description": p.get("full_description") or [],
        "highlights": p.get("highlights") or [],
        "how_to_use_or_care": p.get("how_to_use_or_care") or [],
        "whats_included": p.get("whats_included"),
        "category_path": p.get("category_path") or [],
        "subcategory": p.get("subcategory"),
        "color_family": p.get("color_family"),
        "price_tier": p.get("price_tier"),
        "compare_at_price": p.get("compare_at_price"),
        "discount_percent": p.get("discount_percent"),
        "badges": p.get("badges") or [],
        "option_axes": p.get("option_axes") or [],
        "specifications": p.get("specifications") or [],
        "review_summary": p.get("review_summary"),
        "fulfillment": p.get("fulfillment"),
        "provenance": p.get("provenance"),
        "rating": document.get("rating"),
    }


def _load_profile_map(profiles_path):
    mapping = {}
    if not profiles_path:
        return mapping
    path = Path(profiles_path)
    if not path.is_file():
        return mapping
    with path.open("r", encoding="utf-8") as stream:
        for line in stream:
            if not line.strip():
                continue
            item = json.loads(line)
            pid = item.get("product_id")
            prof = item.get("profile")
            if isinstance(pid, str) and isinstance(prof, dict):
                mapping[pid] = prof
    return mapping


def seed_missing_pdp_profiles(db, import_id=None, profiles_path=None):
    """Populate missing PDP profiles under the caller's catalog publication lock."""
    # Check table exists (guards against partial test schemas if called directly)
    exists = db.execute("SELECT to_regclass('commerce.catalog_pdp_profiles')").fetchone()[0]
    if not exists:
        return 0
    precomputed = _load_profile_map(profiles_path)
    where = "AND p.import_id = %s" if import_id else ""
    total = 0
    with db.cursor(name="catalog_pdp_seed") as source:
        source.execute(
            """SELECT p.import_id, p.product_id, p.document
            FROM commerce.catalog_products p
            WHERE NOT EXISTS (SELECT 1 FROM commerce.catalog_pdp_profiles d
                              WHERE d.import_id=p.import_id AND d.product_id=p.product_id) """
            + where,
            (import_id,) if import_id else (),
        )
        while batch := source.fetchmany(1000):
            with db.cursor().copy(
                "COPY commerce.catalog_pdp_profiles(import_id, product_id, profile) FROM STDIN"
            ) as copy:
                for snapshot, product_id, document in batch:
                    profile = precomputed.get(product_id) or build_pdp_profile(document)
                    copy.write_row((snapshot, product_id, Jsonb(profile)))
                    total += 1
    return total
