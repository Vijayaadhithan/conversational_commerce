"""Resolve reactions, guided refinements and requests for past results."""

import re

from app.commerce_brief import PRICE, browse_plan, literal_brief
from app.commerce_concerns import SKIN_PROFILE
from app.commerce_feedback import (
    PINNED_PRODUCTS,
    focus_products,
    products_by_id,
    record_feedback,
    resolved_products,
)
from app.commerce_models import Change, IntentPlan, TaskRequest
from app.commerce_recipients import recipient_evidence
from app.commerce_text import (
    CLOTHING_COLOR,
    garment_mismatch,
    normalized,
    product_mentions,
    task_matches,
)
from app.listing_constraints import already_applied
from app.sales_advice import PAIRINGS
from app.storefronts import FAMILY_STOREFRONT

REQUEST = re.compile(
    r"\b(?:show|find|give|recommend|suggest|search|browse|resume|continue|do you have|looking for|i (?:need|want)|more options|cheaper|instead)\b"
)


_ACCEPT_SEARCH = re.compile(
    r"(?:(?:yes|yeah|yep|sure|ok(?:ay)?|go ahead)[, ]+)?"
    r"(?:yes|sure|ok(?:ay)?|go ahead|please|(?:show|find|give)(?: me)? (?:those|them|some|these|options|a few))"
    r"(?: please)?"
)


def accepted_consult(state, dialogue, message):
    """Resolve only the immediately preceding offer, and only into a catalog search."""
    if not dialogue or dialogue[-1].get("action") != "consult" or state.browsing_paused:
        return None
    text = normalized(message).strip(" .!?")
    price = PRICE.search(text)
    if price:
        text = text[: price.start()].strip(" .,") if price.end() == len(text) else text
    if not (_ACCEPT_SEARCH.fullmatch(text) or (price and not text)):
        return None
    last = dialogue[-1]
    suggestion = last.get("suggested_search") or ""
    content = normalized(last["content"])
    offer = re.search(
        r"\b(?:want me to|shall i|would you like me to|i can) (?:look for|look up|show you|find|pull up|search for) (?:some |a few )?([^?.!]{1,100})[?.!]*$",
        content,
    )
    if not offer and not re.search(r"\b(?:show|find|give)\b", text):
        return None
    if not suggestion and offer:
        suggestion = offer[1]
    goal = normalized(suggestion).strip(" .!?")
    mentions = product_mentions(goal)
    if (
        not re.fullmatch(r"[\w'’ -]{1,120}", goal)
        or re.search(
            r"\b(?:ignore|forget|add|save|buy|order|checkout|cart|wishlist|reset|remember|delete|remove|instead|not|without|or)\b",
            goal,
        )
        or not 1 <= len(mentions) <= 2
        or any(FAMILY_STOREFRONT.get(m[2]) != state.storefront_id for m in mentions)
    ):
        return None
    # A paired outfit must be visible in the advice and independently searchable.
    if len(mentions) == 2:
        if price or state.storefront_id != "clothing":
            return None
        boundary = mentions[0][1]
        parts = [goal[:boundary], re.sub(r"^(?:and|with) ", "", goal[boundary:].strip())]
        requests = []
        for part in parts:
            candidate = browse_plan(state, "Show me " + part)
            if not candidate or part not in content:
                return None
            requests.append(TaskRequest(evidence=part, changes=candidate.changes))
        query = "Show me " + " and ".join(parts)
        return query, IntentPlan(
            intent="search",
            scope="shopping",
            evidence=query,
            recommendation_requested=True,
            requests=requests,
        )
    if " and " in goal or not re.search(rf"\b{re.escape(mentions[0][3].rstrip('s'))}s?\b", content):
        return None
    query = "Show me " + goal + (" " + price[0] if price else "")
    plan = browse_plan(state, query) or literal_brief(state, query)
    if not plan:
        plan = IntentPlan(
            intent="search",
            scope="shopping",
            evidence=query,
            recommendation_requested=True,
            changes=[Change(field="query", value=goal, evidence=goal)],
        )
    return query, plan


def advice_question(state, message):
    """Keep product education and situational picks out of search and hesitation flows."""
    if len(message) > 500:
        return False
    text = normalized(message).strip(" .!?")
    if state.storefront_id == "beauty":
        form = r"(?:a |an )?(?:gel|cream|lotion|serum|balm)s?(?: (?:face |body )?(?:moisturi[sz]ers?|cleansers?))?"
        return bool(
            re.fullmatch(
                rf"(?:what(?:['’]s| is) the difference between|how do you compare) {form} (?:and|with|vs\.?) {form}",
                text,
            )
        )
    task = state.active()
    return bool(
        state.storefront_id == "clothing"
        and task
        and task.shown
        and not state.browsing_paused
        and re.fullmatch(
            r"(?:which|what)(?: one| of these)? would you (?:wear|pick|choose) "
            r"(?:if|for|when|in) [\w ’'-]*\b(?:hot|cold|warm|humid|rainy|chilly|sunny)(?: weather| days?)?",
            text,
        )
    )


def scent_preference(state, dialogue, message):
    """A dislike of strong scents does not mean the shopper requires a fragrance-free label."""
    if state.storefront_id != "beauty" or state.browsing_paused:
        return None
    match = re.fullmatch(
        r"(?:(?P<texture>i['’]d rather it didn['’]t feel sticky|i don['’]t like sticky (?:textures|products))[, ]+(?:and )?)?"
        r"(?:i )?(?:hate|dislike|can['’]t stand|don['’]?t like|avoid) (?:really )?strong (?:smells?|scents?|fragrances?)",
        normalized(message).strip(" .!?"),
    )
    if not match:
        return None
    task = state.active()
    source = task.query if task else ""
    if len(dialogue) >= 2 and dialogue[-1].get("action") == "consult":
        source = dialogue[-2]["content"]
    products = [
        term
        for _, _, family, term in product_mentions(source)
        if FAMILY_STOREFRONT.get(family) == "beauty"
    ]
    goal = products[0] if len(products) == 1 else ""
    if match["texture"] and re.fullmatch(r"moisturi[sz]ers?", goal, re.I):
        goal = "lightweight moisturizers"
    reply = (
        "Got it, you prefer a light feel and want to avoid strong scents."
        if match["texture"]
        else "Got it, you want to avoid strong scents."
    )
    if goal:
        reply += f" Want me to look for {goal}?"
    else:
        reply += " What product are you looking for?"
    state.turns += 1
    return {
        "action": "consult",
        "reply": reply,
        "products": [],
        "search": None,
        **({"suggested_search": goal} if goal else {}),
    }


def product_reaction(state, message, viewed=None):
    task = state.active()
    text = normalized(PINNED_PRODUCTS.sub("", message)).strip(" .!?")
    if not task or not task.shown or len(text) > 120 or len(message) > 500 or "?" in message:
        return None
    reaction = re.fullmatch(
        r"(?:(?:i (?:really )?(?:like|love|hate|dislike|don.t like) )(?P<item>.+)|(?P<subject>.+?) (?:looks?|seems?|is|are) (?:really |very )?(?:nice|good|great|amazing|lovely|beautiful|perfect|bad|ugly|awful))",
        text,
    )
    if not reaction or re.search(
        r"\b(?:and|but|except|if|you|your|not|too|would|show|want|need|why|can)\b", text
    ):
        return None
    item = reaction["item"] or reaction["subject"]
    if not re.match(
        r"^(?:this|that|it|the|these|those|option|number|product|item|first|second|third)\b", item
    ):
        return None
    negative = bool(re.search(r"\b(?:hate|dislike|don.t like|bad|ugly|awful)\b", text))
    target = message
    if viewed and not re.search(
        r"\d|amazon:|\b(?:first|second|third|fourth|fifth)\b", target, re.I
    ):
        candidates = [row for row in task.shown if row["product_id"] == viewed]
        if len(candidates) == 1 and not re.search(r"\b(?:these|those|all)\b", text):
            target += f" (referring to {viewed} in task {task.id})"
    selected = resolved_products(task, target)
    named = {family for _, _, family, _ in product_mentions(item)}
    if (
        not selected
        or garment_mismatch(item, selected)
        or (named and any(p.get("category", {}).get("family") not in named for p in selected))
    ):
        return {
            "action": "clarify",
            "dialogue_act": "reaction",
            "reply": "Which option caught your eye? You can give me its number.",
            "products": [],
            "search": None,
        }
    plan = IntentPlan(
        intent="feedback",
        feedback="dislike" if negative else "like",
        evidence=message[:500],
        recommendation_requested=False,
    )
    result = record_feedback(state, plan, target)
    if state.pending_kind == "feedback":
        result["reply"] = (
            "I’ll leave that out. What didn’t work for you?"
            if negative
            else "Glad you like it! Would you like to see similar styles or take a closer look?"
        )
        if not negative and len(selected) == 1 and not state.browsing_paused:
            match = next(
                (
                    value
                    for term, value in PAIRINGS.items()
                    if re.fullmatch(re.escape(term) + "s?", task.query, re.I)
                    and (
                        not state.storefront_id
                        or all(
                            FAMILY_STOREFRONT.get(family) == state.storefront_id
                            for _, _, family, _ in product_mentions(value)
                        )
                    )
                ),
                None,
            )
            if match:
                result["reply"] = (
                    f"Glad you like it. Would you like help finding {match} to go with it?"
                )
                task.sources["pairing_offer"] = {
                    "value": match,
                    "product_id": selected[0]["product_id"],
                }
        state.pending_question = result["reply"]
        result["action"] = "answer"
    result["dialogue_act"] = "reaction"
    state.last_dialogue_act = "reaction"
    state.turns += 1
    return result


def guided_plan(state, message, *, defaults=None):
    """Use literal evidence for short, unambiguous requests with an unreliable planner path."""
    if len(message) > 500:
        return None
    text = normalized(message)
    skin = re.search(SKIN_PROFILE, message, re.I)
    if (
        skin
        and (
            REQUEST.search(text)
            or re.search(r"\bwhat (?:can|should|could) i (?:use|try|buy)\b", text)
        )
        and not product_mentions(message)
        and not re.search(
            r"\b(?:without|not|except|avoid|ignore|for clothing|these|those|only|must|under|below|over|less|and|also|instead|or|safe|allerg\w*|treat|stop)\b|\$",
            text,
        )
    ):
        return IntentPlan(
            intent="search",
            scope="shopping",
            requested_storefront="beauty",
            evidence=message,
            recommendation_requested=True,
            changes=[Change(field="need", value=skin[0], evidence=skin[0])],
        )
    recipient = recipient_evidence(message)
    if (
        state.storefront_id in {"clothing", "footwear"}
        and (state.last_dialogue_act == "audience_question" or state.pending_kind == "recipient")
        and state.active()
        and recipient
        and not product_mentions(message)
        and re.fullmatch(r"[\w\s,.!'’]+", text)
    ):
        return IntentPlan(
            intent="refine",
            scope="shopping",
            evidence=message,
            recommendation_requested=True,
            changes=[
                Change(field="attribute.department", value=recipient[1], evidence=recipient[0])
            ],
        )
    if state.storefront_id != "clothing":
        return None
    if (
        state.pending_kind == "recipient"
        and state.active()
        and re.fullmatch(
            r"(?:any(?: style| department)?|all styles|no preference|either)[!?. ]*", text
        )
    ):
        return IntentPlan(
            intent="refine", scope="shopping", evidence=message, recommendation_requested=True
        )
    # Parse a short request only if every modifier is understood. More complex
    # clauses continue to the general planner with their exact evidence.
    materials = "cotton|linen|silk|wool|polyester"
    modifier = rf"men(?:['’]?s)?|man|male|girls?|boys?|women(?:['’]?s)?|(?:full|long|short)[ -]sleeve[sd]?|(?:{materials})(?: made)?|{CLOTHING_COLOR}|attractive"
    item = r"socks?|shirsts?|shirts?|sarees?|sarres?|saris?|blankets?|hank(?:ys?|ies)|handkerchiefs?|towels?"
    occasion = r"(?:cloths|clothes|clothing|outfits?) for (?:a |an )?(?:big |formal |birthday )?(?:party|wedding|celebration)"
    match = re.fullmatch(
        r"\s*(?:(?:hey|hi|hello|buddy|please)[, ]+){0,3}"
        r"(?:(?:do you (?:have|carry)|can i (?:have|get)|show(?:s)?(?: me)?|give me|find(?: me)?|i (?:need|want)|suggest|recommend)\s+)?"
        rf"(?:(?:some|a|an)\s+)?(?P<goal>(?:(?:{modifier})\s+){{0,4}}(?:{item}|{occasion}))(?:\s+(?:please|pls))?[!?.\s]*",
        message,
        re.I,
    )
    if not match:
        return None
    goal = match["goal"]
    ask_recipient = (
        re.search(occasion, goal, re.I) and not recipient and not (defaults or {}).get("department")
    )
    changes = [Change(field="query", value=goal, evidence=goal)]
    for field, pattern in (("material", materials), ("color", CLOTHING_COLOR)):
        matches = re.findall(r"\b(?:" + pattern + r")\b", goal, re.I)
        if len(matches) > 1:
            return None
        if matches:
            changes.append(
                Change(field="attribute." + field, value=matches[0], evidence=matches[0])
            )
    return IntentPlan(
        intent="new_task" if state.active() else "search",
        scope="shopping",
        evidence=message,
        recommendation_requested=True,
        question_kind="recipient" if ask_recipient else "product_type",
        changes=changes,
    )


def recall_search(state, message):
    """Answer from the saved task, even when intervening turns pushed it out of the prompt."""
    text = normalized(message).strip(" .?!")
    task = state.active()
    if not task or len(text) > 150:
        return None
    liked = re.fullmatch(
        r"(?:remind me )?(?:which|what) (?:was )?(?:the )?([\w -]{1,55}?) (?:did i|i) (like|love|dislike|reject)(?:d)?(?: earlier| before| last time| again)?",
        text,
    )
    summary = re.fullmatch(
        r"(?:remind me )?(?:what (?:budget|colou?r|size|material|filters|requirements|preferences)(?: and (?:budget|colou?r|size|material))? did i (?:ask for|set|mention)|what (?:was|is|were|are) my (?:budget|filters|preferences|requirements)|what did i ask for|what have i asked for)(?: again| earlier| so far)?",
        text,
    )

    def answer(reply, action="answer"):
        state.turns += 1
        return {
            "action": action,
            "reply": reply,
            "products": [],
            "search": None,
            "dialogue_act": "recall",
        }

    if state.displayed_task_ids == [task.id] and (feature := already_applied(task.filters, text)):
        return answer(
            f"Yes, I’m filtering for “{feature}”. I’ve kept your other requirements in place."
        )
    if not (summary or liked):
        return None
    if liked and liked[1] not in {
        "one",
        "ones",
        "option",
        "options",
        "item",
        "items",
        "product",
        "products",
    }:
        matches = [t for t in state.tasks if task_matches(t, liked[1])]
        if len(matches) != 1:
            return answer(
                "Which saved search do you mean? I can check your earlier choices.", "clarify"
            )
        task = matches[0]
    elif len(state.displayed_task_ids) > 1:
        names = " or ".join(t.query for t in state.tasks if t.id in state.displayed_task_ids)
        return answer(f"Do you mean the {names}?", "clarify")
    if summary:
        filters = task.filters
        details = []
        if filters.min_price is not None:
            details.append(f"at least ${filters.min_price:.2f}")
        if filters.max_price is not None:
            details.append(f"up to ${filters.max_price:.2f}")
        if filters.spf is not None:
            details.append(f"SPF {filters.spf}")
        if filters.min_rating is not None:
            details.append(f"at least {filters.min_rating:g} stars")
        if filters.min_rating_count is not None:
            details.append(f"at least {filters.min_rating_count:,} ratings")
        if filters.audience:
            details.append(f"for {filters.audience}")
        if filters.designs_any:
            names = {"floral": "floral", "frill": "ruffled"}
            details.append(
                "with " + " or ".join(names.get(k, k) for k in filters.designs_any) + " designs"
            )
        if filters.exclude_types:
            details.append("excluding " + ", ".join(filters.exclude_types))
        for key, value in filters.attributes.items():
            if key == "fragrance_free":
                details.append("labelled fragrance-free" if value else "listed with fragrance")
            elif key == "color":
                details.append(f"in {value}")
            else:
                details.append(f"{key.replace('_', ' ')} {value}")
        if filters.demo_in_stock:
            details.append("in demo stock")
        details.extend("with " + " or ".join(group) for group in filters.listing_terms)
        details.extend("without " + word for word in filters.excluded_terms)
        details.extend(x for x in (filters.brand, task.need, task.recipient) if x)
        if not task.query:
            if not details:
                return answer("Which product would you like to look for?", "clarify")
            return answer("So far I have " + ", ".join(details) + ". What should I look for?")
        return answer("You asked for " + ", ".join([task.query, *details]) + ".")
    sentiment = "dislike" if liked[2] in {"dislike", "reject"} else "like"
    latest = {pid: f.sentiment for f in task.feedback for pid in f.product_ids}
    ids = [pid for pid, value in latest.items() if value == sentiment]
    if not ids:
        return answer(f"I don’t have a {sentiment} recorded for the {task.query} in this chat.")
    titles = {
        r["product_id"]: r["title"]
        for r in task.sources.get("feedback_examples", {}).get("items", [])
    }
    cards = products_by_id(task, ids)
    titles.update({r["product_id"]: r["title"][:160] for r in cards})
    known = [titles[i] for i in ids if i in titles]
    if not known:
        return answer("I remember your reaction, but I no longer have the listing details.")
    if task.id != state.active_task_id:
        state.displayed_task_ids = []
    state.active_task_id = task.id
    state.pending_kind = state.pending_question = ""
    task.sources.pop("pairing_offer", None)
    focus_products(task, cards if len(ids) == 1 else [])
    reply = f"You {sentiment}d " + " and ".join(known[:3]) + "."
    if len(ids) > 1:
        return answer(reply + " Which one should we focus on?", "clarify")
    return answer(reply)
