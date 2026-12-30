"""Recognize complete catalog requests whose requirements can all be validated."""

import re

from app.clothing_sizes import WAIST_SIZE, waist_size
from app.commerce_goals import OFFICE_GARMENT, OFFICE_USE, PARTY_USE
from app.commerce_models import Change, IntentPlan, TaskRequest
from app.commerce_ratings import rating_requirements
from app.commerce_recipients import recipient_evidence
from app.commerce_requests import split_product_requests
from app.commerce_text import (
    CLOTHING_COLOR,
    PURE_FABRIC,
    budget_overrides,
    normalized,
    product_keys,
    product_mentions,
    unseen_products_requested,
)
from app.storefronts import FAMILY_STOREFRONT

COLORS = CLOTHING_COLOR
IDENTITY_MODIFIERS = {
    "footwear": {"running"},
    "apparel": {"maternity", "regular fit", "straight fit", "slim fit"},
    "skin_care": {"charcoal"},
    "jewelry": {"silver", "gold"},
}
PREFIX = re.compile(
    r"\s*(?:(?:can|could|would) you )?(?:please )?(?:show(?: me)?|find(?: me)?|recommend|suggest|give me|i want|i need|only|just)\s+"
    r"(?:(?:only|just)\s+)?(?:(?:a|an|some|[1-9]\d{0,3})\s+)?",
    re.I,
)
FILTER = re.compile(
    rf"(?P<price>(?:under|below|less than|up to|at most)\s+\$\d{{1,7}}(?:\.\d{{1,2}})?)"
    rf"|(?P<size>in (?P<system>US|UK|EU) (?:size )?(?P<number>\d{{1,3}}(?:\.\d{{1,2}})?))"
    rf"|(?P<waist>(?:in (?:size )?|with (?:a )?|size )?{WAIST_SIZE.pattern})"
    rf"|(?P<color>in (?P<shade>{COLORS}))",
    re.I,
)
PRICE_RANGE = r"between\s+\$\d+(?:\.\d{1,2})?\s+and\s+\$\d+(?:\.\d{1,2})?"
ACTIVE_CLOTHING_FILTER = re.compile(
    rf"(?P<material>{PURE_FABRIC})|(?P<color>(?:{COLORS})(?:\s+or\s+(?:{COLORS}))+|"
    rf"(?:{COLORS}))|(?P<style>floral)",
    re.I,
)
STOCK_CLOTHING = re.compile(
    rf"\b(?:show me|find(?: me)?|give me) (?:all (?:the )?)?"
    rf"(?P<shade>{COLORS})\s+(?P<who>men(?:['’]s|s)?|women(?:['’]s|s)?)\s+"
    r"(?P<garment>jeans|t[ -]shirts?|shirts?|pants?|dresses|jackets?)"
    r"(?: that you have)?(?: it)? (?P<stock>in stock|it stock)\b",
    re.I,
)


def focused_catalog_request(state, message):
    """Retain the operative shopping clause when a user corrects earlier results."""
    if not state.storefront_id:
        return None
    # Strip conversational filler only if the entire remaining request is
    # a literal catalog search. Preserve named items and prior-card references.
    lead = re.fullmatch(
        r"\s*(?:(?:ok(?:ay)?|alright|fine|now|please)[\s,.!]+)*"
        r"(show(?: me)?|find(?: me)?|give me|suggest|recommend) something like (.+)",
        message,
        re.I,
    )
    if lead:
        request = f"{lead[1]} {lead[2]}"
        if literal_search_plan(state, request):
            return request
    if state.storefront_id != "clothing":
        return None
    if re.search(r"\bignore that\b", message, re.I) and (stock := STOCK_CLOTHING.search(message)):
        return stock.group()
    if correction := re.search(
        r"\b(i (?:asked|said) (?:for )?only tube[ -]?tops? for (?:women|men))\b", message, re.I
    ):
        return correction[1]
    if correction := re.search(r"\bi told you (i (?:need|want) .+)$", message, re.I):
        if re.search(OFFICE_USE, correction[1], re.I):
            return correction[1]
    if unseen_products_requested(message):
        if clause := re.search(r"\b(?:show me|find(?: me)?|give me) [^,.!?;]+", message, re.I):
            if literal_search_plan(state, clause.group()):
                return clause.group()
    return None


def clothing_refinement_plan(state, message):
    if state.storefront_id != "clothing" or len(message) > 500:
        return None
    active = state.active()
    text = normalized(message).strip(" .!?")
    if re.fullmatch(
        r"(?:show(?: me)?|find(?: me)?|suggest) (?:some )?(?:products?|items?|options?) "
        r"with moisturi[sz]ing(?: benefits?)?",
        text,
    ):
        return IntentPlan(
            intent="search",
            scope="shopping",
            evidence=message,
            requested_storefront="beauty",
            recommendation_requested=True,
        )
    if stock := STOCK_CLOTHING.search(text):
        who = recipient_evidence(stock["who"])
        return IntentPlan(
            intent="new_task" if re.search(r"\ball\b", stock.group()) else "search",
            scope="shopping",
            evidence=message,
            recommendation_requested=True,
            changes=[
                Change(field="query", value=stock["garment"], evidence=stock["garment"]),
                Change(field="attribute.color", value=stock["shade"], evidence=stock["shade"]),
                Change(field="attribute.department", value=who[1], evidence=stock["who"]),
                Change(field="demo_in_stock", value=True, evidence=stock["stock"]),
            ],
        )
    if correction := re.match(
        r"i (?:asked|said) (?:for )?only (?P<top>tube[ -]?tops?) for (?P<who>women|men)\b",
        text,
    ):
        return IntentPlan(
            intent="refine",
            scope="shopping",
            evidence=message,
            recommendation_requested=True,
            changes=[
                Change(field="query", value=correction["top"], evidence=correction["top"]),
                Change(
                    field="attribute.department",
                    value=correction["who"] + "s",
                    evidence=correction["who"],
                ),
            ],
        )
    broad_fabric = re.fullmatch(
        rf"(?:find|show me|suggest) (?:products?|clothing|garments?) (?:made (?:of|from) |in )({PURE_FABRIC})",
        text,
        re.I,
    )
    if broad_fabric:
        return IntentPlan(
            intent="search", scope="shopping", evidence=message, recommendation_requested=True
        )
    if unseen_products_requested(message):
        if clause := re.search(r"\b(?:show me|find(?: me)?|give me) [^,.!?;]+", message, re.I):
            if literal := literal_search_plan(state, clause.group()):
                return literal
    if active and active.query and (match := re.search(r"\b(?:i said|i asked for)\s+(.+)$", text)):
        text = match[1]
    if active and active.query:
        text = re.sub(
            r"^(?:(?:actually|sorry|no|please|instead|just|only|show me|i need|i prefer|make (?:it|them))[\s,.!]+)+",
            "",
            text,
        )
        text = re.sub(r"\s+(?:instead|please|only)$", "", text)
        text = re.sub(r"^only\s+", "", text)
        # Strip the garment only when the trailing phrase is itself a filter.
        # In "floral designs in it", the pronoun belongs to the restatement.
        if " in " in text and text.rpartition(" in ")[2] not in {"it", "them"}:
            name, _, value = text.rpartition(" in ")
            if (
                product_keys(name, storefront_id="clothing")
                & product_keys(active.query, storefront_id="clothing")
                and not re.search(
                    rf"\b(?:{COLORS}|{PURE_FABRIC}|floral|size|under|below|over)\b|\$", name, re.I
                )
                and (
                    not (who := recipient_evidence(name))
                    or who[1] == active.filters.attributes.get("department")
                )
            ):
                text = value
        text = re.sub(r"\s+(?:ones?|styles?|patterns?|colou?r)(?:,.*)?$", "", text)
        restated = re.fullmatch(
            r"(?:the )?(?P<garment>[\w’' -]+?) (?:which (?:has|have)|that (?:has|have)|with|in) "
            r"(?:only )?(?P<value>.+?)(?: styles?| patterns?| designs?)*(?: in (?:it|them))?",
            text,
        )
        if restated and ACTIVE_CLOTHING_FILTER.fullmatch(restated["value"]):
            garment = restated["garment"]
            who = recipient_evidence(garment)
            bare = garment.replace(who[0], "").strip() if who else garment
            mentions = product_mentions(bare)
            if (
                len(mentions) == 1
                and (mentions[0][0], mentions[0][1]) == (0, len(bare))
                and product_keys(bare, storefront_id="clothing")
                == product_keys(active.query, storefront_id="clothing")
                and (not who or who[1] == active.filters.attributes.get("department"))
            ):
                text = restated["value"]
        if match := ACTIVE_CLOTHING_FILTER.fullmatch(text):
            change = Change(
                field=f"attribute.{match.lastgroup}", value=match.group(), evidence=match.group()
            )
            return IntentPlan(
                intent="refine",
                scope="shopping",
                evidence=message,
                changes=[change],
                recommendation_requested=True,
            )
    return None


def office_clothing_plan(state, message):
    """Use the shopper's occasion as a search goal when it is clearly a request."""
    if state.storefront_id != "clothing" or len(message) > 500:
        return None
    occasion = re.search(OFFICE_USE, message, re.I)
    if not occasion or not re.search(
        r"\b(?:need|want|find|show|give|looking for|do (?:you|we) have|don.t you have)\b",
        message,
        re.I,
    ):
        return None
    garment = re.search(r"\b(?:men(?:['’]s)?\s+)?shirts?\b", message, re.I)
    if garment and re.search(r"\bt[ -]shirts?\b", message[: occasion.start()], re.I):
        # Treat rejected T-shirts as feedback only when the user names another shirt.
        garment = next(
            (match for match in re.finditer(r"(?<!t-)(?<!t )\bshirts?\b", message, re.I)),
            None,
        )
        if not garment:
            return None
    if not garment:
        garments = list(re.finditer(OFFICE_GARMENT, message, re.I))
        if len(garments) > 1:
            return None
        garment = garments[0] if garments else None
    goal = (garment or occasion).group()
    active = state.active()
    fresh = bool(active and not re.search(OFFICE_USE, f"{active.query} {active.need}", re.I))
    changes = [
        Change(field="query", value=goal, evidence=goal),
        Change(field="need", value=occasion.group(), evidence=occasion.group()),
    ]
    if affordable := re.search(r"\b(?:affordable|inexpensive|not too expensive)\b", message, re.I):
        changes.append(Change(field="need", value=affordable.group(), evidence=affordable.group()))
    return IntentPlan(
        intent="new_task" if fresh else "search",
        scope="shopping",
        evidence=message,
        changes=changes,
        recommendation_requested=True,
    )


def party_clothing_plan(state, message):
    if state.storefront_id != "clothing" or len(message) > 500:
        return None
    match = re.fullmatch(
        rf"(?:(?:show|find|give)(?: me)?|i (?:need|want))\s+"
        rf"(?:(?:some|an?|the)\s+)?(?P<goal>(?:elegant\s+)?"
        rf"(?:(?:girls?|boys?|women|men)(?:['’]s|['’])?\s+)?(?:dress(?:es)?|costumes?|outfits?))"
        rf"\s+for\s+(?P<party>{PARTY_USE})[.!?\s]*",
        message.strip(),
        re.I,
    )
    if not match:
        return None
    return IntentPlan(
        intent="search",
        scope="shopping",
        evidence=message,
        recommendation_requested=True,
        changes=[
            Change(field="query", value=match["goal"], evidence=match["goal"]),
            Change(field="need", value=match["party"], evidence=match["party"]),
        ],
    )


def literal_search_plan(state, message):
    if not state.storefront_id or len(message) > 500:
        return None
    prefix = PREFIX.match(message)
    if not prefix:
        return None
    body = re.sub(
        r"^something like\s+", "", message[prefix.end() :].strip().rstrip(".!?"), flags=re.I
    )
    matches = product_mentions(body)
    if len(matches) == 2 and re.fullmatch(
        r"crossbody\s+bags?", body[matches[0][0] : matches[1][1]], re.I
    ):
        start, end, family = matches[0][0], matches[1][1], "bags"
    elif len(matches) == 1:
        start, end, family, _ = matches[0]
    else:
        return None
    modifier = body[:start].strip()
    changes = [Change(field="query", value=body[:end], evidence=body[:end])]
    apparel = family in {"apparel", "footwear"}
    color_allowed = apparel or family in {"bags", "jewelry", "accessories", "watches"}
    fields = set()
    recipient = recipient_evidence(modifier) if apparel else None
    if recipient and recipient[0] == modifier:
        changes.append(Change(field="attribute.department", value=recipient[1], evidence=modifier))
    elif modifier.casefold() == "office" and re.fullmatch("shirts?", body[start:end], re.I):
        pass  # Retain the literal office-shirt goal for the product identity gate.
    elif modifier and modifier.casefold() not in IDENTITY_MODIFIERS.get(family, ()):
        if not color_allowed or not re.fullmatch(COLORS, modifier, re.I):
            return None
        fields.add("color")
        changes.append(Change(field="attribute.color", value=modifier, evidence=modifier))
    remaining = re.sub(r"^\s+(?:options|choices)(?=\s|$)", "", body[end:], flags=re.I).strip()
    # Capture one explicit hair or skin concern, leaving any remaining words
    # to the normal filter parser. Unhandled qualifications require planning.
    if state.storefront_id == "beauty" and family in {"hair_care", "skin_care"}:
        concern = re.match(
            r"for ((?:frizzy|dry|oily|curly|fine|damaged|color[ -]treated|thinning) hair|dandruff|frizz|(?:dry|oily|sensitive|combination|normal) skin)(?=\s|$)",
            remaining,
            re.I,
        )
        if concern:
            hair = concern[1].lower().endswith(("hair", "frizz", "dandruff"))
            if hair != (family == "hair_care"):
                return None
            changes.append(Change(field="need", value=concern[1], evidence=concern[1]))
            remaining = remaining[concern.end() :].strip()
    while remaining:
        if family == "apparel":
            recipient = recipient_evidence(remaining)
            if (
                remaining.lower().startswith("for ")
                and recipient
                and normalized(remaining[4:]).startswith(normalized(recipient[0]))
                and ("department" not in fields)
                and not any(c.field == "attribute.department" for c in changes)
            ):
                changes.append(
                    Change(field="attribute.department", value=recipient[1], evidence=recipient[0])
                )
                fields.add("department")
                remaining = remaining[4 + len(recipient[0]) :].strip()
                if remaining and not FILTER.match(remaining):
                    return None
                continue
            special = re.match(
                rf"(?:(?:actually[, ]+)?(?:keep (?:them|it) )?{PRICE_RANGE}|"
                rf"(?:made (?:from|of)|in)\s+{PURE_FABRIC}|"
                r"with a rating of at least\s+[0-5](?:\.\d{1,2})?(?: stars?)?)",
                remaining,
                re.I,
            )
            if special:
                remaining = re.sub(
                    r"^(?:priced\s+|and\s+)", "", remaining[special.end() :].strip(" ,"), flags=re.I
                )
                continue
        match = FILTER.match(remaining)
        if not match or match.lastgroup in fields:
            return None
        fields.add(match.lastgroup)
        if match["price"]:
            price = budget_overrides(match[0]).get("max_price")
            if price is None or price.startswith("-"):
                return None
            # The ordinary preference validator applies the literal comparator.
        elif match["size"]:
            if family != "footwear":
                return None
            changes.append(
                Change(
                    field="attribute.size",
                    value=f"{match['system'].upper()} {match['number']}",
                    evidence=match["size"],
                )
            )
        elif match["waist"]:
            if family != "apparel" or not re.search(
                r"\b(?:pants|jeans|trousers|shorts)\b", body[:end], re.I
            ):
                return None
            evidence = WAIST_SIZE.search(match["waist"])[0]
            width, length = waist_size(evidence)
            changes.append(
                Change(
                    field="attribute.size",
                    value=f"W{width}" + (f" L{length}" if length else ""),
                    evidence=evidence,
                )
            )
        else:
            if not color_allowed:
                return None
            changes.append(
                Change(field="attribute.color", value=match["shade"], evidence=match["color"])
            )
        tail = remaining[match.end() :]
        if tail and not (tail[0].isspace() or tail[0] == ","):
            return None
        remaining = re.sub(r"^and\s+", "", tail.strip(" ,"), flags=re.I)
    return IntentPlan(
        intent="search",
        scope="shopping",
        evidence=message,
        changes=changes,
        recommendation_requested=True,
    )


def separate_budget_plan(state, message):
    """Use literal, fully specified product clauses with independent price ceilings."""
    if not state.storefront_id or len(message) > 500 or not PREFIX.match(message):
        return None
    clauses = split_product_requests(message)
    if not 2 <= len(clauses) <= 5:
        return None
    requests = []
    for index, clause in enumerate(clauses):
        if set(budget_overrides(clause)) != {"max_price"} or any(
            FAMILY_STOREFRONT[family] != state.storefront_id
            for _, _, family, _ in product_mentions(clause)
        ):
            return None
        candidate = literal_search_plan(state, clause if index == 0 else "Find " + clause)
        if candidate is None:
            return None
        requests.append(TaskRequest(evidence=clause, changes=candidate.changes))
    return IntentPlan(
        intent="search",
        scope="shopping",
        evidence=message,
        recommendation_requested=True,
        requests=requests,
    )


def explicit_catalog_filter_plan(state, message):
    """Take the model out of complete recipient, waist and rating requests."""
    if not state.storefront_id or len(message) > 500:
        return None
    if refinement := clothing_refinement_plan(state, message):
        return refinement
    if office := office_clothing_plan(state, message):
        return office
    if party := party_clothing_plan(state, message):
        return party
    literal = literal_search_plan(state, message)
    if literal and any(
        change.field == "attribute.department"
        or change.field == "attribute.size"
        and waist_size(change.value)
        or state.storefront_id == "clothing"
        and bool(re.search(rf"{PURE_FABRIC}|{PRICE_RANGE}", message, re.I))
        for change in literal.changes
    ):
        return literal
    _, evidence, _ = rating_requirements(message)
    if not evidence:
        return None
    # Only bypass the model when the entire request consists of the rating criteria
    # and a generic shopping lead. Keep any other instructions for intent validation.
    remaining = normalized(message).rstrip(".!?")
    for quote in evidence:
        remaining = remaining.replace(quote, "", 1)
    if not re.fullmatch(
        r"(?:(?:please )?(?:find|show|give)(?: me)? (?:products?|items?|options?) (?:with (?:a )?)?)?"
        r"\s*(?:and)?\s*",
        remaining,
    ):
        return None
    return IntentPlan(intent="refine", evidence=message, recommendation_requested=True)
