"""Intent for validated shopping conversations."""

import re

from app.commerce_feedback import asks_what_is_better, named_product_ids
from app.commerce_models import FAMILIES, TASK_LIMIT, Change, IntentPlan, SearchInterpretation
from app.commerce_recipients import recipient_evidence
from app.commerce_requests import EACH_BUDGET, split_product_requests
from app.commerce_text import (
    FOREIGN_CURRENCY,
    MATERIAL_FREE_TERM,
    ORDINAL_POSITION,
    PRODUCT_REFERENCE,
    bundle_request,
    evidence_ok,
    matching_families,
    normalized,
    number_text,
    product_mentions,
    referenced_product_ids,
)


def short_product_goal(message):
    """A short product phrase can carry its modifier and explicit budget into search."""
    match = re.fullmatch(
        r"\s*(?:(?:now |also |please |show me |find(?: me)? |i (?:also )?(?:want|need) |recommend )+)?"
        r"(?:an? |the )?(?P<goal>[\w-]+(?:\s+[\w-]+){0,5}?)"
        r"(?:\s+(?:under|below|up to|at most|less than)\s*\$\s*\d+(?:\.\d{1,2})?)?[.!?]?\s*",
        message,
        re.I,
    )
    if not match:
        return None
    goal = match["goal"]
    mentions = product_mentions(goal)
    if (
        len(mentions) == 1
        and mentions[0][1] == len(goal)
        and not re.search(
            r"\b(?:no|not|without|avoid|remove|delete|ignore|compare|why|is|are|does|would|which|how|what|back|return|than|instead|same|different|and|for|need|want)\b",
            goal,
            re.I,
        )
    ):
        return goal
    return None


def catalog_request_plan(message):
    if len(message) > 500:
        return None
    bundle = bundle_request(message)
    if bundle:
        goal = bundle[0]
    else:
        lookup = re.fullmatch(
            r"\s*(?:are (.+?) (?:products? )?available|do you (?:have|carry|list) (.+?))[?!.]?\s*",
            message,
            re.I,
        )
        if not lookup:
            return None
        goal = short_product_goal(lookup[1] or lookup[2])
        if not goal:
            return None
    return IntentPlan(
        intent="search",
        scope="shopping",
        evidence=message,
        recommendation_requested=True,
        changes=[Change(field="query", value=goal, evidence=goal)],
    )


def displayed_choice_plan(state, message):
    """Answer a question about the current batch using its listing evidence."""
    active = state.active()
    if (
        not state.storefront_id
        or not active
        or not active.shown
        or len(message) > 500
        or not re.fullmatch(
            r"(?:i (?:am |run |have |get )[^$?!]+\.\s+)?"
            r"which (?:one )?of (?:these|those)(?:\s+[^?!]+)\?\s*",
            message.strip(),
            re.I,
        )
        or re.search(r"\b(?:show|find|search|change|switch)\b", message, re.I)
    ):
        return None
    return IntentPlan(
        intent="answer",
        scope="shopping",
        evidence=message,
        recommendation_requested=False,
    )


def product_evaluation_plan(state, message):
    if len(message) > 500 or not asks_what_is_better(message):
        return None
    if not (
        referenced_product_ids(message)
        or any(named_product_ids(task, message) for task in state.tasks)
    ):
        return None
    return IntentPlan(
        intent="answer", scope="shopping", evidence=message, recommendation_requested=False
    )


def fill_explicit_goal(plan, message):
    """Recover a literal product type if the model omitted its query change."""
    # Starting a named task and requesting recommendations are separate decisions.
    # Recover its literal goal even when the user is not ready for results yet.
    if plan.recommendation_requested is False and plan.intent != "new_task":
        return
    if plan.intent not in {"search", "refine", "clarify", "new_task", "switch_task"} or any(
        change.field == "query" and change.value for change in plan.changes
    ):
        return
    if re.search(r"\bback\b|\breturn\b", normalized(message)):
        return
    families = matching_families(message)
    if len(families) != 1 or re.search(
        r"\b(?:not|no|without)\b|don.t (?:need|want)", normalized(message)
    ):
        return
    terms = sorted(FAMILIES[families[0]][1], key=len, reverse=True)
    match = re.search(
        r"\b(?:" + "|".join(re.escape(term) for term in terms) + r")\w*", message, re.I
    )
    if match:
        goal = short_product_goal(message) or match.group()
        plan.changes = [change for change in plan.changes if change.field != "query"]
        plan.changes.append(Change(field="query", value=goal, evidence=goal))


def budget_refinement_plan(state, message):
    """A standalone price ceiling applies only to one established shopping task."""
    active = state.active()
    if not active or not active.query or len(state.tasks) != 1:
        return None
    if not re.fullmatch(
        r"(?:(?:wait|actually)[, ]+)?(?:under|below|less than|up to|at most) \$[1-9]\d{0,6}(?:\.\d{1,2})?(?: instead)?(?:,? same size)?",
        normalized(message).rstrip(".!"),
    ):
        return None
    # Existing price validation applies inclusive/exclusive bounds from the literal message.
    return IntentPlan(intent="refine", evidence=message, recommendation_requested=True)


def recipient_plan(state, message):
    """Resolve a complete answer to a saved recipient question without model inference."""
    task = state.active()
    if (
        not task
        or task.filters.family not in {"footwear", "apparel"}
        or (
            state.pending_kind != "recipient"
            and (not task.shown or task.recipient or task.filters.attributes.get("department"))
        )
        or len(state.displayed_task_ids) > 1
    ):
        return None
    recipient = recipient_evidence(message)
    if not recipient:
        return None
    literal, department = recipient
    if not re.fullmatch(
        r"(?:(?:it(?:'s| is)|they(?:'re| are)|these are) )?(?:for )?(?:a |an )?"
        + re.escape(normalized(literal)),
        normalized(message).rstrip(".!?"),
    ):
        return None
    return IntentPlan(
        intent="refine",
        scope="shopping",
        evidence=message,
        recommendation_requested=True,
        changes=[
            Change(field="recipient", value=literal, evidence=literal),
            Change(field="attribute.department", value=department, evidence=literal),
        ],
    )


def simple_budget_requests(message):
    """Recognize only complete, separately budgeted product clauses without extra needs."""
    if len(message) > 500:
        return False
    message = normalized(message).rstrip(".!?")
    per_item = EACH_BUDGET.search(message)
    if per_item:
        if re.search(FOREIGN_CURRENCY, message, re.I):
            return False
        clauses = split_product_requests(message[: per_item.start()])
    else:
        clauses = re.split(r"\s+(?:and|plus)\s+|;\s*", message)
    if not 2 <= len(clauses) <= 5:
        return False
    for clause in clauses:
        mentions = product_mentions(clause)
        if len(mentions) != 1:
            return False
        start, end, _, _ = mentions[0]
        prefix = (
            r"(?:(?:please )?(?:show(?: me)?|find(?: me)?|recommend(?: me)?|i need|i want) )?"
            r"(?:a |an |some )?"
        )
        if per_item:
            prefix += rf"(?:{MATERIAL_FREE_TERM} )?"
        suffix = "" if per_item else r" under \$\d{1,7}(?:\.\d{1,2})?"
        if not re.fullmatch(
            prefix,
            clause[:start],
        ) or not re.fullmatch(suffix, clause[end:]):
            return False
    return True


def filter_edit_plan(message):
    # Explicit, task-scoped preference edits from the composer use the same
    # validation and search as a spoken refinement. Preserve case in sizes.
    edit = re.fullmatch(
        r"For task ([1-9]\d{0,2}), (remove|set) (maximum price|minimum price|minimum rating|availability|color|size|material|style|scent|volume)"
        r"(?: to (.{1,120}))?",
        message,
        re.I,
    )
    if edit:
        task_id, verb, label, value = edit.groups()
        label = label.casefold()
        if int(task_id) <= TASK_LIMIT and (verb.casefold() == "remove") == (value is None):
            if label == "availability" and value is not None and value.casefold() != "in stock":
                return None
            field = {
                "maximum price": "max_price",
                "minimum price": "min_price",
                "availability": "demo_in_stock",
                "minimum rating": "min_rating",
            }.get(label, "attribute." + label)
            if (
                field == "min_rating"
                and value is not None
                and not re.fullmatch(r"[0-4](?:\.\d{1,2})?|5(?:\.0{1,2})?", value)
            ):
                return None
            if (
                value is None
                or field == "demo_in_stock"
                or field.startswith("attribute.")
                or re.fullmatch(r"\$?[0-9]{1,12}(?:\.[0-9]{1,2})?", value)
            ):
                return IntentPlan(
                    intent="refine",
                    task_id=int(task_id),
                    evidence=message,
                    recommendation_requested=True,
                    changes=[
                        Change(
                            field=field,
                            value=True if field == "demo_in_stock" and value else value,
                            evidence=message,
                        )
                    ],
                )
    return None


def archive_task_number(message):
    match = re.fullmatch(
        r"(?:please )?(?:archive|close|finish) task ([1-9]\d{0,2})",
        normalized(message).rstrip(".!"),
    )
    return int(match[1]) if match else None


def return_task_name(message):
    match = re.fullmatch(
        r"(?:please )?(?:go back|back|return|resume)(?: to)? (?:(?:the|my) )?([\w -]+)",
        normalized(message).rstrip(".!?"),
    )
    if match and (product_mentions(match[1]) or re.fullmatch(r"task [1-9]\d{0,2}", match[1])):
        return match[1]
    return None


def named_similarity_target(message):
    """Extract a literal product name from an explicit request for alternatives."""
    match = re.fullmatch(
        r"\s*(?:please\s+)?(?:(?:find|show|give|suggest|recommend)(?:\s+me)?\s+)?"
        r"(?:\d{1,4}\s+)?(?:similar\s+(?:products?|options?|items?|alternatives?)\s+(?:to|like)"
        r"|(?:products?|options?|items?)\s+similar\s+to|alternatives?\s+to|something\s+like|more\s+like)\s+"
        r"(?P<title>.+?)(?:,?\s+(?:under|below|up to|at most|less than)\s*\$\s*\d+(?:\.\d{1,2})?)?"
        r"[.!?]?\s*",
        message,
        re.I,
    )
    if not match:
        return None
    title = match["title"].strip(' "“”')
    if (
        len(title.encode("utf-8")) <= 1000
        and len(matching_families(title)) == 1
        and not re.fullmatch(rf"(?:the\s+)?(?:{PRODUCT_REFERENCE}|#[0-9]+)", title, re.I)
        and not re.match(r"(?:the\s+)?(?:this|that|these|those|it|same)\b", title, re.I)
        and not re.match(rf"the\s+(?:{'|'.join(ORDINAL_POSITION)})\b", title, re.I)
        and not re.search(
            r"[$;!?]|\b(?:but|only|instead|without|cheaper|less expensive|lower (?:price|cost)|task \d+)\b"
            r"|\b(?:option|product|item|choice|number)\s*#?\s*\d+\b",
            title,
            re.I,
        )
    ):
        return title
    return None


def fresh_search_request(message):
    """Extract a shopping request following an explicit full reset."""
    match = re.search(
        r"(?:^\s*(?:please\s+)?|\bi told you to\s+)"
        r"(?:start over|reset all|forget all(?:\s+(?:of\s+)?(?:that|my preferences))?|"
        r"forget everything|ignore all (?:past|previous)(?: requests| searches| preferences)?)"
        r"(?:[\s,.!;:—-]+(?:and\s+)?)(?P<request>.+)",
        message,
        re.I | re.S,
    )
    if not match:
        return None
    request = match["request"].strip()
    if re.match(
        r"(?:just\s+)?(?:show|find|give|recommend|suggest|i (?:need|want|am looking))\b",
        request,
        re.I,
    ):
        return request
    if restated := re.match(
        r"i asked (?:you )?(?:to )?(?:(?:show|give) )?me\s+(.+)", request, re.I | re.S
    ):
        return "Show me " + restated[1]
    return None


def direct_plan(message):
    if len(message) > 500:
        return None
    text = normalized(message).rstrip(".!?")
    edit = filter_edit_plan(message)
    if edit:
        return edit
    catalog = catalog_request_plan(message)
    if catalog:
        return catalog
    if archive_task_number(message):
        return IntentPlan(intent="preferences", evidence=message)
    target = named_similarity_target(message)
    if target:
        return IntentPlan(
            intent="search",
            evidence=message,
            recommendation_requested=True,
            changes=[Change(field="query", value=target, evidence=target)],
        )
    if simple_budget_requests(message):
        return IntentPlan(intent="search", evidence=message, recommendation_requested=True)
    if re.fullmatch(
        r"(?:(?:please|can you|could you|do you have|have you got|got|any chance of) )*"
        r"(?:(?:the )?same (?:style|vibe|look)|(?:(?:show|find|give)(?: me)? )?"
        r"(?:more|something|anything|others|options|any(?:thing)? else|any others?) "
        r"(?:like|similar to) (?:that(?: one)?|it|this(?: one)?|option \d+))"
        r"[, ]+(?:(?:but|only|a bit|a little|that's|that is) )*(?:cheaper|less expensive|lower[ -]priced|at a lower price)(?: please)?",
        text,
    ):
        return IntentPlan(
            intent="similar",
            evidence=message,
            recommendation_requested=True,
            cheaper_than_reference=True,
        )
    # UI actions carry an explicit task suffix. Route only otherwise complete
    # inspection/navigation commands; free-form requirements still use the planner.
    pinned = re.fullmatch(
        r"(.+?) \(referring to amazon:[a-z0-9]{10}(?: and amazon:[a-z0-9]{10})* in task ([1-9]\d{0,2})\)",
        text,
    )
    scoped = pinned or re.fullmatch(r"(.+?) (?:for|in) task ([1-9]\d{0,2})", text)
    if scoped and int(scoped[2]) <= TASK_LIMIT:
        task_id = int(scoped[2])
        proposal = direct_plan(scoped.group(1))
        if (
            proposal
            and (proposal.task_id is None or pinned and proposal.task_id == task_id)
            and proposal.intent
            in {
                "more",
                "cheaper",
                "different_brand",
                "compare",
                "details",
                "similar",
            }
        ):
            proposal.evidence = message
            proposal.task_id = task_id
            return proposal
    action = None
    if re.fullmatch(
        r"(?:please )?(?:start over|reset|forget (?:all|everything|my preferences)|new search)",
        text,
    ):
        action = "reset"
    elif return_task_name(message):
        action = "switch_task"
    elif text in {"show options", "show me options"}:
        action = "search"
    elif re.fullmatch(
        r"(?:(?:(?:please )?(?:show|give)(?: me)? (?:just |only )?|just |only )\d{1,4}"
        r"(?: (?:options|choices|products|results))?|\d{1,4} (?:options|choices|products|results))(?: please)?",
        number_text(text),
    ):
        action = "search"
    elif re.fullmatch(
        r"(?:please )?(?:(?:show|give|find)(?: me)? |(?:do you have )?any )?"
        r"(?:(?:\d{1,4} )?more(?: (?:options|choices|products|results))?|other (?:options|choices)|"
        r"alternatives|(?:the )?next (?:page|\d{1,4}(?: (?:options|choices|products))?)|"
        r"another \d{1,4}(?: (?:options|choices|products))?)(?: please)?",
        number_text(text),
    ):
        action = "more"
    elif re.fullmatch(
        r"(?:please )?(?:(?:can|could|would) you )?(?:(?:show|find|give)(?: me)? |"
        r"do you have |is there )?(?:a |any )?(?:cheaper|less expensive|lower[- ]priced) "
        r"(?:one|option|alternative|ones|options|alternatives)(?: please)?",
        text,
    ) or re.fullmatch(
        rf"(?:please )?(?:show (?:me )?)?(?:\d{{1,4}} )?"
        rf"(?:cheaper(?: (?:options|ones|products))?|less expensive options)(?: than (?:the )?(?:{PRODUCT_REFERENCE}))?",
        number_text(text),
    ):
        action = "cheaper"
    elif re.fullmatch(
        r"(?:please )?(?:(?:show|try)(?: me)? )?(?:another brand|(?:a )?different brands?)", text
    ):
        action = "different_brand"
    elif re.fullmatch(
        r"(?:please )?(?:make|set|change|raise|lower) (?:it|that|(?:the |my )?budget)(?: to)? \$?\d+(?:\.\d{1,2})?(?: (?:usd|dollars))?(?: please)?",
        number_text(text),
    ):
        amount = re.search(r"\d+(?:\.\d{1,2})?", number_text(text)).group()
        return IntentPlan(
            intent="refine",
            evidence=message,
            recommendation_requested=True,
            changes=[Change(field="max_price", value=amount, evidence=message)],
        )
    elif text in {"hi", "hello", "hey", "thanks", "thank you"}:
        action = "smalltalk"
    elif text in {"what are my preferences", "what are my requirements", "show my preferences"}:
        action = "preferences"
    elif re.fullmatch(
        rf"compare (?:the )?(?:first (?:two|three|four|five|\d{{1,2}})(?: (?:options|products|ones))?|"
        rf"(?:{PRODUCT_REFERENCE})(?: (?:and|vs\.?|with) (?:the )?(?:{PRODUCT_REFERENCE}))+)",
        text,
    ):
        action = "compare"
    elif re.fullmatch(
        rf"(?:show |tell me |give me )?(?:more )?(?:details|information)(?: about| on| for)? (?:the )?(?:{PRODUCT_REFERENCE})",
        text,
    ):
        action = "details"
    elif re.fullmatch(
        rf"(?:(?:show|give)(?: me)? )?(?:(?:\d{{1,4}} )?similar (?:options|products) (?:to|like)|more like) "
        rf"(?:the )?(?:{PRODUCT_REFERENCE})",
        text,
    ):
        action = "similar"
    return (
        IntentPlan(
            intent=action,
            evidence=message,
            recommendation_requested=True
            if action in {"search", "more", "cheaper", "different_brand", "switch_task", "similar"}
            else None,
        )
        if action
        else None
    )


STYLE_REFINEMENTS = {
    "too loud": ("understated plain subtle style", ["loud", "graphic", "neon"]),
    "too flashy": ("minimal understated style", ["glitter", "flashy", "sequins"]),
    "nothing too fancy": ("simple understated style", ["embellished", "sequins"]),
    "too sporty": ("understated casual style", ["sporty", "athletic"]),
    "too loose": ("slim fitted style", ["loose", "oversized"]),
    "more premium": ("classic elegant refined style", []),
    "less formal": ("casual relaxed style", ["formal"]),
    "more casual": ("casual relaxed style", []),
    "more formal": ("formal dressy style", []),
    "less flashy": ("understated minimal style", ["flashy"]),
    "more understated": ("understated minimal style", []),
    "simpler": ("simple minimal style", []),
    "softer": ("soft feel", []),
    "less sporty": ("casual understated style", ["sporty"]),
}


def style_refinement_plan(state, message):
    task = state.active()
    if not task or not task.shown or not state.storefront_id:
        return None
    style = re.fullmatch(
        r"(?:please )?(?:(?:can|could|would) you )?"
        r"(?:(?:show|find|give)(?: me)? |make (?:those|these|them) |i(?: would|'d|’d) prefer )?"
        r"(?:(?:these|those|they|this|that) (?:look|looks|are|is|feel|feels) (?:a bit )?)?"
        r"(?:some |something )?(?P<preference>" + "|".join(STYLE_REFINEMENTS) + r")"
        r"(?: (?:options|ones|instead|please))*[?!.]?",
        message.strip(),
        re.I,
    )
    if not style or (
        state.storefront_id == "beauty"
        and style["preference"].casefold() not in {"simpler", "softer"}
    ):
        return None
    literal = style["preference"]
    query, avoid = STYLE_REFINEMENTS[literal.casefold()]
    if state.storefront_id == "fashion" and literal.casefold() in {
        "less flashy",
        "more understated",
        "simpler",
    }:
        avoid = [*avoid, "statement", "oversized", "chunky"]
    return IntentPlan(
        intent="refine",
        scope="shopping",
        evidence=message,
        recommendation_requested=True,
        changes=[Change(field="need", value=literal, evidence=literal)],
        interpretation=SearchInterpretation(
            query=" ".join((task.query, query, task.need)).strip()[:500],
            evidence=literal,
            avoid_terms=avoid,
        ),
    )


def preserve_literal_metal_goal(plan, message):
    """Keep 'silver necklace' literal, using existing title/selected-color eligibility."""
    for changes, clause in [
        (plan.changes, message),
        *[(item.changes, item.evidence) for item in plan.requests],
    ]:
        phrases = []
        for start, end, _, _ in product_mentions(clause):
            prefix = re.search(r"\b(silver|gold)\s+$", clause[:start], re.I)
            if prefix:
                phrases.append((prefix.group(1).casefold(), clause[prefix.start() : end]))
        if len(phrases) != 1:
            continue
        metal, phrase = phrases[0]
        misplaced = [
            change
            for change in changes
            if change.field == "attribute.style"
            and isinstance(change.value, str)
            and normalized(change.value) == metal
            and evidence_ok(change.evidence, clause)
        ]
        if not misplaced:
            continue
        changes[:] = [
            change for change in changes if change not in misplaced and change.field != "query"
        ]
        changes.append(Change(field="query", value=phrase, evidence=phrase))
