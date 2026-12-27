"""Extract extended, evidence-backed retail attributes from raw listings."""

import re

from app.catalog_enrichment import claim
from app.catalog_fields import COLOR_FAMILIES, clean_brand_name, clean_text
from app.storefronts import FAMILY_STOREFRONT

EXTENDED_DETAIL_KEYS = {
    "closure_type": ("closure type", "closure"),
    "heel_type": ("heel type", "heel height"),
    "water_resistance": ("water resistance level", "water resistance", "waterproof"),
    "metal_type": ("metal type", "metal"),
    "watch_movement": ("watch movement", "movement"),
    "finish": ("finish type", "finish"),
    "care_instructions": ("care instructions", "product care instructions"),
    "dimensions": (
        "item dimensions lxwxh",
        "product dimensions",
        "package dimensions",
        "dimensions",
    ),
    "material_type_free": ("material type free", "material free"),
    "scent": ("scent", "fragrance"),
    "item_form": ("item form", "form"),
    "unit_count": ("unit count", "number of items"),
    "style": ("style", "lifestyle"),
    "occasion": ("occasion", "occasion type"),
    "pattern": ("pattern", "pattern type"),
    "fit": ("fit type", "fit"),
    "sole_material": ("sole material",),
    "outer_material": ("outer material",),
}

TITLE_ATTR_PATTERNS = {
    "closure_type": re.compile(
        r"\b(lace[- ]up|slip[- ]on|zip[- ]?up|zipper|button[- ]down|button[- ]up|buckle|hook and loop|velcro|drawstring|pull[- ]on|magnetic clasp|lobster clasp)\b",
        re.I,
    ),
    "heel_type": re.compile(
        r"\b(stiletto|block heel|wedge heel|wedge|platform|kitten heel|low heel|chunky heel|flat heel)\b",
        re.I,
    ),
    "activity": re.compile(
        r"\b(trail running|running|walking|cross[- ]training|training|hiking|basketball|tennis|yoga|workout|gym|golf|skateboarding|cycling)\b",
        re.I,
    ),
    "water_resistance": re.compile(
        r"\b(waterproof|water[- ]resistant|water[- ]repellent|weatherproof)\b",
        re.I,
    ),
    "metal_type": re.compile(
        r"\b(925 sterling silver|sterling silver|18k gold|14k gold|10k gold|rose gold|white gold|yellow gold|gold plated|stainless steel|titanium|platinum|tungsten|brass)\b",
        re.I,
    ),
    "watch_movement": re.compile(
        r"\b(japanese quartz|swiss quartz|quartz|automatic|mechanical|solar powered|chronograph|digital)\b",
        re.I,
    ),
    "finish": re.compile(
        r"\b(matte|satin|glossy|dewy|shimmer|luminous|sheer|velvet matte|metallic)\b",
        re.I,
    ),
    "material": re.compile(
        r"\b(genuine leather|faux leather|vegan leather|full[- ]grain leather|suede|nubuck|canvas|denim|100% cotton|organic cotton|cotton blend|merino wool|cashmere|linen|silk|satin|velvet|fleece|corduroy|polyester|nylon|mesh|knit|rubber|eva)\b",
        re.I,
    ),
    "care_instructions": re.compile(
        r"\b(machine wash(?:able)?|hand wash only|hand wash|dry clean only|spot clean|wipe clean)\b",
        re.I,
    ),
    "pattern": re.compile(
        r"\b(floral|striped|plaid|checkered|polka dot|paisley|solid|camo|camouflage|leopard|animal print|tie[- ]dye|houndstooth|herringbone|colorblock)\b",
        re.I,
    ),
    "style": re.compile(
        r"\b(vintage|retro|minimalist|classic|boho|bohemian|athletic|sporty|streetwear|modern|elegant|preppy|western|military|utility)\b",
        re.I,
    ),
    "occasion": re.compile(
        r"\b(casual|formal|office|business|wedding|party|cocktail|evening|beach|travel|outdoor|work|everyday|athletic|loungewear)\b",
        re.I,
    ),
}

FREE_FROM_RE = re.compile(
    r"\b(paraben[- ]free|sulfate[- ]free|phthalate[- ]free|cruelty[- ]free|silicone[- ]free|"
    r"alcohol[- ]free|gluten[- ]free|oil[- ]free|dye[- ]free|vegan|hypoallergenic|non[- ]comedogenic)\b",
    re.I,
)
FRAGRANCE_FREE_RE = re.compile(r"\bfragrance[- ]free\b", re.I)
NEG_RE = re.compile(r"\b(not|no|never|isn't|aren't)\s+fragrance[- ]free\b", re.I)

COLOR_TOKENS = [
    (tok, fam)
    for fam, toks in COLOR_FAMILIES.items()
    for tok in toks
    if tok
    not in {
        "multi",
        "floral",
        "plaid",
        "striped",
        "camo",
        "leopard",
        "sand",
        "ash",
        "moss",
        "honey",
    }
]
COLOR_RE = re.compile(
    r"\b("
    + "|".join(re.escape(tok) for tok, _ in sorted(COLOR_TOKENS, key=lambda x: -len(x[0])))
    + r")\b",
    re.I,
)


def extract_extended_attributes(record, raw_info):
    attrs = dict(record.get("attributes") or {})
    details = raw_info.get("details") if isinstance(raw_info.get("details"), dict) else {}
    title = record["title"]
    domain = record["category"]["domain"]
    family = record["category"]["family"]
    storefront = FAMILY_STOREFRONT.get(family, "fashion")

    # 1. Extract from raw details dict
    for attr_name, aliases in EXTENDED_DETAIL_KEYS.items():
        if attrs.get(attr_name):
            continue
        for k, v in details.items():
            if k.strip().casefold() in aliases:
                cv = clean_text(str(v))
                if (
                    cv
                    and cv.casefold() not in {"n/a", "none", "null", "unknown"}
                    and len(cv) <= 180
                ):
                    attrs[attr_name] = claim(
                        cv, "/details/" + k.replace("~", "~0").replace("/", "~1")
                    )
                    break

    # 2. Extract from title & features (storefront-gated so beauty terms don't leak into shoes etc.)
    text_sources = [("/title", title)] + [
        (f"/features/{i}", line) for i, line in enumerate(record["content"].get("features") or ())
    ]
    allowed_keys = {
        "clothing": (
            "material",
            "closure_type",
            "care_instructions",
            "pattern",
            "style",
            "occasion",
            "water_resistance",
        ),
        "footwear": (
            "material",
            "closure_type",
            "heel_type",
            "activity",
            "water_resistance",
            "style",
            "occasion",
        ),
        "fashion": (
            "material",
            "closure_type",
            "metal_type",
            "watch_movement",
            "water_resistance",
            "style",
            "occasion",
            "pattern",
        ),
        "beauty": ("finish", "care_instructions", "water_resistance"),
    }.get(storefront, ("material", "style"))

    for key in allowed_keys:
        if attrs.get(key):
            continue
        pat = TITLE_ATTR_PATTERNS[key]
        for field, text in text_sources:
            m = pat.search(text)
            if m:
                attrs[key] = claim(m.group(1).strip().title(), field)
                break

    # 3. Color extraction from title if missing
    if not attrs.get("color"):
        m = COLOR_RE.search(title)
        if m:
            attrs["color"] = claim(m.group(1).strip().title(), "/title")

    # 4. Beauty-specific explicit free-from & fragrance_free claims
    if domain == "beauty":
        all_text = " ".join(
            [
                title,
                *(record["content"].get("features") or ()),
                *(record["content"].get("description") or ()),
            ]
        )
        if not attrs.get("material_type_free"):
            found = []
            for m in FREE_FROM_RE.finditer(all_text):
                label = m.group(1).strip().title()
                if label not in found:
                    found.append(label)
            if found:
                attrs["material_type_free"] = claim(", ".join(found[:5]), "/content")
        if (
            "fragrance_free" not in attrs
            and FRAGRANCE_FREE_RE.search(all_text)
            and not NEG_RE.search(all_text)
        ):
            attrs["fragrance_free"] = claim(True, "/content")

    # 5. Clean brand resolution into record["brand"] if still null
    if not record.get("brand"):
        resolved = clean_brand_name(None, record.get("store"))
        if resolved:
            record["brand"] = claim(resolved, "/store")

    record["attributes"] = attrs
    return record
