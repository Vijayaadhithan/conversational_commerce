"""Listing identity and visible ranking cautions, never inferred suitability."""

import re

# Alternatives within one entry describe the same product, not a multi-product kit.
PRODUCT_TYPES = {
    "skin_care": [
        r"moisturi[sz]er|face cream|face lotion",
        r"cleanser",
        r"serum",
        r"sunscreen",
        r"body lotion",
        r"face mask",
        r"(?:chemical |acid |facial )?peel",
    ],
    "hair_care": [r"shampoo", r"conditioner", r"hair oil", r"hair spray", r"hair dye", r"wig"],
    "makeup": [r"lipstick", r"lip gloss", r"mascara", r"eyeliner", r"foundation", r"nail polish"],
    "apparel": [
        r"t[ -]?shirt|shirt|tee",
        r"blouse",
        r"blazer",
        r"sock",
        r"handkerchief|hankie",
        r"dress",
        r"jeans",
        r"pants",
        r"jacket",
        r"hoodie",
        r"sweater",
        r"skirt",
        r"leggings",
        r"shorts",
    ],
    "footwear": [
        r"running[ -](?:shoe|sneaker)|sneaker|shoe",
        r"sandal",
        r"boot",
        r"slipper",
        r"loafer",
    ],
    "bags": [
        r"handbag|purse|cross[ -]?body(?: bag)?|shoulder bag",
        r"backpack",
        r"wallet",
        r"tote bag",
    ],
    "jewelry": [r"necklace|necklace pendant", r"earring", r"bracelet", r"ring", r"brooch"],
    "fragrance": [r"perfume|eau de parfum|eau de toilette", r"cologne"],
    "shaving": [r"razor blade|replacement blade|razor cartridge", r"razor|shaver"],
}
ACCESSORIES = re.compile(
    r"\b(?:shoe charms?|lipstick (?:holders?|containers?|brooch)|(?:handbag|purse|bag) (?:organizers?|inserts?|liners?)|"
    r"empty (?:lipstick )?tubes?|shoe (?:cleaners?|laces?|insoles?))\b",
    re.I,
)
CHILD = r"\b(?:girls?|boys?|kids?|child(?:ren)?|toddlers?|junior|baby|infant)\b"
BUNDLE = r"\b(?:sets?|kits?|\d+[ -]?(?:piece|pcs?|pack))\b"
PERSONALIZED = r"\b(?:personalized|personalised|custom(?:ized|ised)?|nameplate)\b"


def title_product_type(title, family):
    accessory = ACCESSORIES.search(title)
    if accessory:
        return accessory.group()
    matches = [
        match
        for pattern in PRODUCT_TYPES.get(family, [])
        if (match := re.search(r"\b(?:" + pattern + r")s?\b", title, re.I))
    ]
    return matches[0].group() if len(matches) == 1 else None


def keyword_heavy(text):
    words = re.findall(r"[a-z]+", text.lower())
    # Repeated keyword inventories are weaker evidence than a descriptive clause.
    repeated = any(
        words.count(word) >= 5
        for word in set(words)
        if word not in {"the", "a", "and", "of", "to", "for", "with", "in", "is", "your"}
    )
    inventory = len(
        set(words) & {"sale", "prime", "clearance", "price", "cheap", "buy"}
    ) >= 3 and not re.search(r"[.!?;]", text)
    return len(words) >= 30 and (repeated or inventory)


def listing_quality(record, request, evidence):
    title = record.get("title", "")
    goal = request.product_goal
    context = " ".join([goal, *request.concerns, *map(str, request.filters.attributes.values())])
    cautions = []

    def caution(code, text, field="/title", excerpt=title):
        cautions.append({"code": code, "text": text, "evidence": {"field": field, "text": excerpt}})

    if goal:
        if re.search(BUNDLE, title, re.I) and not re.search(BUNDLE + r"|\bbundle\b", context, re.I):
            caution(
                "bundle",
                "This listing is a set or multipack; check its included items and quantities.",
            )
        if re.search(PERSONALIZED, title, re.I) and not re.search(PERSONALIZED, context, re.I):
            caution(
                "personalization",
                "This listing requires personalization, which you have not requested.",
            )
        crafts = r"\b(?:DIY|jewelry making|craft supplies)\b"
        if re.search(crafts, title, re.I) and not re.search(crafts, context, re.I):
            caution(
                "unrequested_format",
                "This listing is for craft or jewelry-making supplies you have not requested.",
            )
        storage_case = r"\b(?:(?:sun|eye)?glasses?|jewelry|watch)\s+(?:storage\s+)?(?:cases?|boxes?|organizers?)\b"
        if re.search(storage_case, title, re.I) and not re.search(
            r"\b(?:cases?|boxes?|organizers?|storage)\b", context, re.I
        ):
            caution(
                "unrequested_format",
                "This is an accessory storage case, rather than an accessory to wear.",
            )
        costume = r"\b(?:costum\w*|cosplay|halloween|christmas|xmas|novelty|steampunk|vampire|medieval|renaissance|gothic|game of thrones)\b"
        if re.search(costume, title, re.I) and not re.search(costume, context, re.I):
            caution(
                "unrequested_format", "This is a costume or themed item you have not requested."
            )
        wedding_novelty = (
            r"\b(?:bride and groom|mr\.? and mrs\.?|newlywed|bachelorette|party decorations)\b"
        )
        if (
            re.search(wedding_novelty, title, re.I)
            and re.search(r"\b(?:caps?|hats?|can coolers?|party decorations)\b", title, re.I)
            and not re.search(
                r"\b(?:caps?|hats?|can coolers?|party decorations|novelty|bachelorette)\b",
                context,
                re.I,
            )
        ):
            caution(
                "unrequested_format",
                "This is a novelty or party accessory you have not requested.",
            )
        professional = r"\b(?:salon|stylist|hairdress\w*|cosmetology|scrubs?|chef)\b"
        if (
            record.get("category", {}).get("family") == "apparel"
            and re.search(professional, title, re.I)
            and not re.search(professional, context, re.I)
        ):
            caution("unrequested_format", "This is specialist workwear you have not requested.")
        sports_uniform = (
            r"\b(?:cycling|soccer|football|basketball|baseball)\s+(?:jerseys?|uniforms?)\b"
        )
        if (
            record.get("category", {}).get("family") == "apparel"
            and re.search(sports_uniform, title, re.I)
            and not re.search(
                r"\b(?:cycling|soccer|football|basketball|baseball|jerseys?|uniforms?)\b",
                context,
                re.I,
            )
        ):
            caution("unrequested_format", "This is sports teamwear you have not requested.")
        workout = (
            r"\b(?:yoga sets?|sports bras?|gym (?:sets?|fitness)|running tights|jogging leggings)\b"
        )
        if (
            record.get("category", {}).get("family") == "apparel"
            and re.search(r"\boffice\b|\bbusiness (?:casual|attire)\b", context, re.I)
            and re.search(workout, title, re.I)
            and not re.search(
                r"\b(?:yoga|gym|workout|fitness|jogging|running|sports bra)\b", context, re.I
            )
        ):
            caution(
                "unrequested_format",
                "This is exercise clothing; the title does not establish an office outfit.",
            )
        if (
            request.filters.audience not in {"baby", "newborn"}
            and re.search(CHILD, title, re.I)
            and not re.search(CHILD, context, re.I)
        ):
            # Mixed women/girls marketing does not establish a child-only item.
            if not re.search(r"\b(?:women|men|adult|unisex)\b", title, re.I):
                caution(
                    "child_sizing",
                    "This listing names a child recipient; check the intended recipient and sizing.",
                )
        if (
            record.get("category", {}).get("family") == "footwear"
            and re.search(r"\bwalking\b", context, re.I)
            and re.search(r"\brubber\b.*\bknee boots?\b", title, re.I)
            and not re.search(
                r"\b(?:rubber|knee boots?|rain|waterproof|work boots?)\b", context, re.I
            )
        ):
            caution(
                "unrequested_format",
                "This is a rubber knee boot, a specific format you have not requested for walking.",
            )
        indoor_footwear = r"\b(?:shower|bathroom|bedroom|house|spa)\b"
        if (
            record.get("category", {}).get("family") == "footwear"
            and re.search(r"\bwalking\b", context, re.I)
            and re.search(indoor_footwear, title, re.I)
            and re.search(r"\b(?:slippers?|slides?|shoes?)\b", title, re.I)
            and not re.search(indoor_footwear + r"|\bslippers?\b", context, re.I)
        ):
            caution(
                "unrequested_format",
                "This listing names indoor or shower footwear; that does not establish an all-day walking option.",
            )
        if re.search(r"\b(?:chemical|acid) peel\b", title, re.I) and not re.search(
            r"\bpeel\b", context, re.I
        ):
            caution(
                "unrequested_format",
                "This is a chemical/acid peel, a specific product format you have not requested; ingredient preferences remain unverified.",
            )
    if "conflicting_material_composition" in record.get("quality", {}).get("warnings", []):
        sources = [
            (field, text)
            for name in ("features", "description")
            for field, text in zip(
                record.get("content_source_fields", {}).get(name, []),
                record.get("content", {}).get(name, []),
            )
            if re.search(
                r"\d+%\s*(?:cotton|polyester|spandex|elastane|nylon|linen|wool|silk|rayon|viscose|acrylic)",
                text,
                re.I,
            )
        ]
        field, text = sources[0] if sources else ("/title", title)
        caution(
            "conflicting_material",
            "The listing contains conflicting material composition claims; composition is unconfirmed.",
            field,
            text,
        )
        cautions[-1]["other_evidence"] = [{"field": f, "text": t} for f, t in sources[1:2]]
    feedback_conflicts = []
    if request.avoid_terms:
        from app.listing_explanations import evidence_fields, support_for

        fields = list(evidence_fields(record))
        for term in request.avoid_terms:
            pattern = r"(?<!\w)" + re.escape(term).replace(r"\ ", r"\s+") + r"(?:s|es)?(?!\w)"
            found = next(
                (
                    (field, text, match)
                    for field, text in fields
                    for match in re.finditer(pattern, text, re.I)
                    if support_for(text, match) != "negated"
                    and not re.search(
                        r"\bnon[- ]$", text[max(0, match.start() - 5) : match.start()], re.I
                    )
                ),
                None,
            )
            if found:
                field, text, match = found
                feedback_conflicts.append(term)
                caution(
                    "feedback_overlap",
                    f"This listing mentions ‘{term}’, wording related to your negative feedback.",
                    field,
                    text[max(0, match.start() - 50) : match.end() + 100],
                )
    supported = sum(item.get("support") == "positive" for item in evidence)
    contradicted = sum(item.get("support") in {"negated", "mixed"} for item in evidence)
    return {
        "cautions": cautions,
        "supported_concerns": supported,
        "contradicted_concerns": contradicted,
        "unverified_concerns": sum(item.get("support") != "positive" for item in evidence),
        "feedback_conflicts": feedback_conflicts,
    }


def prioritize_listing_evidence(response, request):
    """Stable order within quality groups preserves the model/RRF ranking.

    Soft concerns are never eligibility filters. Partial matches remain available
    with explicit explanations; hard filters have already bounded this candidate set.
    """
    if not request.product_goal and not request.concerns:
        response["results"] = response["results"][: request.limit]
        return response

    def key(row):
        quality = row.get("listing_quality", {})
        cautions = quality.get("cautions", [])
        serious = any(
            c["code"] in {"conflicting_material", "child_sizing", "unrequested_format"}
            for c in cautions
        )
        return (
            bool(quality.get("contradicted_concerns"))
            or serious
            or bool(quality.get("feedback_conflicts")),
            -quality.get("supported_concerns", 0),
            bool(cautions),
        )

    ordered = sorted(response["results"], key=key)
    # Prefer fewer useful options to filling the list with contradicted preferences
    # or unrequested specialist formats when ordinary options are available.
    useful = [row for row in ordered if not key(row)[0]]
    candidates = useful or ordered
    best_support = max(
        (row.get("listing_quality", {}).get("supported_concerns", 0) for row in candidates),
        default=0,
    )
    supported = [
        row
        for row in candidates
        if best_support and row.get("listing_quality", {}).get("supported_concerns") == best_support
    ]
    selected, duplicates = [], 0
    for row in supported or candidates:
        if any(same_listing_style(row, previous) for previous in selected):
            duplicates += 1
            continue
        selected.append(row)
        if len(selected) == request.limit:
            break
    response["results"] = selected
    response["selection"] = {"near_duplicates_skipped": duplicates}
    for rank, row in enumerate(response["results"], 1):
        row["ranking"]["evidence_rank"] = rank
    response["method"] += "+listing_evidence"
    return response


def same_listing_style(left, right):
    """Conservatively collapse repeated listings within the same brand/category.

    Preserve differing model numbers, quantities and sizes. Similarity never
    introduces a new candidate or overrides the earlier evidence ranking.
    """

    def identity(row):
        brand = row.get("brand") or {}
        return (str(brand.get("value", "")).casefold(), row.get("category", {}))

    if identity(left) != identity(right):
        return False
    a, b = (re.findall(r"\w+", row.get("title", "").casefold()) for row in (left, right))
    if not a or not b:
        return False
    if a == b:
        return True
    if not identity(left)[0] or min(len(a), len(b)) < 8:
        return False
    if {word for word in a if any(c.isdigit() for c in word)} != {
        word for word in b if any(c.isdigit() for c in word)
    }:
        return False
    return len(set(a) & set(b)) / len(set(a) | set(b)) >= 0.92
