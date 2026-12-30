"""Opt-in, account-scoped shopping defaults. Never store free-form instructions."""

import re

from app.commerce_recipients import recipient_evidence
from app.commerce_text import normalized
from app.search_models import ProductFilters

FIELDS = {
    "department": r"department|gender",
    "age_group": r"age(?: group)?",
    "size": r"(?:shirt |clothing )?size",
    "color": r"(?:favou?rite )?colou?r",
    "material": r"(?:preferred )?(?:fabric|material)",
}
SAVE = re.compile(
    r"\b(?:remember|keep in mind|save my|always use|from now on|update my|change my)\b"
)
OTHER = re.compile(
    r"\b(?:gift|present|for (?:my|our|a friend|someone|another)|wife|husband|son|daughter|sister|brother|unisex|children|kids?|bab(?:y|ies))\b"
)
LABEL = {"mens": "men’s", "womens": "women’s"}


def profile_command(message):
    text = normalized(message).strip(" .!?")
    relative = re.fullmatch(
        r"(remember|forget|change) (?:that )?my (father|mother|wife|husband|brother|sister)(?:['’]s)? (?:shirt |clothing )?size(?: (?:is |to )?(xxs|xs|s|m|l|xl|xxl|[23]xl|small|medium|large))?",
        text,
    )
    if relative:
        key = relative[2] + "_size"
        if relative[1] == "forget" and not relative[3]:
            return "forget", {key: None}
        if relative[1] != "forget" and relative[3]:
            return "save", {key: relative[3].upper()}
        return None
    if re.fullmatch(
        r"(?:what (?:do you remember about me|are my saved preferences)|show my (?:profile|saved preferences))",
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
    size = re.search(
        r"\b(?:my (?:shirt |clothing )?size (?:is |to )?|i wear (?:size )?|always use size )(xxs|xs|s|m|l|xl|xxl|[23]xl|small|medium|large)\b",
        text,
    )
    if size:
        values["size"] = size[1].upper()
    for key, options in (
        ("color", "black|white|blue|red|green|pink|grey|gray|brown|navy|purple|beige|yellow"),
        ("material", "cotton|linen|wool|silk|denim|polyester"),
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
        "color": str,
        "material": str,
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
        return f"I’ve removed your saved {next(iter(fields)).replace('_', ' ')} preference."
    return (
        "I’ll remember "
        + describe(fields)
        + " for future chats. You can ask me to change or forget these preferences anytime."
    )


def apply_defaults(request, profile, message, task):
    scope = request.filters.storefront_id
    if request.filters.audience in {"baby", "newborn"}:
        return request
    if not profile or scope not in {"clothing", "footwear"}:
        return request
    context = " ".join([message, request.product_goal, task.recipient if task else ""])
    relatives = set(
        re.findall(r"\bmy (father|mother|wife|husband|brother|sister)\b", normalized(context))
    )
    if len(relatives) == 1 and not re.search(
        r"\b(?:not|except|instead|ignore|without|any|no|remove|and|or)\b", context, re.I
    ):
        size = profile.get(next(iter(relatives)) + "_size")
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
    return request.model_copy(update={"filters": ProductFilters.model_validate(filters)})
