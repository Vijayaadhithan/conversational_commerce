"""Three-tier conversation memory: session brief, rolling chat summary, and unified recall."""

import re

from app.commerce_text import normalized
from app.shopper_profile import describe as describe_profile

OCCASION_PATTERNS = (
    re.compile(
        r"\b(?:for|to|at|attending|going to|headed to|preparing for)\s+"
        r"(?:a |an |my |our |the )?"
        r"((?:(?:outdoor|indoor|summer|winter|spring|fall|autumn|beach|casual|formal|smart casual|business casual|office|work|evening|cocktail|holiday|birthday|graduation|job|first[- ]day)\s+){0,3}"
        r"(?:wedding|interview|conference|vacation|trip|holiday|party|dinner|date(?: night)?|gala|graduation|baby shower|first day (?:at work|in the office|at my new job)|work|office|commute|gym|workout|travel|festival))",
        re.I,
    ),
    re.compile(
        r"\b((?:outdoor|summer|winter|beach|work|office)\s+(?:wedding|trip|vacation|conference|party|commute))\b",
        re.I,
    ),
)

VIBE_TERMS = (
    "minimalist",
    "understated",
    "classic",
    "modern",
    "casual",
    "smart casual",
    "business casual",
    "formal",
    "sporty",
    "athletic",
    "boho",
    "vintage",
    "streetwear",
    "breathable",
    "lightweight",
    "comfortable",
    "comfy",
    "cozy",
    "tailored",
    "relaxed",
    "oversized",
    "slim fit",
    "earth tones",
    "neutral tones",
    "neutrals",
    "pastel",
    "monochrome",
    "elegant",
    "dressy",
    "subtle",
    "simple",
)
VIBE_PATTERN = re.compile(
    r"\b("
    + "|".join(re.escape(term) for term in sorted(VIBE_TERMS, key=len, reverse=True))
    + r")\b",
    re.I,
)

SOFT_DISLIKE_PATTERN = re.compile(
    r"\b(?:hate|dislike|avoid|don['’]?t like|do not like|not a fan of|no|nothing too|too)\s+"
    r"(flashy|loud|bright|floral|tight|loose|baggy|heavy|bulky|itchy|scratchy|sporty|formal|"
    r"shiny|sparkly|glittery|scented|fragrant|strong (?:scents?|smells?|fragrances?)|logos?|big logos?|prints?|patterns?)\b",
    re.I,
)

RECIPIENT_CONTEXT_PATTERN = re.compile(
    r"\b(?:for|buying for|shopping for|gift for|present for)\s+"
    r"(my (?:wife|husband|partner|girlfriend|boyfriend|mom|mum|mother|dad|father|"
    r"sister|brother|daughter|son|friend|boss|coworker|colleague|grandma|grandpa)"
    r"(?:\s+who\s+[^.!?,;]{3,60})?)",
    re.I,
)

SESSION_BUDGET_PATTERN = re.compile(
    r"\b(?:total budget|overall budget|whole (?:outfit|trip|order) budget|spend in total|"
    r"budget for (?:all|everything|the (?:trip|outfit|event)))\s*(?:is|of|around|about|under|up to)?\s*"
    r"(\$?\d{1,6}(?:\.\d{1,2})?)",
    re.I,
)

META_SKIP = re.compile(
    r"\b(?:start over|reset|forget|clear shopping memory|turn on shopping memory|"
    r"turn off shopping memory|show my shopping memory|what do you remember)\b",
    re.I,
)


def _dedupe_bounded(items, limit):
    seen = set()
    result = []
    for item in items:
        clean = " ".join(str(item).split()).strip()
        key = clean.casefold()
        if clean and key not in seen:
            seen.add(key)
            result.append(clean)
    return result[-limit:]


def update_session_brief(state, message, plan=None, commerce=None, *, decision_signal=None):
    """Extract durable session-wide context shared across tasks without altering hard filters."""
    text = (message or "").strip()
    if not text or len(text) > 1000 or META_SKIP.search(text):
        return state.session_brief
    brief = state.session_brief
    lower = normalized(text)

    # Clear session context if the user explicitly asked to leave a topic or reset.
    if commerce and (
        commerce.get("shopping_reset") or commerce.get("dialogue_act") == "leave_topic"
    ):
        state.session_brief = type(brief)()
        return state.session_brief

    # Do not extract occasion/vibe from pure courtesy turns.
    if commerce and commerce.get("dialogue_act") in {
        "thanks",
        "social",
        "check_in",
        "appreciation",
    }:
        return brief

    # 1. Explicit occasion from planner assistant_action or natural language.
    if plan and plan.assistant_action and plan.assistant_action.occasion:
        brief.occasion = plan.assistant_action.occasion.strip()[:160]
    else:
        for pattern in OCCASION_PATTERNS:
            if match := pattern.search(text):
                candidate = " ".join(match.group(1).split()).strip(" .,!?")
                if 3 <= len(candidate) <= 120:
                    brief.occasion = candidate
                    break

    # 2. Session-level style vibe keywords.
    vibes = list(brief.style_vibe)
    for match in VIBE_PATTERN.finditer(text):
        term = match.group(1).lower()
        prefix = lower[max(0, match.start() - 18) : match.start()]
        if re.search(r"\b(?:not|no|never|without|avoid|hate|too)\s+$", prefix):
            continue
        vibes.append(term)
    brief.style_vibe = _dedupe_bounded(vibes, 6)

    # 3. Soft dislikes ("too flashy", "hate loud logos", "nothing too tight").
    dislikes = list(brief.soft_dislikes)
    for match in SOFT_DISLIKE_PATTERN.finditer(text):
        dislikes.append(match.group(1).lower())
    if plan and plan.interpretation and plan.interpretation.avoid_terms:
        dislikes.extend(term.lower() for term in plan.interpretation.avoid_terms if len(term) <= 40)
    brief.soft_dislikes = _dedupe_bounded(dislikes, 8)

    # 4. Recipient context ("gift for my mom who loves gardening").
    if recipient_match := RECIPIENT_CONTEXT_PATTERN.search(text):
        brief.recipient_context = " ".join(recipient_match.group(1).split()).strip(" .,!?")[:160]
    elif (
        decision_signal
        and decision_signal.get("for_someone_else")
        and state.active()
        and state.active().recipient
    ):
        brief.recipient_context = state.active().recipient[:160]

    # 5. Session total budget (separate from individual task hard max_price).
    if plan and plan.assistant_action and plan.assistant_action.total_budget:
        amount = plan.assistant_action.total_budget.lstrip("$").strip()
        if amount:
            brief.session_budget = f"${amount} total"
    elif budget_match := SESSION_BUDGET_PATTERN.search(text):
        amount = budget_match.group(1).lstrip("$")
        brief.session_budget = f"${amount} total"

    # 6. Decision-confirmed session context notes (bounded, concise).
    if decision_signal and decision_signal.get("session_occasion_context") and not brief.occasion:
        snippet = " ".join(text.split())[:110]
        if snippet:
            brief.notes = _dedupe_bounded([*brief.notes, snippet], 8)

    # 7. Append compact factual turn digest so context survives beyond the 3-turn recent window.
    digest = _turn_digest(state, text, plan, commerce)
    if digest:
        brief.history_digest = _dedupe_bounded([*brief.history_digest, digest], 12)

    return brief


def _turn_digest(state, message, plan, commerce):
    """Build a compact, factual one-line record of a substantive turn."""
    if not commerce:
        return ""
    action = commerce.get("action", "")
    if action in {"smalltalk"} and commerce.get("dialogue_act") in {
        "thanks",
        "social",
        "check_in",
        "appreciation",
    }:
        return ""
    active = state.active()
    if action == "recommend":
        products = commerce.get("products") or []
        goal = active.query if active and active.query else "items"
        if products:
            prices = [
                float(p["price"]["amount"])
                for p in products
                if isinstance(p.get("price"), dict) and p["price"].get("amount")
            ]
            span = (
                f" (${min(prices):.0f}-${max(prices):.0f})"
                if len(prices) >= 2
                else f" (${prices[0]:.0f})"
                if len(prices) == 1
                else ""
            )
            return f"Browsed {len(products)} {goal}{span}"
        return f"Searched {goal} (no matches under current filters)"
    if action == "consult":
        topic = (
            plan.assistant_action.topic
            if plan and plan.assistant_action and plan.assistant_action.topic
            else " ".join(message.split())[:70]
        )
        return f"Discussed advice: {topic}"
    if action == "basket":
        items = commerce.get("basket_items") or []
        if items:
            first = items[0].get("title", "item")[:45]
            source = commerce.get("basket_source", "cart")
            return f"Updated {source}: {first}"
    if action == "compare":
        products = commerce.get("products") or []
        if products:
            return f"Compared {len(products)} options"
    if commerce.get("dialogue_act") == "reaction" and active and active.feedback:
        fb = active.feedback[-1]
        return f"Shopper {fb.sentiment}d option in {active.query or 'current results'}"
    if commerce.get("outfit"):
        outfit = commerce["outfit"]
        return f"Built outfit (${outfit.get('total', '?')} total)"
    return ""


def build_rolling_summary(state) -> str:
    """Render a compact, factual rolling summary for conversations.summary storage."""
    brief = state.session_brief
    parts = []
    if brief.occasion:
        parts.append(f"Occasion: {brief.occasion}")
    if brief.recipient_context:
        parts.append(f"Recipient: {brief.recipient_context}")
    if brief.style_vibe:
        parts.append("Style vibe: " + ", ".join(brief.style_vibe))
    if brief.soft_dislikes:
        parts.append("Prefers to avoid: " + ", ".join(brief.soft_dislikes))
    if brief.session_budget:
        parts.append(f"Session budget: {brief.session_budget}")
    if brief.notes:
        parts.append("Context notes: " + "; ".join(brief.notes[-3:]))
    # Only include older digests beyond the 3 most recent turns to avoid duplicating recent_dialogue.
    if len(brief.history_digest) > 3:
        parts.append("Earlier steps: " + "; ".join(brief.history_digest[:-3][-6:]))
    elif brief.history_digest and not parts:
        parts.append("Recent steps: " + "; ".join(brief.history_digest[-4:]))
    summary = " | ".join(parts)
    return summary[:1500]


def describe_task_preferences(task, state=None, defaults=None) -> str:
    """Friendly, plain-English summary of current shopping requirements (never raw JSON)."""
    if not task:
        return "You don't have an active search yet. Tell me what you're looking for and I'll keep track of your preferences."
    bits = []
    f = task.filters
    if f.brand:
        bits.append(f"brand {f.brand}")
    if f.min_price is not None and f.max_price is not None:
        bits.append(f"between ${f.min_price:.2f} and ${f.max_price:.2f}")
    elif f.max_price is not None:
        bits.append(f"up to ${f.max_price:.2f}")
    elif f.min_price is not None:
        bits.append(f"from ${f.min_price:.2f}")
    if f.spf is not None:
        bits.append(f"SPF {f.spf}")
    if f.min_rating is not None:
        bits.append(f"rated {f.min_rating:g}+ stars")
    if f.min_rating_count is not None:
        bits.append(f"at least {f.min_rating_count:,} ratings")
    if f.audience:
        bits.append(f"for {f.audience}")
    if f.demo_in_stock:
        bits.append("in demo stock")
    for key, val in f.attributes.items():
        if key == "fragrance_free":
            bits.append("fragrance-free" if val else "with fragrance")
        elif key == "department":
            label = {"mens": "men's", "womens": "women's", "boys": "boys'", "girls": "girls'"}.get(
                str(val), str(val)
            )
            bits.append(f"{label} section")
        elif key == "color":
            bits.append(f"in {val}")
        else:
            bits.append(f"{key.replace('_', ' ')}: {val}")
    for group in f.listing_terms:
        bits.append("with " + " or ".join(group))
    for term in f.excluded_terms:
        bits.append(f"without {term}")
    if f.exclude_brands:
        bits.append("excluding brands " + ", ".join(f.exclude_brands[:4]))

    goal = task.query or "your search"
    lines = []
    if bits:
        lines.append(f"Right now I'm looking for {goal} with " + ", ".join(bits) + ".")
    else:
        lines.append(f"Right now I'm looking for {goal} with no hard filters set.")
    if task.need:
        lines.append(f"Notes and concerns I'm keeping in mind: {task.need}.")
    if task.recipient:
        lines.append(f"Shopping for: {task.recipient}.")
    if state and not state.session_brief.is_empty():
        brief = state.session_brief
        ctx = []
        if brief.occasion:
            ctx.append(f"occasion ({brief.occasion})")
        if brief.style_vibe:
            ctx.append("vibe (" + ", ".join(brief.style_vibe[:3]) + ")")
        if ctx:
            lines.append("Session context: " + ", ".join(ctx) + ".")
    if defaults:
        lines.append("Saved account defaults: " + describe_profile(defaults) + ".")
    return " ".join(lines)


def unified_memory_summary(state, defaults, memory, recent_titles=()):
    """Combine saved profile defaults, session context, and cross-chat memory in one clear reply."""
    lines = []
    if defaults:
        lines.append("Your saved shopping defaults are " + describe_profile(defaults) + ".")
    else:
        lines.append("You have no saved shopping defaults yet.")

    brief = state.session_brief if state else None
    if brief and not brief.is_empty():
        parts = []
        if brief.occasion:
            parts.append(f"occasion: {brief.occasion}")
        if brief.recipient_context:
            parts.append(f"shopping for: {brief.recipient_context}")
        if brief.style_vibe:
            parts.append("style: " + ", ".join(brief.style_vibe[:4]))
        if brief.soft_dislikes:
            parts.append("avoiding: " + ", ".join(brief.soft_dislikes[:4]))
        if brief.session_budget:
            parts.append(f"budget: {brief.session_budget}")
        if parts:
            lines.append("In this chat I'm also keeping in mind: " + "; ".join(parts) + ".")

    if memory:
        if recent_titles:
            lines.append(
                "Shopping memory is on. Recent choices in this section: "
                + "; ".join(recent_titles[:5])
                + "."
            )
        else:
            lines.append("Shopping memory is on, with no recent saved choices in this section yet.")
    else:
        lines.append(
            "Cross-chat shopping memory is currently off (say “turn on shopping memory” anytime to learn from your likes and saves)."
        )
    return "\n".join(lines)
