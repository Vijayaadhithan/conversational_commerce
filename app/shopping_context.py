"""Resolve references, corrections and constraints before ranking catalogue items.

Only bounded, evidenced changes may take the short path. Other requests still go
through the planner and the existing validation, including compound purchases.
"""

import re
from dataclasses import dataclass, replace

from app.commerce_errors import PreferenceConflict
from app.commerce_models import ACTIVE_TASK_LIMIT, IntentPlan
from app.commerce_recipients import recipient_evidence
from app.commerce_refinements import Refinement, carry_budget, linked, simple_edit
from app.commerce_text import CLOTHING_COLOR, budget_overrides, normalized, product_mentions
from app.listing_constraints import OPERATORS, apply_features, quoted_features
from app.search_normalization import normalize_search
from app.storefronts import STOREFRONTS

CHILD = re.compile(r"\b(new[ -]?borns?|just born|bab(?:y|ies)|infants?)\b", re.I)
ADULT = re.compile(
    r"\b(?:adult|grown[ -]?up)\s+(girls?|boys?|lad(?:y|ies)|women|woman|men|man)\b", re.I
)
BODY = re.compile(
    r"\b(?:over[ -]?weight|fat(?:ty)?|heavyset|plus[ -]?si[sz]e[d]?|big guy|chubby|\d{2,3}\s*(?:kg|kilos?|pounds?|lbs?))\b"
)
CORRECTION = re.compile(
    r"\b(?:i (?:already )?(?:said|told|asked|meant|wanted)|i (?:just )?wanted|my intent|instead|ignored|previous|actually|i mean|i see|you (?:showed|shown|missed))\b"
)
EXCLUSION = re.compile(
    r"\b(?:other than|except(?: for)?|excluding|exclude|anything but|no more|without|apart from|do(?:n.t| not) show(?: me)?)\s+(?:any |the |a )?(dress(?:es)?|skirts?|shirts?|jackets?|pants|jeans|socks?)\b(?!\s+(?:shirts?|pants?|shoes?))"
)
SECTION = re.compile(
    r"\b(beauty(?: and personal care)?|footwear|clothing|fashion accessories)\b(?:\s+(?:products?|items?|section|department|collection))?"
)
DESIGNS = {
    "floral": r"\b(?:flower(?:s|y)?|florals?)\b",
    "frill": r"\b(?:frill(?:s|y|ed)?|ruffle[ds]?)\b",
}
EXCLUDED = {
    "dress": "dresses",
    "dresses": "dresses",
    "skirt": "skirts",
    "shirt": "shirts",
    "jacket": "jackets",
    "pant": "pants",
    "jean": "jeans",
    "sock": "socks",
}
SCOPES = {"beauty": "beauty", "footwear": "footwear", "clothing": "clothing", "fashion": "fashion"}
SENSITIVE = re.compile(
    r"\b(?:cart|basket|order|buy|wishlist|compare|save|forget|remove|reset|details|price|rating|delivery|stock|brand|allerg\w*|ingredient\w*|pregnan\w*|safe|shipping|similar|cheaper|cheapest|most expensive)\b"
)


@dataclass(frozen=True)
class Request:
    edit: Refinement | None = None
    goal: str = ""
    audience: str = ""
    department: str = ""
    recipient: str = ""
    exclude: tuple[str, ...] = ()
    designs: tuple[str, ...] = ()
    section: str = ""
    question: str = ""
    pending: str = ""
    fragrance: bool = False
    restore_design: bool = False
    restart: bool = False
    correction: bool = False

    def plan(self, state, message):
        return IntentPlan(
            intent="new_task"
            if self.restart and state.active()
            else "refine"
            if state.active()
            else "search",
            scope="shopping",
            requested_storefront=self.section or None,
            evidence=message[:500],
            recommendation_requested=True,
        )


def section_request(text):
    """Accept an explicit destination, including a fresh start in a different section."""
    if re.search(r"\bno\b", text.replace("no saved tasks", "")) or re.search(r"\d|[$€£₹]", text):
        return None
    match = SECTION.search(text)
    if not match or re.search(r"\b(?:except|without|not|avoid|don.t|no more|back to)\b", text):
        return None
    rest = text[: match.start()] + " " + text[match.end() :]
    words = set(re.findall("[a-z]+", rest))
    if words - set(
        "can could would you we move head over switch navigate take change jump visit show get give find browse some me us please only just any more i want need all fresh new start no saved tasks let s go to open see the in products what do have now instead looking for".split()
    ):
        return None
    return SCOPES[match[1].split()[0]]


def resolve_request(state, message):
    """Share the same feature parser across sections and preserve the existing dialogue routes."""
    if (
        not state.storefront_id
        or len(message) > 500
        or len(state.displayed_task_ids) > 1
        or state.pending_request
        or state.pending_shared_refinement
    ):
        return None
    text = normalized(message)
    if re.search(r"\b(?:task \d+|start over|back to|return to|new search)\b", text):
        return None
    if re.search(
        r"\b(?:i (?:really )?(?:like|love|hate)|looks? (?:good|nice|great)|don't need|do not need)\b",
        text,
    ) and not re.search(r"\b(?:show|find|give|need to see)\b", text):
        return None
    if state.active() and state.active().unsupported:
        return None
    task = state.active()
    if task and task.recipient.startswith("my ") and state.pending_kind == "gift_size":
        size = re.fullmatch(
            r"(?:(?:she|he|they) wears? )?(?:a |an )?(?:size )?(?:(us|uk|eu) (?:size )?)?(\d{1,2}(?:\.5)?|xxs|xs|s|m|l|xl|xxl|[23]xl)(?: please)?",
            text.strip(" .!?"),
        )
        if size:
            value = size[2].upper()
            edit = Refinement(task.query, task.filters.family)
            if state.storefront_id == "footwear" and value[0].isdigit():
                if not size[1]:
                    return Request(
                        goal=task.query,
                        edit=edit,
                        question=f"Is that US, UK or EU sizing? You can say “US {value}”.",
                        pending="gift_size",
                    )
                value = size[1].upper() + " " + value
            elif size[1] or state.storefront_id != "clothing":
                return None
            return Request(goal=task.query, edit=replace(edit, attributes=(("size", value),)))
    gift = re.fullmatch(
        r"(?:(?:show me|find me|i need|what about|how about|recommend|suggest) )?(?:a pair of |some |a |an )?"
        r"([\w -]+?) for (my (?:sister|brother|mom|mum|dad|mother|father|wife|husband|daughter|son|friend|partner))"
        r"(?: (?:at the same budget|with the same budget|(?:under|below|up to|at most) \$?\d{1,6}(?:\.\d{1,2})?))?",
        text.strip(" .!?"),
    )
    if gift:
        from app.storefronts import FAMILY_STOREFRONT

        mentions = product_mentions(gift[1])
        if len(mentions) == 1 and mentions[0][3] == gift[1]:
            family = mentions[0][2]
            if FAMILY_STOREFRONT[family] == state.storefront_id:
                return Request(
                    goal=gift[1],
                    recipient=gift[2],
                    restart=True,
                    edit=Refinement(
                        gift[1], family, restart=True, carry_budget="same budget" in text
                    ),
                )
    original = _specific_request(state, message)
    if original and (
        state.storefront_id == "beauty"
        or original.question
        or original.section
        or original.fragrance
        or original.restore_design
    ):
        return original
    features = quoted_features(text)
    # Analyse the main subject separately from its qualifiers so an excluded
    # garment cannot be mistaken for a second shopping task.
    if features and not original:
        core = text
        for feature in features:
            core = core.replace(feature.words, " ", 1)
        core = re.sub(r"\b(?:without|except|excluding|exclude|avoid|no|not|and|with)\b", " ", core)
        if CHILD.search(core) and not re.search(
            r"\b(?:no|not|without|avoid|except) (?:an? )?(?:baby|infant|newborn)\b", text
        ):
            original = _specific_request(state, core)
    if original:
        if (
            original.exclude
            and len(features) == 1
            and features[0].excluded
            and features[0].words in EXCLUSION.search(text)[0]
        ):
            return original
        if original.designs and features:
            # Let the literal expression own a mixed OR group. Applying both
            # the existing design filter and the OR group would lose alternatives.
            if any(not f.excluded and " or " in f.words for f in features):
                original = replace(original, designs=())
        if not features and (
            original.correction or original.designs or original.pending or original.exclude
        ):
            return original
    edit = simple_edit(state, message, base=original)
    if edit:
        if original:
            if original.designs:
                edit = replace(
                    edit,
                    features=tuple(
                        f
                        for f in edit.features
                        if f.excluded or not any(re.fullmatch(p, f.words) for p in DESIGNS.values())
                    ),
                )
            return replace(original, edit=edit)
        return Request(goal=edit.goal, restart=edit.restart, edit=edit)
    if (
        original
        and not features
        and (
            original.department
            or state.pending_kind == "fit_size"
            or re.fullmatch(
                r"(?:do you have |show me )?(?:anything|something) for (?:a )?(?:just born baby|newborn|baby)[ ?.]*",
                text,
            )
        )
    ):
        return original
    return None


def _specific_request(state, message):
    text = normalized(message).strip(" .?!…")
    task = state.active()
    if (
        not text
        or len(message) > 500
        or SENSITIVE.search(text)
        or re.search(r"[€£₹]|\b(?:usd|dollars?)\b", text)
    ):
        return None
    if re.search(
        r"\b(?:this one|option|that one|how much|which one|why is|what is|what.s|available in|does (?:this|it)|do these|suitable for|what about (?:this|that))\b",
        text,
    ):
        return None
    if re.search(
        r"\b(?:not for|allergic|unless|if|no need|instead of|rather than|avoid|doesn.t|never|either|not only)\b",
        text,
    ):
        return None
    if re.search(
        r"\b(?:how many|more options|which (?:one|option)|that one|first|second|last one|keep|other brands?|difference|sort|best|worst|stock|amazing|looks? (?:good|great|awful|nice|bad)|hate (?:this|those)|love (?:this|those)|why are)\b",
        text,
    ) and not CORRECTION.search(text):
        return None
    if section := section_request(text):
        if section != state.storefront_id or section == "beauty":
            return Request(
                section=section, goal="beauty products" if section == "beauty" else "", restart=True
            )
    if (
        re.search(r"\bmoisturi[sz]ers?\b", text)
        and state.storefront_id != "beauty"
        and beauty_request(None, text)
    ):
        return Request(section="beauty", restart=True)
    if state.storefront_id == "beauty":
        return beauty_request(task, text)
    if state.storefront_id != "clothing":
        return None
    if re.search(
        r"\b(?:don.t|do not|stop|not|avoid|without|except|no|neither)\b", text
    ) and not EXCLUSION.search(text):
        return None
    if (
        task
        and state.pending_kind == "restore_design"
        and task.pending_kind == "restore_design"
        and re.fullmatch(
            r"yes(?: please)?|sure|ok(?:ay)?|show (?:me )?(?:them|those|the previous selection)|go ahead",
            text,
        )
    ):
        return Request(goal=task.query, restore_design=True)
    clean = normalize_search(text, storefront_id="clothing")
    mentions = product_mentions(clean)
    if any(family != "apparel" for _, _, family, _ in mentions):
        return None
    if re.search(r"\b(?:instead of|rather than)\b", text):
        return None
    correction = bool(CORRECTION.search(text))
    prev = task.query if task else ""
    prev_age = task.filters.audience if task else None
    if (
        state.pending_kind == "fit_item"
        and not mentions
        and re.search(r"\b(?:said|told|already|just|need|what|mean)\b", text)
    ):
        return Request(
            question="I understand you want a comfortable fit. Would you like shirts, trousers or something else?",
            pending="fit_item",
        )
    if BODY.search(text):
        if re.search(r"\b(?:weight loss|lose weight|slim down|health|diet)\b", text):
            return None
        recipient = recipient_evidence(message)
        department = recipient[1] if recipient else ""
        if not mentions or all(
            x[3] in {"clothing", "apparel", "outfits", "outfit"} for x in mentions
        ):
            return Request(
                question="What would you like to wear? I can help you find a comfortable fit if you tell me the item and your usual size.",
                department=department,
                restart=state.pending_kind != "fit_item",
                pending="fit_item",
            )
        if len(mentions) == 1:
            return Request(
                goal=mentions[0][3],
                department=department,
                pending="fit_size",
                restart=state.pending_kind != "fit_item",
                correction=correction,
            )
    if (
        state.pending_kind in {"fit_item", "fit_size"}
        and len(mentions) == 1
        and not (
            CHILD.search(text)
            or ADULT.search(text)
            or EXCLUSION.search(text)
            or recipient_evidence(text)
        )
    ):
        return Request(goal=mentions[0][3], pending="fit_size")
    if (
        state.pending_kind == "fit_size"
        and task
        and re.fullmatch(
            r"(?:any size|skip|just show (?:them|me)|(?:size )?(?:[xsml]|xx?s|[23x]?xl|medium|large|small))",
            text,
        )
    ):
        return Request(goal=prev)
    excluded = tuple(
        dict.fromkeys(
            EXCLUDED[m[1] if m[1].startswith("dress") else m[1].removesuffix("s")]
            for m in EXCLUSION.finditer(text)
        )
    )
    if excluded:
        positive = product_mentions(EXCLUSION.sub("", clean))
        if len(positive) > 1 or re.search(r"\b(?:and|or)\b", text):
            return None
        goal = positive[0][3] if positive else "clothing"
        return Request(
            goal=goal,
            exclude=excluded,
            restart=not (task and task.filters.exclude_types),
            correction=correction,
        )
    if adult := ADULT.search(text):
        if len({m[3] for m in mentions}) > 1:
            return None
        department = "womens" if adult[1].lower().startswith(("g", "w", "l")) else "mens"
        return Request(
            goal=mentions[-1][3] if mentions else prev or "clothing",
            audience="adult",
            department=department,
            correction=True,
        )
    if re.fullmatch(
        r"(?:please )?(?:show|give|find)(?: me)? (girls?|boys?|womens?|mens?)(?:['’]s?)? (?:collections?|clothes|clothing|styles?)",
        text,
    ):
        if recipient := recipient_evidence(message):
            return Request(goal="clothing", department=recipient[1], restart=True)
    baby = CHILD.search(text)
    goals = {m[3] for m in mentions}
    if len(goals) > 1:
        return None
    goal = next(iter(goals), "")
    designs = tuple(k for k, pattern in DESIGNS.items() if re.search(pattern, text))
    if len(designs) > 1 and not re.search(r"\bor\b|/", text):
        return None
    if (
        designs
        and task
        and prev
        and not (baby and not prev_age)
        and (
            prev_age
            or state.pending_kind == "design"
            or "frill" in designs
            or re.search(r"\bflowers?\b", text)
        )
        and (not goal or goal in prev.lower())
    ):
        return Request(goal=prev, designs=designs, correction=correction)
    narrowing = bool(
        re.search(
            r"\b(?:only|just|those|these|ones|same|previous|instead|from (?:that|the))\b", text
        )
    )
    if (
        not baby
        and prev_age in {"baby", "newborn"}
        and narrowing
        and goal
        and not recipient_evidence(text)
        and not re.search(r"\b(?:adults?|wife|husband|for me|new search|myself)\b", text)
    ):
        return Request(goal=goal, audience=prev_age, designs=designs)
    if baby:
        if (
            re.search(
                r"\b(?:doll|maternity|adult|baby blue|baby pink|baby shower|baby oil)\b", text
            )
            and not correction
        ):
            return None
        age = "newborn" if "born" in baby[0] else "baby"
        if prev_age == "newborn" and correction:
            age = prev_age
        return Request(
            goal=goal or "clothing",
            audience=age,
            designs=designs,
            restart=not prev_age or prev_age == "adult",
            correction=correction,
        )
    return None


def beauty_request(task, text):
    if re.fullmatch(
        r"(?:please )?(?:(?:can|could) (?:i|you) )?(?:have|show|find|give|recommend)(?: me)? (?:some )?(?:men['’]?s )?moisturi[sz]ers?(?: for men)?",
        text,
    ):
        return Request(
            goal="moisturizers for men" if "men" in text else "moisturizers", restart=True
        )
    if not task or task.filters.family != "skin_care" or not task.query:
        return None
    if re.search(
        r"\b(?:not|don.t need|no need|either|with fragrance|unscented|less chemical)\b", text
    ):
        return None
    wants_free = re.search(
        r"\b(?:fragrance[ -]free|without (?:any |added )?fragrances?|no (?:added )?fragrances?|hate fragrances?|avoid fragrances?)\b",
        text,
    )
    vague = re.search(r"\bchemical[ -]free\b", text)
    if (
        wants_free
        and not vague
        and re.fullmatch(
            r"(?:(?:please |just |only |show me |i |want |the |products |ones |with )*)(?:without (?:added )?fragrances?|no (?:added )?fragrances?|avoid fragrances?|fragrance[ -]free)(?: ones| products| only| please)?",
            text,
        )
    ):
        return Request(goal=task.query, fragrance=True)
    if vague and (wants_free or re.search(r"\bno smell\b", text)):
        return Request(
            question="I can check for a fragrance-free label, though a product can still have a scent. I can’t verify ‘chemical-free’. Should I start with fragrance-free options, or is there a specific ingredient you want to avoid?",
            pending="ingredient",
        )
    if (
        task
        and task.pending_kind == "ingredient"
        and re.fullmatch(
            r"yes(?: please)?|sure|ok(?:ay)?|go ahead|fragrance[ -]free(?: only)?", text
        )
    ):
        return Request(goal=task.query, fragrance=True)
    return None


def grounded_request(state, plan, message):
    """Use a planner's verbatim span only when the remainder is conversational."""
    clause = plan.shopping_clause
    if (
        not clause
        or message.count(clause) != 1
        or len(message) > 500
        or plan.requests
        or plan.feedback
        or state.browsing_paused
        or plan.scope != "shopping"
        or plan.intent not in {"search", "new_task", "refine", "clarify"}
    ):
        return None
    outside = normalized(message.replace(clause, " "))
    if (
        product_mentions(outside)
        or recipient_evidence(outside)
        or CHILD.search(outside)
        or SENSITIVE.search(outside)
        or re.search(
            r"\d|[$€£₹]|\b(?:not|never|don.t|except|avoid|only|size|without|no|but|or|if|under|over|cotton|silk|wool|linen|polyester|denim|"
            + CLOTHING_COLOR
            + r")\b",
            outside,
        )
    ):
        return None
    if any(change.evidence not in clause for change in plan.changes):
        return None
    if any(c.field in OPERATORS for c in plan.changes):
        return None
    # A quoted fragment cannot account for a feature in the omitted text.
    if quoted_features(message) != quoted_features(clause):
        return None
    return resolve_request(state, clause)


def reconcile_plan(state, plan, message):
    """Bind model-extracted refinements to the current subject, without accepting fabricated slots."""
    if plan.requests or plan.intent not in {
        "search",
        "new_task",
        "refine",
        "switch_task",
        "clarify",
    }:
        return
    text = normalized(message)
    if (
        plan.intent == "switch_task"
        and plan.requested_storefront
        and plan.requested_storefront != state.storefront_id
        and re.search(r"\b(?:beauty|clothing|footwear|accessories)\b", text)
    ):
        plan.intent = "new_task"
        plan.task_id = None
        plan.recommendation_requested = True
    # Use only quoted fragments. Preserve the raw utterance in conversation history.
    if CORRECTION.search(text):
        for change in plan.changes:
            if change.field not in {"need", "query"} or not isinstance(change.value, str):
                continue
            if normalized(change.value) not in text or not CORRECTION.search(
                normalized(change.value)
            ):
                continue
            # Keep actual shopper constraints after the conversational prefix.
            cleaned = re.sub(
                r"^(?:i (?:already )?(?:said|asked|told)(?: you)?(?: that)?(?: to)?|i meant)[,.! ]+(?:(?:i (?:need|want)|show me|give me) )?",
                "",
                change.value,
                flags=re.I,
            )
            if cleaned != change.value and product_mentions(cleaned) and len(cleaned) <= 500:
                change.value = change.evidence = cleaned
    task = state.active()
    if (
        task
        and linked(state, message)
        and not recipient_evidence(message)
        and not re.search(r"\b(?:new search|instead for|for me|another person|myself)\b", text)
    ):
        if plan.intent in {"new_task", "search"} and plan.requested_storefront in {
            None,
            state.storefront_id,
        }:
            plan.intent = "refine"


def run_resolved(state, plan, message, search, request):
    """Apply only the validated delta. Keep the same task for narrowing and repair."""
    from app.commerce_discovery import question
    from app.commerce_recommendations import recommend_or_inspect
    from app.commerce_task_history import make_search_room, task_limit_reply
    from app.search_models import ProductFilters

    before = state.model_copy(deep=True) if request.edit else None
    previous = state.active()
    state.turns += 1
    if request.restart or not state.active():
        if len(state.tasks) >= ACTIVE_TASK_LIMIT and not make_search_room(state, 1):
            return task_limit_reply(state, message, plan)
        state.active_task_id = state.add_task().id
    task = state.active()
    state.displayed_task_ids = [task.id]
    state.pending_request = state.pending_shared_refinement = None
    task.pending_kind = state.pending_kind = task.pending_question = state.pending_question = ""
    task.sources.pop("retrieval_interpretation", None)
    if request.goal and request.goal != task.query:
        task.query = request.goal
        task.sources["query"] = {"value": task.query, "source": "context", "evidence": message}
        task.sources.pop("bundle_contents", None)
        task.focused_positions = []
        task.focused_product_ids = []
        task.comparison_ids = []
    if request.edit and request.edit.carry_budget:
        try:
            carry_budget(previous, task)
        except PreferenceConflict as exc:
            return before, {"action": "clarify", "reply": str(exc), "products": [], "search": None}
    fields = task.filters.model_dump()
    fields["storefront_id"] = state.storefront_id
    fields["domain"] = STOREFRONTS[state.storefront_id]["domain"]
    if request.edit:
        fields["family"] = request.edit.family
    elif state.storefront_id == "clothing":
        fields["family"] = "apparel"
    else:
        fields["family"] = None if request.section else "skin_care"
    attrs = fields["attributes"]
    if request.recipient:
        task.recipient = request.recipient
        task.sources["recipient"] = {"value": task.recipient, "evidence": message}
    if request.department:
        attrs["department"] = request.department
        task.recipient = request.department
        task.sources["attribute.department"] = {"value": request.department, "evidence": message}
    if request.audience:
        fields["audience"] = request.audience
        if request.audience in {"baby", "newborn"}:
            task.recipient = request.audience
            attrs.pop("department", None)
            fields.pop("department_exclusive", None)
            task.sources.pop("attribute.department", None)
        task.sources["recipient"] = {"value": task.recipient, "evidence": message}
    if request.restore_design:
        fields["designs_any"] = task.last_search.get("filters_applied", {}).get("designs_any", [])
        task.sources.pop("designs_any", None)
        if fields["designs_any"]:
            task.sources["designs_any"] = {
                "value": fields["designs_any"],
                "source": "last_search",
                "evidence": message,
            }
    if request.designs:
        attrs.pop("style", None)
        fields["designs_any"] = list(request.designs)
        task.sources["designs_any"] = {"value": list(request.designs), "evidence": message}
    if request.exclude:
        fields["exclude_types"] = list(
            dict.fromkeys([*fields.get("exclude_types", []), *request.exclude])
        )
        task.sources["exclude_types"] = {"value": fields["exclude_types"], "evidence": message}
    if request.fragrance and task.needs:
        task.needs = [
            n
            for n in task.needs
            if not re.search(
                r"\b(?:i hate fragrances?|no smell|fragrance[ -]free)\b", n.value, re.I
            )
        ]
        task.need = "; ".join(n.value for n in task.needs)
        if not task.need:
            task.sources.pop("need", None)
    if request.fragrance:
        attrs["fragrance_free"] = True
        task.sources["attribute.fragrance_free"] = {
            "value": True,
            "source": "confirmed_preference",
            "evidence": message,
        }
    text = normalized(message).strip(" .?!")
    for field, pattern in (
        ("color", CLOTHING_COLOR),
        ("material", "cotton|linen|wool|silk|denim|polyester"),
        ("size", "xxs|xs|s|m|l|xl|xxl|[23]xl|small|medium|large"),
    ):
        match = re.search(r"\b(?:" + pattern + r")\b", text)
        if not request.edit and match and (field != "size" or "size" in text or match[0] == text):
            attrs[field] = match[0].upper() if field == "size" else match[0]
            task.sources["attribute." + field] = {"value": attrs[field], "evidence": match[0]}
    size_reply = (
        before
        and before.pending_kind == "gift_size"
        and request.edit
        and not request.restart
        and (request.pending == "gift_size" or "size" in dict(request.edit.attributes))
    )
    for k, v in ({} if size_reply else budget_overrides(message)).items():
        fields[k] = v
        task.sources[k] = {"value": str(v), "evidence": message}
    if request.edit:
        for key, value in request.edit.attributes:
            attrs[key] = value
            task.sources["attribute." + key] = {"value": value, "evidence": message}
        try:
            apply_features(task, fields, request.edit.features, message, request.edit.remove)
        except PreferenceConflict as exc:
            return before, {"action": "clarify", "reply": str(exc), "products": [], "search": None}
    task.filters = ProductFilters.model_validate(fields)
    ask = request.question
    if request.pending == "fit_size" and "size" not in attrs:
        ask = "What size do you normally wear? Weight alone doesn’t tell me how a shirt will fit. You can also say “any size”."
        if "shirt" not in task.query:
            ask = "What size do you usually wear? You can also say “any size”."
    if ask:
        plan.intent = "clarify"
        plan.recommendation_requested = False
        task.pending_kind = request.pending
        task.pending_question = ask
        return state, question(state, ask, request.pending)
    state, result = recommend_or_inspect(state, plan, message, "", search)
    if request.recipient and result["products"] and state.storefront_id in {"clothing", "footwear"}:
        ask = "What size does your " + request.recipient.removeprefix("my ") + " wear?"
        if state.storefront_id == "footwear":
            ask += " Please include US, UK or EU."
        state.pending_kind = task.pending_kind = "gift_size"
        state.pending_question = task.pending_question = ask
        result["reply"] += "\n" + ask
    if (
        request.correction
        and result["products"]
        and not result["reply"].startswith("Thanks for clarifying")
    ):
        result["reply"] = "Thanks for pointing that out. " + result["reply"]
    return state, result
