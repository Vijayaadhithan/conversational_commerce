"""Parse single-store requests, corrections and department changes."""

import re
from dataclasses import dataclass

from app.commerce_models import IntentPlan
from app.commerce_recipients import recipient_evidence
from app.commerce_refinements import Refinement
from app.commerce_text import normalized, product_mentions
from app.search_normalization import normalize_search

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
            r"(?:(?:please |just |only |show me |do you have |anything |something |i |want |the |products |ones |with )*)(?:without (?:added )?fragrances?|no (?:added )?fragrances?|avoid fragrances?|fragrance[ -]free)(?: ones| products| only| please)?",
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
