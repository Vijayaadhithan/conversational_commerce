"""Intent for validated shopping conversations."""

import re
from decimal import Decimal

from app.commerce_intent_rules import (
    archive_task_number,
    catalog_request_plan,
    filter_edit_plan,
    named_similarity_target,
    return_task_name,
    simple_budget_requests,
)
from app.commerce_intent_rules import budget_refinement_plan as budget_refinement_plan
from app.commerce_intent_rules import recipient_plan as recipient_plan
from app.commerce_models import TASK_LIMIT, Change, IntentPlan, SearchInterpretation
from app.commerce_text import (
    PRODUCT_REFERENCE,
    evidence_ok,
    normalized,
    number_text,
    product_mentions,
)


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
        r"(?:please )?(?:start over|start fresh|reset(?: all| (?:my )?search)?|"
        r"ignore (?:all|everything)|forget (?:all|everything|my preferences)|new search|"
        r"clear (?:all )?(?:filters|preferences|(?:my )?search))",
        text,
    ):
        action = "reset"
    elif return_task_name(message):
        action = "switch_task"
    elif text in {"show options", "show me options"} or re.fullmatch(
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
        r"do you have |is there )?(?:a |any |something )?"
        r"(?:cheaper|less expensive|lower[- ]priced|more affordable)"
        r"(?: (?:one|option|alternative|ones|options|alternatives))?(?: please)?",
        text,
    ) or re.fullmatch(
        rf"(?:please )?(?:show (?:me )?)?(?:\d{{1,4}} )?"
        rf"(?:cheaper(?: (?:options|ones|products))?|less expensive options|more affordable options)(?: than (?:the )?(?:{PRODUCT_REFERENCE}))?(?: please)?",
        number_text(text),
    ):
        action = "cheaper"
    elif re.fullmatch(
        r"(?:please )?(?:(?:show|try)(?: me)? )?(?:another brand|(?:a )?(?:different|new) brands?|"
        r"(?:switch|change) brands?|(?:not|skip|avoid) (?:this|that) brand)",
        text,
    ):
        action = "different_brand"
    elif budget_edit := re.fullmatch(
        r"(?:please )?(?:make|set|change|raise|lower) "
        r"(?:(?P<budget>(?:the |my )?budget)|it|that)(?: to)? "
        r"(?P<currency>\$)?(?P<amount>\d+(?:\.\d{1,2})?)(?P<unit> (?:usd|dollars))?(?: please)?",
        number_text(text),
    ):
        amount = budget_edit["amount"]
        if (budget_edit["budget"] or budget_edit["currency"] or budget_edit["unit"]) and Decimal(
            amount
        ) > 0:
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
