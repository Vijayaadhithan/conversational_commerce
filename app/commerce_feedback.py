"""Resolve displayed references and retain literal, task-scoped product feedback."""

import re

from app.commerce_discovery import question
from app.commerce_errors import IntentError
from app.commerce_models import ProductFeedback
from app.commerce_text import (
    ORDINAL_POSITION,
    REFERENCE_LABEL,
    evidence_ok,
    normalized,
    reference_positions,
    referenced_product_ids,
)

ABOUT_PRODUCT = re.compile(
    r"^\s*about\s+(.+?):\s*((?:how|why|what|which|is|are|can|could|do|does|would|tell|explain)\b.*)$",
    re.I | re.S,
)
PINNED_PRODUCTS = re.compile(
    r"\s+\(referring to amazon:[a-z0-9]{10}(?: and amazon:[a-z0-9]{10})* in task [1-9]\d{0,2}\)\s*$",
    re.I,
)


def recover_reaction(state, plan, message):
    """Recover explicit result criticism when the planner labels it a preference.

    A complaint is reaction evidence, never a positive product requirement.
    Questions, mixed reactions and new product requests retain normal validation.
    """
    task = state.active()
    if not task or not task.shown or plan.intent not in {"refine", "feedback", "more", "clarify"}:
        return
    criticism = re.fullmatch(
        r"\s*(?:(?:these|those|they|the (?:options|products|results|list))\s+"
        r"(?:(?:look|feel|seem|are)\s+)?)?too\s+[^?;.!]+[.!\s]*",
        message,
        re.I,
    )
    if criticism and not re.search(r"\b(?:but|except|not|don['’]?t|do not)\b", message, re.I):
        if plan.feedback is None:
            plan.feedback = "dislike"
        if plan.feedback == "dislike":
            rejected_phrase = re.search(r"\btoo\s+.+", message, re.I).group()
            # Only the criticized phrase is removed. Independently stated needs
            # still pass through the ordinary evidence and polarity validators.
            plan.changes = [
                change
                for change in plan.changes
                if not (
                    change.field == "need"
                    and isinstance(change.value, str)
                    and evidence_ok(change.value, rejected_phrase)
                )
            ]


def _displayed_cards(task):
    return {
        row["product_id"]: row
        for row in [*task.recently_shown, *task.shown]
        if row.get("product_id")
    }


def products_by_id(task, ids):
    cards = _displayed_cards(task)
    return (
        [cards[product_id] for product_id in ids]
        if all(product_id in cards for product_id in ids)
        else []
    )


def named_product_ids(task, message):
    """Match complete displayed titles, ignoring case and punctuation."""
    about = ABOUT_PRODUCT.match(message)
    text = about[1] if about else message
    words = " " + " ".join(re.findall(r"\w+", normalized(text))) + " "
    matches = {}
    for key, row in _displayed_cards(task).items():
        title = re.findall(r"\w+", normalized(row.get("title") or ""))
        name = " " + " ".join(title) + " "
        if (about and title and name == words) or (not about and len(title) > 1 and name in words):
            matches[key] = name
    return [
        key
        for key, name in matches.items()
        if not any(name != other and name in other for other in matches.values())
    ]


def asks_what_is_better(message):
    """A comparative question about one product can ask for its strengths."""
    text = PINNED_PRODUCTS.sub("", message)
    about = ABOUT_PRODUCT.match(text)
    text = about[2] if about else text
    return bool(
        re.match(r"\s*(?:how|why|what|is|would|does|explain)\b", text, re.I)
        and re.search(r"\b(?:better|advantages?|stand(?:s)? out)\b", text, re.I)
        and not re.search(r"\b(?:than|versus|vs|compared (?:with|to)|instead of)\b", text, re.I)
    )


def has_product_reference(message, task=None):
    return bool(
        ABOUT_PRODUCT.match(message)
        or (task is not None and named_product_ids(task, message))
        or re.search(
            rf"\b(?:it|its|this|that|one|last|{'|'.join(ORDINAL_POSITION)})\b"
            rf"|\b{REFERENCE_LABEL}\s*#?\s*\d+\b|#\d+|\bamazon:|\b\d+(?:st|nd|rd|th)\b",
            message,
            re.I,
        )
    )


def focus_products(task, products):
    task.focused_product_ids = [row["product_id"] for row in products]
    if len(products) != 1 or products[0]["product_id"] not in task.comparison_ids:
        task.comparison_ids = []
    task.focused_positions = [
        i for i, row in enumerate(task.shown, 1) if row["product_id"] in task.focused_product_ids
    ]


def resolved_products(task, message):
    literal_ids = referenced_product_ids(message)
    if literal_ids:
        return products_by_id(task, literal_ids)
    names = named_product_ids(task, message)
    if names or ABOUT_PRODUCT.match(message):
        # Identical titles on two distinct catalog items need an explicit choice.
        return products_by_id(task, names) if len(names) == 1 else []
    positions = reference_positions(message, len(task.shown))
    if positions:
        return (
            [task.shown[i - 1] for i in positions]
            if all(1 <= i <= len(task.shown) for i in positions)
            else []
        )
    if re.search(rf"\b{REFERENCE_LABEL}\s*#?\s*\d+\b|\bamazon:", message, re.I):
        return []
    if re.search(
        r"\b(?:these|those|all (?:of )?them|the (?:list|results|options|selection))\b",
        message,
        re.I,
    ):
        return task.shown
    if re.search(r"\b(?:it|its|this|that|same|one)\b", message, re.I):
        focused = products_by_id(task, task.focused_product_ids) or [
            task.shown[i - 1] for i in task.focused_positions if 1 <= i <= len(task.shown)
        ]
        if len(focused) == 1:
            return focused
    return task.shown if len(task.shown) == 1 and "amazon:" not in message.casefold() else []


def rejected_ids(task):
    latest = {}
    for feedback in task.feedback:
        latest.update(dict.fromkeys(feedback.product_ids, feedback.sentiment))
    return [key for key, value in latest.items() if value == "dislike"]


def record_feedback(state, plan, message, old_pending=""):
    if not plan.feedback and plan.intent != "feedback":
        return None
    task = state.active()
    if not plan.feedback or not evidence_ok(plan.evidence, message):
        raise IntentError(
            "Product feedback needs a supported sentiment and current-message evidence"
        )
    # The planner classifies sentiment semantically. These text checks reject
    # explicit contradictions, rather than limiting reactions to a phrase list.
    negative = re.search(
        r"\b(?:dislike|hate|reject|not (?:for me|my style)|too \w+)\b|don.t (?:like|want)|do not (?:like|want)",
        message,
        re.I,
    )
    positive = re.search(
        r"\b(?:like|love|prefer)\b",
        message[: negative.start()] + message[negative.end() :] if negative else message,
        re.I,
    )
    if (
        (negative and positive)
        or re.search(
            r"\bnot too\b|don.t (?:dislike|hate|reject)|do not (?:dislike|hate|reject)",
            message,
            re.I,
        )
        or (plan.feedback == "dislike" and positive and not negative)
    ) or (plan.feedback == "like" and negative):
        raise IntentError("Feedback sentiment is ambiguous; clarify without changing preferences")
    products = resolved_products(task, message)
    if (
        not products
        and old_pending == "feedback"
        and task.feedback
        and not has_product_reference(message, task)
        and not re.search(r"\d", message)
    ):
        # A literal reason answering our feedback question belongs to that
        # reaction's products, not whichever product the model guesses.
        previous = task.feedback[-1].product_ids
        products = products_by_id(task, previous)
    if not products and not has_product_reference(message, task) and not re.search(r"\d", message):
        # A bare reaction ('meh', 'too flashy') concerns the current selection.
        # Explicit singular/invalid references still require resolution above.
        products = task.shown
    if not products:
        return question(state, "Which displayed option do you mean?", "reference")
    reaction_scope = (
        message[: negative.start()] + message[negative.end() :] if negative else message
    )
    if len(products) > 1 and re.search(
        r"\b(?:but|except|over|rather than)\b", reaction_scope, re.I
    ):
        return question(state, "Which single option should I save that reaction for?", "reference")
    item = ProductFeedback(
        sentiment=plan.feedback,
        evidence=message,
        product_ids=[row["product_id"] for row in products],
    )
    if not task.feedback or task.feedback[-1] != item:
        if len(task.feedback) >= 20:
            return question(
                state,
                "This task has 20 saved reactions. Start over to clear them before saving more.",
                "feedback_limit",
            )
        task.feedback.append(item)
    # Retain bounded identity examples after pagination. These remain user
    # reactions to historical listings, never evidence of product suitability.
    examples = {
        row["product_id"]: row for row in task.sources.get("feedback_examples", {}).get("items", [])
    }
    for row in products:
        examples.pop(row["product_id"], None)
        examples[row["product_id"]] = {
            "product_id": row["product_id"],
            "title": row["title"][:160],
            "sentiment": plan.feedback,
            "evidence": message[:160],
        }
    task.sources["feedback_examples"] = {
        "source": "displayed_product_reactions",
        "items": list(examples.values())[-5:],
    }
    focus_products(task, products)
    if plan.recommendation_requested is not True:
        return question(
            state,
            "I've saved your reaction to those options. What would you like to change?"
            if plan.feedback == "dislike"
            else "I've saved the options you like. Would you like similar options or more details?",
            "feedback",
        )
    return None
