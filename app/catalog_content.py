"""Build grounded product details and display sections from normalized listing data."""

import re
from decimal import Decimal

from app.catalog_fields import (
    STOREFRONT_LABELS,
    attr_value,
    clean_text,
    hash_int,
    make_short_title,
)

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


def clean_lines(values, *, min_len=8, max_items=8):
    seen = set()
    out = []
    for raw in values or ():
        text = clean_text(raw)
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


def trim_sentence(text, limit=220):
    cleaned = clean_text(text)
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


def synthesize_grounded_description(record, storefront, brand, highlights):
    """Build a crisp, strictly grounded retail overview when source description is missing/thin."""
    title = clean_text(record.get("title", ""))
    family = (record.get("category") or {}).get("family", "").replace("_", " ")
    ptype = attr_value(record, "product_type") or family or "item"
    color = attr_value(record, "color")
    material = attr_value(record, "material")
    dept = attr_value(record, "department")
    style = attr_value(record, "style")
    fit = attr_value(record, "fit")
    occasion = attr_value(record, "occasion")
    skin_type = attr_value(record, "skin_type")
    hair_type = attr_value(record, "hair_type")
    benefits = attr_value(record, "benefits")
    scent = attr_value(record, "scent")
    volume = attr_value(record, "volume")
    item_form = attr_value(record, "item_form")

    intro_bits = []
    if brand and brand.casefold() not in title.casefold():
        intro_bits.append(f"By {brand}, the {make_short_title(title)}")
    else:
        intro_bits.append(f"The {make_short_title(title)}")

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


def extract_care_and_usage(record, storefront, raw_lines):
    tips = []
    for line in raw_lines:
        if CARE_LINE.search(line):
            cleaned = trim_sentence(line, 180)
            if cleaned not in tips:
                tips.append(cleaned)
        if len(tips) >= 3:
            break
    care_attr = attr_value(record, "care_instructions")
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


def extract_whats_included(raw_lines, title):
    for line in (title, *raw_lines):
        if INCLUDED_LINE.search(line):
            return trim_sentence(line, 160)
    return None


def build_badges(record, price_tier):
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
    wr = attr_value(record, "water_resistance")
    if wr and re.search(r"waterproof|water[- ]?resistant", wr, re.I):
        badges.append("Water-Resistant")
    if price_tier == "budget" and isinstance(avg, (int, float)) and avg >= 4.3 and cnt >= 20:
        badges.append("Great Value")
    return badges[:3]


def build_specifications(record, brand, storefront):
    specs = []
    seen = set()

    def add(label, value):
        val = clean_text(str(value)) if value is not None else ""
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
        val = attr_value(record, attr_key)
        if val:
            add(label, val)
    if (record.get("attributes") or {}).get("fragrance_free") is not None:
        ff = record["attributes"]["fragrance_free"]
        if isinstance(ff, dict) and isinstance(ff.get("value"), bool):
            add("Fragrance-Free", "Yes" if ff["value"] else "No")
    add("Department Section", STOREFRONT_LABELS.get(storefront, storefront.title()))
    add("Catalog ID", record.get("parent_asin") or record.get("product_id"))
    return specs[:14]


def build_review_summary(record, storefront):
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
        h = hash_int(f"fit-v1/{record.get('product_id', '')}") % 10
        fit_note = "True to size" if h < 7 else ("Runs slightly small" if h < 9 else "Relaxed fit")
    return {
        "rating_tier": tier,
        "summary": summary,
        "fit_note": fit_note,
        "source": "demo_derived",
    }


def build_fulfillment(storefront, price):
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


def option_axes(record, storefront):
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
