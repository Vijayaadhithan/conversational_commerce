"""Reproducible inventory for the private demo catalog."""

import hashlib
import re

from psycopg.types.json import Jsonb

from app.clothing_sizes import WAIST_BY_INSEAM, WAIST_SIZE, waist_size

SOURCE = "simulated_demo"
VERSION = 1
LOW_STOCK = 4
SIZE_RUN = ("XS", "S", "M", "L", "XL", "2XL", "3XL")
LETTER_SIZES = {
    "extra small": "XS",
    "small": "S",
    "medium": "M",
    "large": "L",
    "extra large": "XL",
    "xxl": "2XL",
    "xxxl": "3XL",
}
VOLUME = re.compile(r"\b\d+(?:\.\d+)?\s*(?:fl\.?\s*oz\.?|ml)\b", re.I)


def available(row):
    """Legacy listing cards may omit inventory. Exclude known sold-out items."""
    return ((row.get("demo_inventory") or {}).get("quantity", 1) or 0) > 0


def stock_status(quantity):
    return "sold_out" if quantity == 0 else "low_stock" if quantity <= LOW_STOCK else "in_stock"


def _number(seed):
    return int.from_bytes(hashlib.blake2s(seed.encode(), digest_size=8).digest(), "big")


def _claim(record, key, limit=60):
    claim = record.get("attributes", {}).get(key) or {}
    value = claim.get("value")
    if isinstance(value, str) and 0 < len(value.strip()) <= limit:
        return " ".join(value.split())
    return ""


def normalize_demo_size(value):
    return LETTER_SIZES.get(value.casefold(), value.upper() if value.upper() in SIZE_RUN else value)


def _options(record, axis, selected):
    value = _claim(record, axis + "_options", 400)
    if not value or re.search(r"\brandom(?:ly)?\b|\bshipped\b", value, re.I):
        return []
    parts = re.split(r"\s*[,;|]\s*|\s+and\s+", value, flags=re.I)
    choices = [
        normalize_demo_size(part) if axis == "size" else part
        for part in parts
        if 0 < len(part) <= 22
    ]
    if selected:
        choices.insert(0, selected)
    unique = {}
    for part in choices:
        unique.setdefault(part.casefold(), part)
    return list(unique.values())[:6]


def fixed_size(record):
    """A single explicit title measurement outranks generated sizes."""
    title = record["title"]
    if record["category"]["family"] == "apparel" and re.search(
        r"\b(?:jeans|trousers|pants|shorts|chinos)\b", title, re.I
    ):
        match = WAIST_SIZE.search(title) or WAIST_BY_INSEAM.search(title)
        if match:
            width, length = waist_size(match[0])
            return "W" + width + (" L" + length if length else "")
    if record["category"]["family"] == "footwear":
        matches = list(
            re.finditer(
                r"\b(?:(US|UK|EU)\s+(\d{1,2}(?:\.5)?)|(\d{1,2}(?:\.5)?)\s+(?:[MWN] )?(US|UK|EU))(?!\w|[./-]\d)",
                title,
                re.I,
            )
        )
        if len(matches) == 1 and not re.search(r"\d\s*[-/]\s*\d", title):
            m = matches[0]
            return (m[1] or m[4]).upper() + " " + (m[2] or m[3])
    return None


def _variant_options(record, *, legacy=False):
    title = record["title"]
    family = record["category"]["family"]
    size = normalize_demo_size(_claim(record, "size"))
    color = _claim(record, "color")
    volume = _claim(record, "volume")
    if not volume and record["category"]["domain"] == "beauty":
        match = VOLUME.search(title)
        volume = match.group() if match else ""
    selected = {k: v for k, v in (("size", size), ("color", color), ("volume", volume)) if v}
    if not legacy and (fixed := fixed_size(record)):
        return [dict(selected, size=fixed)]
    for axis in ("size", "color"):
        choices = _options(record, axis, selected.get(axis))
        if len(choices) > 1:
            # Listed options do not establish a cross-product of colors and sizes.
            return [
                selected if choice == selected.get(axis) else {axis: choice} for choice in choices
            ]

    child = re.search(
        r"\b(kids?|child(?:ren)?|infant|toddler|boys?|girls?|youth|baby)\b", title, re.I
    )
    if (
        not child
        and family == "apparel"
        and re.search(
            r"\b(shirts?|tees?|blouses?|jackets?|sweaters?|cardigans?|hoodies?|dress(?:es)?)\b",
            title,
            re.I,
        )
    ):
        if not size:
            match = re.search(
                r"\b(?:size[ :]+)?(XS|S|M|L|XL|2XL|3XL|Small|Medium|Large)\s*$", title, re.I
            )
            numeric = re.search(r"\b(?:size[ :]+\d{1,2}|\d{1,2}\s+1/2)\s*$", title, re.I)
            size = normalize_demo_size(match[1]) if match else numeric[0].strip() if numeric else ""
            if size:
                selected["size"] = size
        if size in SIZE_RUN or not size:
            middle = SIZE_RUN.index(size) if size else 2
            start = min(max(0, middle - 1), len(SIZE_RUN) - 4)
            return [dict(selected, size=value) for value in SIZE_RUN[start : start + 4]]

    adult = re.search(r"\b(?:women|men)(?:['’]?s)?\b", title, re.I)
    if (
        family == "footwear"
        and adult
        and not child
        and re.search(r"\b(shoes?|sneakers?|trainers?|boots?|sandals?|loafers?)\b", title, re.I)
    ):
        explicit = re.search(r"\bUS\s*(\d{1,2}(?:\.5)?)\b", f"{title} {size}", re.I)
        center = (
            float(explicit[1]) if explicit else (8 if adult[0].lower().startswith("women") else 10)
        )
        if 4 <= center <= 14 and (explicit or not size):
            return [
                dict(selected, size=f"US {step:g}") for step in (center - 0.5, center, center + 0.5)
            ]
    return [selected]


def seeded_inventory(record, *, legacy=False):
    product_id = record["product_id"]
    seed = _number(f"demo-{VERSION}/{product_id}")
    bucket = seed % 100
    quantity = 0 if bucket < 9 else 1 + seed % LOW_STOCK if bucket < 24 else 8 + seed % 43
    options = _variant_options(record, legacy=legacy)
    # A product with several options can have an unavailable variant while other
    # options remain in stock. Sum the actual variant quantities for every surface.
    slots = list(range(len(options)))
    if len(slots) > 1 and seed % 3 == 0:
        slots.remove(seed % len(slots))
    even, remainder = divmod(quantity, len(slots))
    quantities = {slot: even + (i < remainder) for i, slot in enumerate(slots)}
    variants = []
    for index, values in enumerate(options):
        option_key = "/".join(f"{key}={value.casefold()}" for key, value in sorted(values.items()))
        sku = f"DEMO-{product_id.split(':')[-1]}-{_number(option_key):016X}"
        available = quantities.get(index, 0)
        variants.append(
            {
                "sku": sku,
                "options": values,
                "quantity": available,
                "status": stock_status(available),
            }
        )
    return quantity, variants


def inventory_payload(quantity, variants):
    if quantity is None:
        return None
    return {
        "source": SOURCE,
        "version": VERSION,
        "status": stock_status(quantity),
        "quantity": quantity,
        "variants": variants,
    }


def inventory_question(message):
    text = message.strip()
    return bool(
        re.match(r"^(?:is|are|what|which|how many|does|do)\b", text, re.I)
        and re.search(
            r"\b(?:in stock|sold out|stock (?:left|level)|units? (?:left|available)|"
            r"(?:sizes?|colou?rs?|variants?) (?:\w+ ){0,3}(?:available|left)|"
            r"available (?:sizes?|colou?rs?|variants?)|available in (?:my )?size)\b",
            text,
            re.I,
        )
        and not re.search(r"\b(?:amazon|live|actually|really|deliver\w*|shipp\w*)\b", text, re.I)
    )


def inventory_reply(products):
    lines = []
    for product in products:
        inventory = product.get("demo_inventory")
        if not inventory:
            lines.append(f"{product['title']} · Reopen this product to see its demo inventory.")
            continue
        options = [
            " / ".join(variant["options"].values()) + f" ({variant['quantity']} left)"
            for variant in inventory["variants"]
            if variant["options"]
        ]
        stock = f"{inventory['quantity']} available" if inventory["quantity"] else "sold out"
        line = f"{product['title']} · {stock}"
        lines.append(line + (" · " + ", ".join(options) if options else ""))
    return "Simulated demo inventory\n\n" + "\n".join(lines)


def seed_missing_inventory(db, import_id=None):
    """Fill missing rows under the caller's catalog publication lock."""
    where = "AND p.import_id = %s" if import_id else ""
    total = 0
    with db.cursor(name="demo_inventory_seed") as source:
        source.execute(
            """SELECT p.import_id, p.product_id, p.title, p.domain, p.family, p.attributes
            FROM commerce.catalog_products p
            WHERE NOT EXISTS (SELECT 1 FROM commerce.demo_inventory d
                              WHERE d.import_id=p.import_id AND d.product_id=p.product_id) """
            + where,
            (import_id,) if import_id else (),
        )
        while batch := source.fetchmany(1000):
            with db.cursor().copy(
                "COPY commerce.demo_inventory(import_id, product_id, quantity, variants) FROM STDIN"
            ) as copy:
                for snapshot, product_id, title, domain, family, attributes in batch:
                    quantity, variants = seeded_inventory(
                        {
                            "product_id": product_id,
                            "title": title,
                            "category": {"domain": domain, "family": family},
                            "attributes": attributes,
                        }
                    )
                    copy.write_row((snapshot, product_id, quantity, Jsonb(variants)))
                    total += 1
    return total
