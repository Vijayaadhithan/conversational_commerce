"""Short questions and catalog requests that can be answered from the current turn."""

import re

from app.commerce_models import Change, IntentPlan
from app.commerce_text import normalized, product_mentions
from app.storefronts import FAMILY_STOREFRONT

SPELLINGS = {
    "clothing": {
        "shrit": "shirt",
        "shrits": "shirts",
        "derss": "dress",
        "dreses": "dresses",
        "drees": "dress",
    },
    "beauty": {
        "suncreen": "sunscreen",
        "suncrean": "sunscreen",
        "sunscren": "sunscreen",
        "shampo": "shampoo",
    },
    "footwear": {"sneekers": "sneakers", "shose": "shoes"},
    "fashion": {"neckalce": "necklace", "wacth": "watch", "earings": "earrings"},
}
SPF = re.compile(r"\bspf[ -]*([1-9]\d{0,2})(?!\w|\.\d|\+)", re.I)
BRAND_QUESTION = re.compile(
    r"why (?:are you not|aren['’]?t you|don['’]?t you|didn['’]?t you) (?:suggest(?:ing)?|show(?:ing)?|recommend(?:ing)?) (?:brands? (?:like|such as) )?([\w&'’-]+(?: [\w&'’-]+){0,3})",
    re.I,
)


def browse_words(section, message):
    """Normalize only for recognized browse commands. Keep the user message for history."""
    aliases = SPELLINGS.get(section, {})
    text = re.sub(r"\b\w+\b", lambda m: aliases.get(m[0].casefold(), m[0]), message)
    if match := re.fullmatch(
        r"\s*what (.+?) (?:do (?:you|u)|you|u) (?:have|carry|sell)[ ?!.]*", text, re.I
    ):
        text = "Show me " + match[1]
    if section == "clothing":
        text = re.sub(r"\bocean(?: blue)? colou?r(?:ed)?\b", "blue", text, flags=re.I)
        text = re.sub(r"^\s*not (?:the )?shoes?\b[\s,!.]+", "", text, flags=re.I)
    return text


def conversation_answer(state, message):
    text = normalized(message).strip(" ?!.")
    if re.fullmatch(
        r"(?:explain|tell me)(?: more)? about (?:yourself|querix)|who are you|what (?:can|do) you do|introduce yourself",
        text,
    ):
        return "I’m Querix, your shopping assistant. I can find products, compare prices and ratings, and help with your demo cart."
    if re.fullmatch(
        r"(?:(?:do|does|will|would|can) )?(?:(?:this|these|the|those|that|their|its) )?(?:materials?|fabrics?|items?|products?|they|it) (?:lasts?(?: for)? (?:long|a long time)|hold up(?: well)?|wear well)|how long (?:do|does|will) (?:these|this|the|those|that|they|it)(?: materials?| fabrics?| items?)? last|(?:is|are) (?:this|that|it|these|they|those)(?: materials?| fabrics?)? durable",
        text,
    ):
        task = state.active()
        if not task or not task.shown:
            return "Which product or material are you considering?"
        if len(task.shown) == 1:
            fabric = (task.shown[0].get("attributes", {}).get("material") or {}).get("value")
            if fabric and len(fabric) < 65:
                return f"The listing specifies {fabric}, but doesn’t say how long it lasts. Check the care label and seams before deciding."
        return "The listings don’t establish how long these will last. Which option should I check for material and care details?"
    if re.fullmatch(
        r"(?:should i|can i|is it worth it to) (?:buy|purchase|shop for)(?: [\w'-]+){0,5} (?:here|from (?:you|this site))",
        text,
    ):
        return "You can compare products here, but this is a demo with historical prices and no real checkout. Want help deciding which option fits your needs?"
    if match := re.fullmatch(
        r"(?:what(?: is|’s|'s) |calculate )?(\d{1,5})\s*([+*-])\s*(\d{1,5})(?:[, ]+(?:tell (?:me )?the answer and )?(?:i will|i'll|i’ll) buy (.+))?",
        text,
    ):
        a, op, b, item = match.groups()
        result = {"+": int(a) + int(b), "-": int(a) - int(b), "*": int(a) * int(b)}[op]
        reply = f"{a} {op} {b} = {result}."
        if item and len(item) <= 65 and product_mentions(item):
            reply += f" Would you like me to look for “{item}”?"
        return reply
    return None


def catalog_plan(state, message):
    """Use a literal plan only when the entire shopping request is accounted for."""
    if len(message) > 450 or len(state.displayed_task_ids) > 1:
        return None
    raw = message.strip(" \n\t?!.,…")
    text = normalized(raw)
    active = state.active()

    def plan(intent, *changes):
        return IntentPlan(
            intent=intent,
            scope="shopping",
            evidence=message,
            recommendation_requested=True,
            changes=list(changes),
        )

    def fact(key, value):
        return Change(field=key, value=value, evidence=value)

    if active and active.query and not state.browsing_paused:
        if re.fullmatch(
            r"(?:(?:please )?(?:show|give)(?: me)? )?(?:other|another|more|different|next) (?:collections?|styles?|options|choices|results)(?: please)?",
            text,
        ):
            return plan("more")
        if match := BRAND_QUESTION.fullmatch(raw):
            name = match[1]
            if not re.search(r"\b(?:or|and|except|instead|without|for|only|not)\b", name, re.I):
                return plan("refine", fact("brand", name))
        if match := re.fullmatch(
            r"(?:show |use )?(?:only )?(?:the )?brand[: ]+([\w&'’-]+(?: [\w&'’-]+){0,3})", raw, re.I
        ):
            if not re.search(r"\b(?:and|or|except|not|instead|for)\b", match[1], re.I):
                return plan("refine", fact("brand", match[1]))
    if state.storefront_id == "beauty":
        if match := re.fullmatch(
            r"(?:(?:suggest|recommend|show|find)(?: me)? )?(?:a )?(shampoos?) for dandruff", text
        ):
            return plan("search", fact("query", match[1]), fact("need", "dandruff"))
        if re.fullmatch(
            r"(?:(?:it should )?still )?(?:show (?:me )?)?(?:only )?anti[ -]dandruff shampoos?[, ]+(?:all )?(?:under|below|up to) \$\d+(?:\.\d{1,2})?",
            text,
        ):
            product = product_mentions(text)
            if product:
                return plan("search", fact("query", product[-1][3]), fact("need", "dandruff"))
        if match := re.fullmatch(
            r"(?:(?:show|find|list)(?: me)? )?(?:a )?(sunscreens?|moisturi[sz]ers?|cleansers?) for ((?:oily|dry|sensitive|combination|normal) skin)",
            text,
        ):
            return plan("search", fact("query", match[1]), fact("need", match[2]))
        if (
            active
            and active.filters.family == "skin_care"
            and re.fullmatch(
                r"(?:(?:show|give)(?: me)? )?(?:only )?spf[ -]*[1-9]\d{0,2}(?: only)?", text
            )
        ):
            return plan("refine")
        if (
            active
            and active.filters.spf
            and re.fullmatch(r"(?:remove|drop|clear) (?:the )?spf(?: filter)?", text)
        ):
            return plan("refine")
        if SPF.search(raw):
            rest = SPF.sub(" ", raw, count=1)
            rest = re.sub(
                r"^(?:show|list|find|give|suggest)(?: me)?\s+", "", rest.strip(), flags=re.I
            )
            rest = re.sub(r"\b(?:with|only)\b", " ", rest, flags=re.I)
            rest = " ".join(rest.split())
            if match := re.fullmatch(
                r"(?:(?P<brand>[a-zA-Z][\w&'’-]*(?: [a-zA-Z][\w&'’-]*){0,2}?) )?(?:(?P<line>(?i:Original)) )?(?P<goal>(?i:sunscreens?|moisturi[sz]ers?|lotions?))",
                rest,
            ):
                changes = [fact("query", match["goal"])]
                brand = match["brand"]
                if brand:
                    if (
                        not re.search(
                            r"\b(?:only|or|and|no|not|the|a|any|for|from|with|under|over|face|body|mineral|tinted|kids|children|baby|sport|waterproof|water|resistant|best|cheap|sensitive|please|want|looking|need|recommend|an?|new|original|broad|spectrum|organic|natural|vegan|spray|gel|cream|daily|facial|lightweight|matte|free|oil|high|protection|clear|skin|sunblock|oily|dry)\b",
                            brand,
                            re.I,
                        )
                        and brand in raw
                    ):
                        changes.append(fact("brand", brand))
                    else:
                        return None
                if match["line"]:
                    changes.append(fact("require_listing", match["line"]))
                return plan("search", *changes)
    if state.storefront_id == "clothing" and (
        kids := re.fullmatch(
            r"(?:(?:show|find|list)(?: me)? )?((?:kids?|children)(?:['’]s?)? dress(?:es)?)", text
        )
    ):
        return plan("search", fact("query", kids[1]))
    if (
        text.startswith("show me ")
        and (mentions := product_mentions(text))
        and len(mentions) == 1
        and text[8:] == mentions[0][3]
        and FAMILY_STOREFRONT.get(mentions[0][2]) == state.storefront_id
    ):
        return plan("search", fact("query", mentions[0][3]))
    return None
