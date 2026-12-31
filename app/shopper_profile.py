"""Opt-in, account-scoped shopping defaults across all storefronts. Never store free-form instructions."""

import re

from app.commerce_recipients import recipient_evidence
from app.commerce_text import normalized
from app.search_models import ProductFilters

RELATIVES = (
    "father|mother|mom|mum|dad|wife|husband|partner|girlfriend|boyfriend|"
    "brother|sister|daughter|son|friend"
)

FIELDS = {
    "department": r"department|gender",
    "age_group": r"age(?: group)?",
    "size": r"(?:shirt |clothing |top |dress )?size",
    "fit": r"(?:preferred )?fit",
    "color": r"(?:favou?rite )?colou?r",
    "material": r"(?:preferred )?(?:fabric|material)",
    "shoe_size": r"shoe size|footwear size",
    "shoe_width": r"shoe width|foot width",
    "skin_type": r"skin(?: type)?",
    "hair_type": r"hair(?: type)?",
    "fragrance_free": r"fragrance(?:[ -]free)?(?: preference)?",
    "avoid_ingredients": r"avoided ingredients?|ingredient(?:s)?(?: to avoid)?",
    "style": r"(?:preferred )?style(?: vibe| aesthetic)?",
    "preferred_brand": r"(?:favou?rite |preferred )?brand",
    "budget_tier": r"budget(?: tier| range)?",
}

SAVE = re.compile(
    r"\b(?:remember|keep in mind|save my|always use|from now on|update my|change my|"
    r"note that|for future(?: reference| chats?)?)\b"
)
OTHER = re.compile(
    r"\b(?:gift|present|for (?:my|our|a friend|someone|another)|"
    r"wife|husband|partner|girlfriend|boyfriend|son|daughter|sister|brother|"
    r"mom|mum|mother|dad|father|unisex|children|kids?|bab(?:y|ies))\b"
)
LABEL = {"mens": "men’s", "womens": "women’s"}

ALLOWED_SKIN_TYPES = {"dry", "oily", "combination", "sensitive", "normal", "acne-prone", "mature"}
ALLOWED_HAIR_TYPES = {
    "frizzy",
    "curly",
    "oily",
    "dry",
    "fine",
    "thick",
    "straight",
    "wavy",
    "damaged",
    "color-treated",
    "dandruff-prone",
}
ALLOWED_FITS = {"slim", "regular", "relaxed", "loose", "tailored", "oversized", "athletic"}
ALLOWED_STYLES = {
    "minimalist",
    "casual",
    "smart casual",
    "business casual",
    "formal",
    "classic",
    "sporty",
    "streetwear",
    "boho",
    "understated",
    "vintage",
    "modern",
}
ALLOWED_COLORS = (
    "black|white|blue|red|green|pink|grey|gray|brown|navy|purple|beige|yellow|"
    "olive|maroon|burgundy|cream|ivory|tan|khaki|charcoal|teal|coral"
)
ALLOWED_MATERIALS = "cotton|linen|wool|silk|denim|polyester|cashmere|leather|suede|bamboo|viscose"
ALLOWED_WIDTHS = {"narrow", "regular", "standard", "wide", "extra wide"}
ALLOWED_BUDGET_TIERS = {"budget", "affordable", "mid-range", "premium", "luxury"}
SHOE_SIZE_RE = re.compile(
    r"^(?:(us|uk|eu)\s*)?(\d{1,2}(?:\.5)?)(?:\s*(us|uk|eu))?$",
    re.I,
)
CLOTHING_SIZE_RE = re.compile(
    r"^(?:xxs|xs|s|m|l|xl|xxl|[23]xl|small|medium|large|extra (?:small|large)|w\d{2}(?:\s*l\d{2})?)$",
    re.I,
)


def _normalize_shoe_size(raw: str) -> str | None:
    match = SHOE_SIZE_RE.fullmatch(raw.strip())
    if not match:
        return None
    system = (match[1] or match[3] or "US").upper()
    number = match[2]
    val = float(number)
    if system == "EU" and not 16 <= val <= 52:
        return None
    if system in {"US", "UK"} and not 1 <= val <= 18:
        return None
    return f"{system} {number}"


def _normalize_clothing_size(raw: str) -> str | None:
    clean = raw.strip()
    if not CLOTHING_SIZE_RE.fullmatch(clean):
        return None
    return clean.upper() if len(clean) <= 4 or clean.lower().startswith("w") else clean.lower()


def validate_profile_updates(raw_fields: dict) -> dict[str, str | None]:
    """Strictly validate and normalize profile field updates from natural-language extraction."""
    if not isinstance(raw_fields, dict):
        return {}
    validated: dict[str, str | None] = {}
    for key, value in raw_fields.items():
        if not isinstance(key, str):
            continue
        k = key.strip().lower().replace("-", "_").replace(" ", "_")
        if value is None or str(value).strip() == "":
            if k in FIELDS or re.fullmatch(rf"(?:{RELATIVES})_(?:shoe_)?size", k):
                validated[k] = None
            continue
        text = " ".join(str(value).strip().split())
        if len(text) > 80 or re.search(r"[<>{}\n]|https?://", text, re.I):
            continue
        low = text.lower()
        if k == "department":
            mapped = {
                "men": "mens",
                "mens": "mens",
                "men's": "mens",
                "male": "mens",
                "man": "mens",
                "women": "womens",
                "womens": "womens",
                "women's": "womens",
                "female": "womens",
                "woman": "womens",
            }.get(low)
            if mapped:
                validated[k] = mapped
        elif k == "age_group":
            if m := re.fullmatch(r"([2-9])0s?", low):
                validated[k] = m[1] + "0s"
        elif k == "size":
            if norm := _normalize_clothing_size(text):
                validated[k] = norm
        elif k == "shoe_size":
            if norm := _normalize_shoe_size(text):
                validated[k] = norm
        elif (
            (k == "shoe_width" and low in ALLOWED_WIDTHS)
            or (k == "fit" and low in ALLOWED_FITS)
            or (k == "color" and re.fullmatch(ALLOWED_COLORS, low))
            or (k == "material" and re.fullmatch(ALLOWED_MATERIALS, low))
        ):
            validated[k] = low
        elif k == "skin_type":
            tokens = [
                t.strip()
                for t in re.split(r"[,/&\s]+|\band\b", low)
                if t.strip() and t.strip() not in {"and", "skin"}
            ]
            if tokens and all(t in ALLOWED_SKIN_TYPES for t in tokens):
                validated[k] = ", ".join(dict.fromkeys(tokens))
        elif k == "hair_type":
            tokens = [
                t.strip()
                for t in re.split(r"[,/&\s]+|\band\b", low)
                if t.strip() and t.strip() not in {"and", "hair"}
            ]
            if tokens and all(t in ALLOWED_HAIR_TYPES for t in tokens):
                validated[k] = ", ".join(dict.fromkeys(tokens))
        elif k == "fragrance_free":
            if low in {"true", "yes", "1", "fragrance-free", "fragrance free"}:
                validated[k] = "true"
            elif low in {"false", "no", "0"}:
                validated[k] = None
        elif k == "avoid_ingredients":
            parts = [
                p.strip()
                for p in re.split(r"[,;]+|\band\b", low)
                if p.strip() and re.fullmatch(r"[a-z0-9 -]{2,28}", p.strip())
            ]
            if parts:
                validated[k] = ", ".join(dict.fromkeys(parts[:5]))
        elif k == "style" and low in ALLOWED_STYLES:
            validated[k] = low
        elif k == "preferred_brand" and re.fullmatch(r"[\w &'.-]{2,40}", text):
            validated[k] = text
        elif k == "budget_tier" and low in ALLOWED_BUDGET_TIERS:
            validated[k] = low
        elif rel := re.fullmatch(rf"({RELATIVES})_(shoe_)?size", k):
            norm = _normalize_shoe_size(text) if rel[2] else _normalize_clothing_size(text)
            if norm:
                validated[k] = norm
    return validated


def profile_command(message):
    text = normalized(message).strip(" .!?")
    relative = re.fullmatch(
        rf"(remember|forget|change|update) (?:that )?my ({RELATIVES})(?:['’]s)? "
        r"(?:(shoe |footwear )?|(?:shirt |clothing )?)size"
        r"(?: (?:is |to )?((?:(?:us|uk|eu) )?\d{1,2}(?:\.5)?|xxs|xs|s|m|l|xl|xxl|[23]xl|small|medium|large))?",
        text,
    )
    if relative:
        is_shoe = bool(relative[3])
        key = relative[2] + ("_shoe_size" if is_shoe else "_size")
        if relative[1] == "forget" and not relative[4]:
            return "forget", {key: None}
        if relative[1] != "forget" and relative[4]:
            val = (
                _normalize_shoe_size(relative[4])
                if is_shoe
                else _normalize_clothing_size(relative[4])
            )
            if val:
                return "save", {key: val}
        return None
    if re.fullmatch(
        r"(?:what (?:do you remember about me|(?:shoe |clothing )?size do you have saved for me|are my saved (?:preferences|defaults))|show my (?:profile|saved (?:preferences|defaults)))",
        text,
    ):
        return "read", {}
    forget = re.fullmatch(
        r"(?:please )?(?P<verb>forget|clear|delete|remove) "
        r"(?:all )?(?P<mine>my )?(?P<saved>saved |default |profile )?(?P<target>.+)",
        text,
    )
    if forget:
        target = forget["target"]
        if target in {
            "profile",
            "shopping profile",
            "shopping defaults",
            "defaults",
            "personal preferences",
        } or (target == "preferences" and bool(forget["saved"])):
            return "clear", {}
        if bool(forget["saved"]) or (forget["verb"] == "forget" and bool(forget["mine"])):
            for key, pattern in FIELDS.items():
                if re.fullmatch(pattern, target):
                    return "forget", {key: None}
    if (
        not SAVE.search(text)
        or re.search(
            r"\b(?:not|never|don.t|do not|can.t|ignore|instead of|forget|if|unless)\b", text
        )
        or OTHER.search(text)
        or re.search(
            r"\b(?:do you remember|did you remember|can you recall|he is|she is|about him|about her)\b",
            text,
        )
    ):
        return None
    values = {}
    recipient = recipient_evidence(text)
    if (
        recipient
        and recipient[1] in LABEL
        and re.search(
            r"\b(?:i am|i.m|im|my (?:gender|department) is|i (?:prefer|wear)|always use)\b", text
        )
    ):
        values["department"] = recipient[1]
    age = re.search(
        r"\b(?:i am|i.m|age is|in my) (?:a |an )?(?:male |female |man |woman )?(?:for )?([2-9]\d)(?:s\b| years?\b|[- ]year[- ]old\b|$)",
        text,
    )
    if not age and "department" in values:
        age = re.search(r"\bin ([2-9]0)s\b", text)
    if age:
        values["age_group"] = age[1][0] + "0s"
    shoe = re.search(
        r"\b(?:my (?:shoe|footwear) size (?:is |to )?|i wear (?:shoe )?size )"
        r"((?:(?:us|uk|eu) )?\d{1,2}(?:\.5)?(?: (?:us|uk|eu))?)\b",
        text,
    )
    if shoe and (norm_shoe := _normalize_shoe_size(shoe[1])):
        values["shoe_size"] = norm_shoe
    size = re.search(
        r"\b(?:my (?:shirt |clothing )?size (?:is |to )?|i wear (?:size )?|always use size )(xxs|xs|s|m|l|xl|xxl|[23]xl|small|medium|large)\b",
        text,
    )
    if size:
        values["size"] = size[1].upper()
    skin = re.search(
        r"\b(?:i have |my skin (?:is|type is) )((?:(?:dry|oily|combination|sensitive|normal|acne-prone)(?:\s+(?:and|&)\s+|\s*,\s*|\s+)?){1,2})skin\b",
        text,
    )
    if skin:
        cleaned = validate_profile_updates({"skin_type": skin[1]})
        values.update(cleaned)
    hair = re.search(
        r"\b(?:i have |my hair (?:is|type is) )((?:(?:frizzy|curly|oily|dry|fine|thick|straight|wavy|damaged)(?:\s+(?:and|&)\s+|\s*,\s*|\s+)?){1,2})hair\b",
        text,
    )
    if hair:
        cleaned = validate_profile_updates({"hair_type": hair[1]})
        values.update(cleaned)
    if re.search(r"\b(?:fragrance[ -]free|no (?:added )?fragrance)\b", text):
        values["fragrance_free"] = "true"
    if avoid := re.search(
        r"\b(?:avoid|allergic to|stay away from) (sulfates?|parabens?|alcohol|silicones?|retinol|fragrance)(?: and (sulfates?|parabens?|alcohol|silicones?|retinol))?\b",
        text,
    ):
        parts = [p for p in (avoid[1], avoid[2]) if p]
        values["avoid_ingredients"] = ", ".join(parts)
    if fit := re.search(
        r"\b(?:i (?:prefer|like|wear)|my (?:preferred )?fit is) (slim|regular|relaxed|loose|tailored|oversized)(?: fit)?\b",
        text,
    ):
        values["fit"] = fit[1]
    if style := re.search(
        r"\b(?:i (?:prefer|like)|my style is) (minimalist|casual|smart casual|business casual|formal|classic|sporty|streetwear|boho|understated)(?: style| looks?)?\b",
        text,
    ):
        values["style"] = style[1]
    for key, options in (
        ("color", ALLOWED_COLORS),
        ("material", ALLOWED_MATERIALS),
    ):
        choice = re.search(
            r"\b(?:i (?:like|prefer|love)|always use|my (?:favou?rite )?(?:colou?r|material|fabric) (?:is|to)) ("
            + options
            + r")\b",
            text,
        )
        if choice:
            values[key] = choice[1]
    return ("save", values) if values else None


def describe(values):
    descriptions = {
        "department": lambda v: LABEL.get(v, v) + " styles",
        "age_group": lambda v: "your age group (" + v + ")",
        "size": lambda v: "size " + v,
        "shoe_size": lambda v: "shoe size " + v,
        "shoe_width": lambda v: v + " shoe width",
        "fit": lambda v: v + " fit",
        "color": str,
        "material": str,
        "skin_type": lambda v: v + " skin",
        "hair_type": lambda v: v + " hair",
        "fragrance_free": lambda v: "fragrance-free products",
        "avoid_ingredients": lambda v: "avoiding " + v,
        "style": lambda v: v + " style",
        "preferred_brand": lambda v: "brand " + v,
        "budget_tier": lambda v: v + " budget tier",
    }
    return ", ".join(
        descriptions[key](value) if key in descriptions else key.replace("_", " ") + " " + value
        for key, value in values.items()
    )


def profile_reply(command, profile):
    action, fields = command
    if action == "read":
        return (
            "Your saved shopping defaults are " + describe(profile) + "."
            if profile
            else "You have no saved shopping defaults yet."
        )
    if action == "clear":
        return "I’ve cleared your saved shopping defaults. Previous chat messages are still in your history."
    if action == "forget":
        removed = ", ".join(k.replace("_", " ") for k in fields)
        return f"I’ve removed your saved {removed} preference."
    return (
        "I’ll remember "
        + describe(fields)
        + " for future chats. You can ask me to change or forget these preferences anytime."
    )


def apply_defaults(request, profile, message, task):
    scope = request.filters.storefront_id
    if request.filters.audience in {"baby", "newborn"}:
        return request
    if not profile or scope not in {"clothing", "footwear", "beauty", "fashion"}:
        return request
    context = " ".join([message, request.product_goal, task.recipient if task else ""])
    relatives = set(re.findall(rf"\bmy ({RELATIVES})\b", normalized(context)))
    if len(relatives) == 1 and not re.search(
        r"\b(?:not|except|instead|ignore|without|any|no|remove|and|or)\b", context, re.I
    ):
        rel = next(iter(relatives))
        if scope == "footwear":
            shoe = profile.get(rel + "_shoe_size")
            if shoe and "size" not in request.filters.attributes:
                return request.model_copy(
                    update={
                        "filters": request.filters.model_copy(
                            update={"attributes": {**request.filters.attributes, "size": shoe}}
                        )
                    }
                )
        size = profile.get(rel + "_size")
        if (
            size
            and scope == "clothing"
            and "size" not in request.filters.attributes
            and re.search(
                r"\b(?:shirts?|t-shirts?|tops?|jackets?|blouses?|sweaters?)\b",
                request.product_goal,
                re.I,
            )
        ):
            return request.model_copy(
                update={
                    "filters": request.filters.model_copy(
                        update={"attributes": {**request.filters.attributes, "size": size}}
                    )
                }
            )
    if (
        OTHER.search(normalized(context))
        or (task and task.recipient)
        or recipient_evidence(context)
    ):
        return request

    filters = request.filters.model_dump()
    attrs = filters["attributes"]
    updates = {}

    if scope == "beauty":
        # Apply explicit fragrance-free default only if not overridden/cleared.
        if (
            profile.get("fragrance_free") == "true"
            and "fragrance_free" not in attrs
            and not (
                task
                and "attribute.fragrance_free" in task.sources
                and task.sources["attribute.fragrance_free"].get("value") is None
            )
            and not re.search(
                r"\b(?:any|no|ignore|remove|clear|drop|with) (?:the |my )?(?:saved )?fragrance\b",
                context,
                re.I,
            )
        ):
            attrs["fragrance_free"] = True
        # Apply skin_type / hair_type gently as soft concerns (never rigid SQL exclusion).
        soft_concerns = list(request.concerns)
        if (
            profile.get("skin_type")
            and request.filters.family in {"skin_care", None}
            and not any("skin" in c.lower() for c in soft_concerns)
            and not re.search(r"\b(?:oily|dry|combination|sensitive|normal) skin\b", context, re.I)
        ):
            soft_concerns.append(profile["skin_type"] + " skin")
        if (
            profile.get("hair_type")
            and request.filters.family == "hair_care"
            and not any("hair" in c.lower() for c in soft_concerns)
            and not re.search(
                r"\b(?:frizzy|curly|oily|dry|fine|thick|straight|wavy) hair\b", context, re.I
            )
        ):
            soft_concerns.append(profile["hair_type"] + " hair")
        if soft_concerns != list(request.concerns):
            updates["concerns"] = soft_concerns
        updates["filters"] = ProductFilters.model_validate(filters)
        return request.model_copy(update=updates)

    if scope == "fashion":
        # Fashion accessories only inherit color/style softly if explicitly saved and not overridden.
        return request

    if "department" in attrs:
        return request
    for field in ("department", "size", "color", "material"):
        if (
            (
                field == "size"
                and re.search(
                    r"\b(?:socks?|handkerchiefs?|hankies|hankys?|trousers|pants|jeans)\b",
                    request.product_goal,
                    re.I,
                )
            )
            or field not in profile
            or field in attrs
            or (scope != "clothing" and field != "department")
        ):
            continue
        if (
            task
            and "attribute." + field in task.sources
            and task.sources["attribute." + field].get("value") is None
        ) or re.search(
            r"\b(?:any|no|ignore|remove|clear|drop|delete|without) (?:the |my )?(?:saved )?(?:"
            + FIELDS[field]
            + r")\b",
            context,
            re.I,
        ):
            continue
        attrs[field] = profile[field]
    if (
        scope == "footwear"
        and "shoe_size" in profile
        and "size" not in attrs
        and not (
            task
            and "attribute.size" in task.sources
            and task.sources["attribute.size"].get("value") is None
        )
        and not re.search(
            r"\b(?:any|no|ignore|remove|clear|drop|delete|without) (?:the |my )?(?:saved )?(?:shoe )?size\b",
            context,
            re.I,
        )
    ):
        attrs["size"] = profile["shoe_size"]
    return request.model_copy(update={"filters": ProductFilters.model_validate(filters)})
