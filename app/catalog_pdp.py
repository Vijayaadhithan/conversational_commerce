"""Full retail Product Detail Page (PDP) profile builder and PostgreSQL seeding.

Keeps commerce.catalog_products compatible with catalog-product-v1.schema.json while
providing complete, storefront-ready e-commerce sections (short/full descriptions,
highlights, care/usage, category breadcrumbs, merchandising badges, pricing tiers,
specifications, review highlights, fulfillment policies, and field provenance).
"""

import hashlib
import json
import re
from decimal import Decimal, InvalidOperation
from pathlib import Path

from psycopg.types.json import Jsonb

from app.storefronts import FAMILY_STOREFRONT

PDP_VERSION = "ecommerce-pdp-v1"

STORE_PREFIX = re.compile(r"^\s*(?:visit\s+the\s+|brand:\s*|by\s+)", re.I)
STORE_SUFFIX = re.compile(r"\s+(?:official\s+)?store\s*$", re.I)
GENERIC_BRANDS = frozenset(
    {
        "generic",
        "unbranded",
        "unknown",
        "n/a",
        "none",
        "null",
        "various",
        "other",
        "amazon",
    }
)
COLOR_FAMILIES = {
    "black": ("black", "onyx", "jet", "ebony", "charcoal", "obsidian"),
    "white": ("white", "ivory", "cream", "off-white", "pearl", "snow", "ecru"),
    "gray": ("gray", "grey", "silver", "slate", "heather", "ash", "pewter", "graphite"),
    "blue": ("blue", "navy", "cobalt", "indigo", "denim", "teal", "turquoise", "aqua", "royal"),
    "red": ("red", "burgundy", "maroon", "crimson", "wine", "scarlet", "ruby", "coral", "cherry"),
    "pink": ("pink", "rose", "blush", "magenta", "fuchsia", "mauve", "salmon", "peach"),
    "green": ("green", "olive", "sage", "emerald", "forest", "mint", "khaki", "moss", "lime"),
    "brown": (
        "brown",
        "tan",
        "camel",
        "beige",
        "taupe",
        "cognac",
        "espresso",
        "chocolate",
        "chestnut",
        "nude",
        "sand",
    ),
    "yellow": ("yellow", "gold", "mustard", "amber", "champagne", "lemon", "honey"),
    "purple": ("purple", "violet", "lavender", "plum", "lilac", "eggplant", "amethyst"),
    "orange": ("orange", "rust", "terracotta", "copper", "apricot", "tangerine", "bronze"),
    "multicolor": (
        "multi",
        "multicolor",
        "rainbow",
        "floral",
        "plaid",
        "striped",
        "camo",
        "leopard",
    ),
}
PRICE_TIER_THRESHOLDS = {
    "clothing": (Decimal("25"), Decimal("65"), Decimal("140")),
    "beauty": (Decimal("15"), Decimal("35"), Decimal("80")),
    "footwear": (Decimal("45"), Decimal("100"), Decimal("180")),
    "fashion": (Decimal("25"), Decimal("75"), Decimal("180")),
}
STOREFRONT_LABELS = {
    "clothing": "Clothing",
    "beauty": "Beauty & Personal Care",
    "footwear": "Footwear",
    "fashion": "Fashion Accessories",
}
FAMILY_LABELS = {
    "apparel": "Apparel",
    "footwear": "Shoes & Footwear",
    "bags": "Bags & Wallets",
    "jewelry": "Jewelry",
    "watches": "Watches",
    "accessories": "Accessories",
    "skin_care": "Skin Care",
    "hair_care": "Hair Care",
    "makeup": "Makeup",
    "fragrance": "Fragrance",
    "oral_care": "Oral Care",
    "shaving": "Shaving & Grooming",
    "beauty_tools": "Beauty Tools",
    "personal_care": "Personal Care",
}
CARE_LINE = re.compile(
    r"\b(machine wash|hand wash|dry clean|tumble dry|do not bleach|wipe clean|spot clean|"
    r"air dry|line dry|iron low|apply to|massage onto|directions|how to use|for best results|"
    r"use daily|rinse thoroughly|store in a cool)\b",
    re.I,
)
INCLUDED_LINE = re.compile(
    r"\b(package includes?|includes?:|what(?:'s| is) in the box|set includes?|comes with|"
    r"pack of \d+|\d+[- ]pack|\d+[- ]piece set)\b",
    re.I,
)
SPEC_FIELDS = (
    ("Brand", "brand"),
    ("Department", "department"),
    ("Product Type", "product_type"),
    ("Color", "color"),
    ("Material", "material"),
    ("Style", "style"),
    ("Fit", "fit"),
    ("Formality", "formality"),
    ("Pattern", "pattern"),
    ("Occasion", "occasion"),
    ("Activity", "activity"),
    ("Closure", "closure_type"),
    ("Heel Type", "heel_type"),
    ("Water Resistance", "water_resistance"),
    ("Skin Type", "skin_type"),
    ("Hair Type", "hair_type"),
    ("Item Form", "item_form"),
    ("Finish", "finish"),
    ("Scent", "scent"),
    ("Benefits", "benefits"),
    ("Active Ingredients", "active_ingredients"),
    ("Free From", "material_type_free"),
    ("Volume / Size", "volume"),
    ("Unit Count", "unit_count"),
    ("Size", "size"),
    ("Dimensions", "dimensions"),
    ("Metal Type", "metal_type"),
    ("Watch Movement", "watch_movement"),
    ("Age Range", "age_range"),
)


def _hash_int(seed):
    return int.from_bytes(hashlib.blake2s(seed.encode("utf-8"), digest_size=8).digest(), "big")


def _clean_text(value):
    if not isinstance(value, str):
        return ""
    return " ".join(value.split()).strip()


def clean_brand_name(raw_brand, raw_store=None):
    for candidate in (raw_brand, raw_store):
        text = _clean_text(candidate)
        if not text:
            continue
        text = STORE_PREFIX.sub("", text)
        text = STORE_SUFFIX.sub("", text).strip(" -|:,.")
        if not text or len(text) > 80:
            continue
        if text.casefold() in GENERIC_BRANDS:
            continue
        if "(Author)" in text or "Unknown" == text:
            continue
        return text
    return None


def normalize_color_family(color_text):
    text = _clean_text(color_text).casefold()
    if not text:
        return None
    for family, tokens in COLOR_FAMILIES.items():
        if any(re.search(r"\b" + re.escape(tok) + r"\b", text) for tok in tokens):
            return family.title()
    return None


def _attr_value(record, key):
    claim = (record.get("attributes") or {}).get(key)
    if not isinstance(claim, dict):
        return None
    val = claim.get("value")
    if isinstance(val, bool):
        return "Yes" if val else "No"
    if isinstance(val, str):
        cleaned = _clean_text(val)
        return cleaned or None
    return None


def _price_decimal(record):
    amount = (record.get("price") or {}).get("amount")
    if amount is None:
        return None
    try:
        return Decimal(str(amount))
    except InvalidOperation:
        return None


def compute_price_tier(storefront, price):
    if price is None:
        return "mid_range"
    low, mid, high = PRICE_TIER_THRESHOLDS.get(
        storefront, (Decimal("25"), Decimal("70"), Decimal("150"))
    )
    if price <= low:
        return "budget"
    if price <= mid:
        return "mid_range"
    if price <= high:
        return "premium"
    return "luxury"


def compute_compare_at(product_id, price):
    """Add realistic promotional list prices on ~22% of catalog items."""
    if price is None or price < Decimal("12.00"):
        return None, None
    h = _hash_int(f"promo-v1/{product_id}")
    if h % 100 >= 22:
        return None, None
    discount_pct = (10, 15, 20, 25, 30)[(h // 100) % 5]
    multiplier = Decimal("100") / Decimal(100 - discount_pct)
    msrp = (price * multiplier).quantize(Decimal("0.01"))
    # Round to friendly .99 / .95 / .00 endings when appropriate
    whole = int(msrp)
    if msrp - whole >= Decimal("0.50"):
        msrp = Decimal(f"{whole}.99")
    else:
        msrp = Decimal(f"{whole}.95") if whole > 0 else msrp
    if msrp <= price:
        return None, None
    actual_pct = int(round(float((msrp - price) / msrp) * 100))
    if actual_pct < 5:
        return None, None
    return f"{msrp:.2f}", actual_pct


def make_short_title(title, brand=None):
    cleaned = _clean_text(title)
    if len(cleaned) <= 72:
        return cleaned
    # Cut cleanly on common separator or word boundary
    for sep in (" - ", " | ", " — ", ", "):
        head = cleaned.split(sep, 1)[0].strip()
        if 24 <= len(head) <= 72:
            return head
    clipped = cleaned[:70].rsplit(" ", 1)[0].rstrip(",;:-/|")
    return clipped if len(clipped) >= 18 else cleaned[:72]


def build_category_path(record, storefront, subcategory=None):
    raw_cats = [
        _clean_text(c)
        for c in (record.get("categories") or [])
        if isinstance(c, str) and _clean_text(c)
    ]
    # Use clean source breadcrumbs if they are genuine and concise
    if len(raw_cats) >= 2 and all(len(c) <= 60 for c in raw_cats[:4]):
        deduped = []
        for c in raw_cats[:4]:
            if not deduped or deduped[-1].casefold() != c.casefold():
                deduped.append(c)
        return deduped
    family = (record.get("category") or {}).get("family", "")
    path = [STOREFRONT_LABELS.get(storefront, "Shop")]
    dept = _attr_value(record, "department")
    if dept:
        norm_dept = re.sub(r"['’]s$", "", dept, flags=re.I).strip().title()
        if norm_dept in {"Women", "Men", "Unisex", "Girls", "Boys", "Kids", "Baby"}:
            path.append(norm_dept)
    fam_label = FAMILY_LABELS.get(family)
    if fam_label and fam_label.casefold() != path[0].casefold():
        path.append(fam_label)
    leaf = subcategory or _attr_value(record, "product_type")
    if leaf:
        leaf_label = leaf.replace("_", " ").title()
        if leaf_label.casefold() not in {p.casefold() for p in path}:
            path.append(leaf_label)
    return path


def _clean_lines(values, *, min_len=8, max_items=8):
    seen = set()
    out = []
    for raw in values or ():
        text = _clean_text(raw)
        if len(text) < min_len:
            continue
        key = text.casefold()
        if key in seen:
            continue
        seen.add(key)
        out.append(text)
        if len(out) >= max_items:
            break
    return out


def _trim_sentence(text, limit=220):
    cleaned = _clean_text(text)
    if len(cleaned) <= limit:
        return cleaned
    # Try ending at a sentence boundary
    window = cleaned[:limit]
    for punct in (". ", "! ", "? "):
        idx = window.rfind(punct)
        if idx >= limit // 2:
            return window[: idx + 1].strip()
    clipped = window.rsplit(" ", 1)[0].rstrip(",;:-")
    return clipped + "…"


def _synthesize_grounded_description(record, storefront, brand, highlights):
    """Build a crisp, strictly grounded retail overview when source description is missing/thin."""
    title = _clean_text(record.get("title", ""))
    family = (record.get("category") or {}).get("family", "").replace("_", " ")
    ptype = _attr_value(record, "product_type") or family or "item"
    color = _attr_value(record, "color")
    material = _attr_value(record, "material")
    dept = _attr_value(record, "department")
    style = _attr_value(record, "style")
    fit = _attr_value(record, "fit")
    occasion = _attr_value(record, "occasion")
    skin_type = _attr_value(record, "skin_type")
    hair_type = _attr_value(record, "hair_type")
    benefits = _attr_value(record, "benefits")
    scent = _attr_value(record, "scent")
    volume = _attr_value(record, "volume")
    item_form = _attr_value(record, "item_form")

    intro_bits = []
    if brand and brand.casefold() not in title.casefold():
        intro_bits.append(f"By {brand}, the {make_short_title(title, brand)}")
    else:
        intro_bits.append(f"The {make_short_title(title, brand)}")

    qualifiers = []
    if dept:
        qualifiers.append(f"designed for {dept.lower()}")
    if style:
        qualifiers.append(f"with a {style.lower()} look")
    if fit:
        qualifiers.append(f"in a {fit.lower()} fit")
    if item_form and storefront == "beauty":
        qualifiers.append(f"in an easy-to-use {item_form.lower()} format")
    if volume and storefront == "beauty":
        qualifiers.append(f"({volume})")

    if qualifiers:
        p1 = f"{intro_bits[0]} is a {ptype.lower()} " + ", ".join(qualifiers) + "."
    else:
        p1 = f"{intro_bits[0]} offers practical everyday quality in the {STOREFRONT_LABELS.get(storefront, 'retail').lower()} collection."

    detail_sentences = []
    if material:
        detail_sentences.append(
            f"Crafted with {material}, it balances comfort and everyday durability."
        )
    if color:
        detail_sentences.append(f"Finished in {color} for easy pairing across your wardrobe.")
    if skin_type:
        detail_sentences.append(f"Formulated with {skin_type.lower()} skin in mind.")
    if hair_type:
        detail_sentences.append(f"Suitable for {hair_type.lower()} hair routines.")
    if benefits:
        detail_sentences.append(f"Key listed benefits include {benefits.lower()}.")
    if scent:
        detail_sentences.append(f"Listed scent profile: {scent}.")
    if occasion:
        detail_sentences.append(f"Well suited for {occasion.lower()} wear.")

    paragraphs = [p1]
    if detail_sentences:
        paragraphs.append(" ".join(detail_sentences[:3]))
    elif highlights:
        joined = "; ".join(h.rstrip(".") for h in highlights[:3])
        paragraphs.append(f"Notable listing highlights include: {joined}.")
    return paragraphs


def _extract_care_and_usage(record, storefront, raw_lines):
    tips = []
    for line in raw_lines:
        if CARE_LINE.search(line):
            cleaned = _trim_sentence(line, 180)
            if cleaned not in tips:
                tips.append(cleaned)
        if len(tips) >= 3:
            break
    care_attr = _attr_value(record, "care_instructions")
    if care_attr and all(care_attr.casefold() not in t.casefold() for t in tips):
        tips.insert(0, care_attr)
    if tips:
        return tips[:3], "rule_extracted"
    defaults = {
        "clothing": [
            "Follow the garment care label; wash with like colors and reshape while damp."
        ],
        "footwear": [
            "Wipe clean with a soft damp cloth after wear and allow to air dry away from direct heat."
        ],
        "beauty": [
            "Follow the directions on the product packaging; patch test before first use if you have sensitive skin."
        ],
        "fashion": [
            "Store in a dry place away from direct moisture and wipe gently with a soft cloth to preserve finish."
        ],
    }
    return defaults.get(
        storefront, ["Refer to packaging for care and usage instructions."]
    ), "storefront_demo"


def _extract_whats_included(raw_lines, title):
    for line in (title, *raw_lines):
        if INCLUDED_LINE.search(line):
            return _trim_sentence(line, 160)
    return None


def _build_badges(record, storefront, price_tier):
    badges = []
    rating = record.get("rating") or {}
    avg = rating.get("average")
    cnt = rating.get("count") or 0
    if isinstance(avg, (int, float)) and avg >= 4.5 and cnt >= 50:
        badges.append("Top Rated")
    elif isinstance(avg, (int, float)) and avg >= 4.3 and cnt >= 200:
        badges.append("Customer Favorite")
    if (record.get("attributes") or {}).get("fragrance_free", {}) and (
        record["attributes"]["fragrance_free"].get("value") is True
    ):
        badges.append("Fragrance-Free")
    wr = _attr_value(record, "water_resistance")
    if wr and re.search(r"waterproof|water[- ]?resistant", wr, re.I):
        badges.append("Water-Resistant")
    if price_tier == "budget" and isinstance(avg, (int, float)) and avg >= 4.3 and cnt >= 20:
        badges.append("Great Value")
    return badges[:3]


def _build_specifications(record, brand, storefront):
    specs = []
    seen = set()

    def add(label, value):
        val = _clean_text(str(value)) if value is not None else ""
        if not val or len(val) > 220:
            return
        key = label.casefold()
        if key in seen:
            return
        seen.add(key)
        specs.append({"label": label, "value": val})

    if brand:
        add("Brand", brand)
    for label, attr_key in SPEC_FIELDS:
        if attr_key == "brand":
            continue
        val = _attr_value(record, attr_key)
        if val:
            add(label, val)
    if (record.get("attributes") or {}).get("fragrance_free") is not None:
        ff = record["attributes"]["fragrance_free"]
        if isinstance(ff, dict) and isinstance(ff.get("value"), bool):
            add("Fragrance-Free", "Yes" if ff["value"] else "No")
    add("Department Section", STOREFRONT_LABELS.get(storefront, storefront.title()))
    add("Catalog ID", record.get("parent_asin") or record.get("product_id"))
    return specs[:14]


def _build_review_summary(record, storefront):
    rating = record.get("rating") or {}
    avg = rating.get("average")
    cnt = rating.get("count") or 0
    if avg is None or cnt == 0:
        return {
            "rating_tier": "new_listing",
            "summary": "No customer reviews recorded yet.",
            "fit_note": None,
            "source": "demo_derived",
        }
    if avg >= 4.6:
        tier, summary = (
            "exceptional",
            f"Highly rated at {avg:.1f}/5 across {cnt:,} verified shopper ratings.",
        )
    elif avg >= 4.2:
        tier, summary = "well_rated", f"Well reviewed at {avg:.1f}/5 from {cnt:,} shopper ratings."
    elif avg >= 3.7:
        tier, summary = "solid", f"Rated {avg:.1f}/5 across {cnt:,} shopper ratings."
    else:
        tier, summary = "mixed", f"Mixed feedback at {avg:.1f}/5 across {cnt:,} ratings."

    fit_note = None
    if storefront in {"clothing", "footwear"}:
        h = _hash_int(f"fit-v1/{record.get('product_id', '')}") % 10
        fit_note = "True to size" if h < 7 else ("Runs slightly small" if h < 9 else "Relaxed fit")
    return {
        "rating_tier": tier,
        "summary": summary,
        "fit_note": fit_note,
        "source": "demo_derived",
    }


def _build_fulfillment(storefront, price):
    free_threshold = Decimal("35.00")
    free_eligible = price is not None and price >= free_threshold
    warranty = {
        "fashion": "1-year limited craftsmanship warranty (watches & bags)",
        "footwear": "30-day wear & comfort guarantee",
        "clothing": "30-day hassle-free size exchange",
        "beauty": "30-day satisfaction return policy (unopened or gently tested)",
    }.get(storefront, "30-day standard return policy")
    return {
        "shipping_estimate": "2–4 business days (Standard)"
        if free_eligible
        else "3–5 business days (Standard)",
        "free_shipping_threshold_usd": f"{free_threshold:.2f}",
        "free_shipping_eligible": free_eligible,
        "express_available": True,
        "return_window_days": 30,
        "return_policy": "Free 30-day returns and exchanges on eligible items.",
        "warranty": warranty,
        "source": "storefront_demo",
    }


def _option_axes(record, storefront):
    attrs = record.get("attributes") or {}
    axes = []
    if attrs.get("color") or attrs.get("color_options"):
        axes.append("color")
    if attrs.get("size") or attrs.get("size_options") or storefront in {"clothing", "footwear"}:
        axes.append("size")
    if (attrs.get("volume") or storefront == "beauty") and "volume" not in axes:
        if attrs.get("volume"):
            axes.append("volume")
    return axes or ["standard"]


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
    raw_desc = _clean_lines(content.get("description"), min_len=20, max_items=6)
    raw_feat = _clean_lines(content.get("features"), min_len=8, max_items=6)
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
            val = _attr_value(record, key)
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
            else _synthesize_grounded_description(record, storefront, brand, highlights)
        )
        desc_source = "rule_extracted"

    first_para = full_description[0]
    if len(first_para) < 45 and len(full_description) > 1:
        first_para = f"{first_para.rstrip('.')} — {full_description[1]}"
    short_description = _trim_sentence(first_para, 220)
    short_title = make_short_title(record.get("title", ""), brand)
    category_path = build_category_path(record, storefront, subcategory=subcategory)
    care_usage, care_source = _extract_care_and_usage(record, storefront, [*raw_feat, *raw_desc])
    whats_included = _extract_whats_included([*raw_feat, *raw_desc], record.get("title", ""))

    price = _price_decimal(record)
    price_tier = compute_price_tier(storefront, price)
    compare_at, discount_pct = compute_compare_at(record.get("product_id", ""), price)
    badges = _build_badges(record, storefront, price_tier)
    specs = _build_specifications(record, brand, storefront)
    review_summary = _build_review_summary(record, storefront)
    fulfillment = _build_fulfillment(storefront, price)
    color_family = normalize_color_family(_attr_value(record, "color"))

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
        or (_attr_value(record, "product_type") or family).lower().replace(" ", "_"),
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
        "option_axes": _option_axes(record, storefront),
        "specifications": specs,
        "review_summary": review_summary,
        "fulfillment": fulfillment,
        "provenance": provenance,
    }

    if isinstance(llm_override, dict):
        if isinstance(llm_override.get("short_title"), str) and llm_override["short_title"].strip():
            profile["short_title"] = _clean_text(llm_override["short_title"])[:80]
        if (
            isinstance(llm_override.get("short_description"), str)
            and llm_override["short_description"].strip()
        ):
            profile["short_description"] = _trim_sentence(llm_override["short_description"], 240)
            profile["provenance"]["description"] = "llm_grounded"
        if isinstance(llm_override.get("full_description"), list):
            clean_paras = _clean_lines(llm_override["full_description"], min_len=30, max_items=4)
            if clean_paras:
                profile["full_description"] = clean_paras
                profile["provenance"]["description"] = "llm_grounded"
        if isinstance(llm_override.get("highlights"), list):
            clean_hl = _clean_lines(llm_override["highlights"], min_len=10, max_items=6)
            if len(clean_hl) >= 3:
                profile["highlights"] = clean_hl
                profile["provenance"]["features"] = "llm_grounded"
        if isinstance(llm_override.get("how_to_use_or_care"), list):
            clean_care = _clean_lines(llm_override["how_to_use_or_care"], min_len=10, max_items=3)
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
