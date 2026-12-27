"""Normalize listing fields, category labels and deterministic price tiers."""

import hashlib
import re
from decimal import Decimal, InvalidOperation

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


def hash_int(seed):
    return int.from_bytes(hashlib.blake2s(seed.encode("utf-8"), digest_size=8).digest(), "big")


def clean_text(value):
    if not isinstance(value, str):
        return ""
    return " ".join(value.split())


def clean_brand_name(raw_brand, raw_store=None):
    for candidate in (raw_brand, raw_store):
        text = clean_text(candidate)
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
    text = clean_text(color_text).casefold()
    if not text:
        return None
    for family, tokens in COLOR_FAMILIES.items():
        if any(re.search(r"\b" + re.escape(tok) + r"\b", text) for tok in tokens):
            return family.title()
    return None


def attr_value(record, key):
    claim = (record.get("attributes") or {}).get(key)
    if not isinstance(claim, dict):
        return None
    val = claim.get("value")
    if isinstance(val, bool):
        return "Yes" if val else "No"
    if isinstance(val, str):
        cleaned = clean_text(val)
        return cleaned or None
    return None


def price_decimal(record):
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
    h = hash_int(f"promo-v1/{product_id}")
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


def make_short_title(title):
    cleaned = clean_text(title)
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
        clean_text(c)
        for c in (record.get("categories") or [])
        if isinstance(c, str) and clean_text(c)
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
    dept = attr_value(record, "department")
    if dept:
        norm_dept = re.sub(r"['’]s$", "", dept, flags=re.I).strip().title()
        if norm_dept in {"Women", "Men", "Unisex", "Girls", "Boys", "Kids", "Baby"}:
            path.append(norm_dept)
    fam_label = FAMILY_LABELS.get(family)
    if fam_label and fam_label.casefold() != path[0].casefold():
        path.append(fam_label)
    leaf = subcategory or attr_value(record, "product_type")
    if leaf:
        leaf_label = leaf.replace("_", " ").title()
        if leaf_label.casefold() not in {p.casefold() for p in path}:
            path.append(leaf_label)
    return path
