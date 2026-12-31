"""Resolve deterministic commands and accepted offers before calling the planner."""

import re
from dataclasses import dataclass

from app.commerce_brief import browse_plan, literal_brief
from app.commerce_dialogue import prepare_dialogue
from app.commerce_followups import accepted_consult, advice_question, scent_preference
from app.commerce_goals import DROP_MOISTURIZING, TOP_RATED_CLOTHING
from app.commerce_intent_rules import filter_edit_plan, fresh_search_request
from app.commerce_literal_search import focused_catalog_request
from app.commerce_models import (
    AssistantAction,
    Change,
    IntentPlan,
    ShoppingState,
)
from app.commerce_shared_refinement import scoped_attributes, shared_refinement_plan
from app.commerce_text import (
    CLOTHING_COLOR,
    normalized,
    unseen_products_requested,
)
from app.shopper_language import browse_words, catalog_plan, fix_spellings
from app.shopping_context import resolve_request
from app.shopping_requests import Request


@dataclass(frozen=True)
class PreparedTurn:
    state: ShoppingState
    dialogue: list
    message: str
    original_message: str | None
    command: tuple | None
    direct_reply: dict | None
    resolved: Request | None
    plan: IntentPlan | None
    restart: bool
    unseen: bool
    unseen_stock: bool


def prepare_turn(
    record,
    state,
    dialogue,
    message,
    *,
    original_message,
    validated_plan,
    service_turn,
    fast_path,
    verified_brand=None,
):
    """Preserve the original utterance for storage when a command expands into a search."""
    command = direct_reply = resolved = None
    if state.storefront_id and not (validated_plan or service_turn):
        # Treat the discourse marker separately from a negated reset.
        clean = re.sub(
            r"^\s*never\s*mind[.,!\s]+(?=(?:please )?(?:start over|reset|new search)\b)",
            "",
            message,
            flags=re.I,
        )
        if clean != message:
            original_message = original_message or message
            message = clean
    # Reset before resolving references, defaults or refinements against an old task.
    restart = (
        fresh_search_request(message)
        if state.storefront_id and not (validated_plan or service_turn)
        else None
    )
    if restart:
        original_message = original_message or message
        message = restart
        state = ShoppingState(storefront_id=state.storefront_id, turns=state.turns)
        dialogue = []
    if state.storefront_id and not (validated_plan or service_turn):
        bare_span = re.fullmatch(
            r"(\d{1,7}(?:\.\d{1,2})?)\s*[-–—]\s*(\d{1,7}(?:\.\d{1,2})?)[?.!]?", message.strip()
        )
        if bare_span and state.pending_kind == "budget_conflict":
            original_message = original_message or message
            message = f"${bare_span[1]} to ${bare_span[2]}"
        active = state.active()
        if (
            active
            and not state.browsing_paused
            and len(state.displayed_task_ids) <= 1
            and (
                drop := re.fullmatch(
                    rf"(?:(?:actually|please)[, ]+)?(?:skip|remove|drop|forget|clear) (?:the )?({CLOTHING_COLOR})(?: colou?r)?"
                    r"(?:[.,! ]+(?:but )?keep (?:the |my |that |same )?(?:same )?(?:budget|price limit)(?: though)?)?",
                    normalized(message).strip(" .!?"),
                )
            )
            and (
                normalized(str(active.filters.attributes.get("color", ""))) == drop[1]
                or (
                    "color" not in active.filters.attributes
                    and re.findall(rf"\b(?:{CLOTHING_COLOR})\b", normalized(active.query))
                    == [drop[1]]
                )
            )
        ):
            original_message = original_message or message
            message = "remove color"
        if accepted_offer := accepted_consult(state, dialogue, message):
            original_message = original_message or message
            message, validated_plan = accepted_offer
        elif (direct_reply := scent_preference(state, dialogue, message)) or advice_question(
            state, message
        ):
            validated_plan = IntentPlan(
                intent="consult", scope="shopping", evidence=message, recommendation_requested=False
            )
        else:
            command, direct_reply, validated_plan = prepare_dialogue(state, message, record)
        if not (direct_reply or validated_plan) and re.fullmatch(
            r"(?:what(?:['’]s| is| do i have) (?:in|inside)|(?:can you |please )?show me(?: what(?:['’]s| is) in)?)"
            r" (?:my|the) (?:shopping )?(?:bag|cart|basket)(?: (?:right )?now)?",
            normalized(message).strip(" .?!"),
        ):
            validated_plan = IntentPlan(
                intent="cart_action",
                scope="shopping",
                evidence=message.strip(),
                assistant_action=AssistantAction(kind="view_cart"),
                recommendation_requested=False,
            )
        if not (direct_reply or validated_plan) and fast_path:
            corrected = browse_words(state.storefront_id, message)
            validated_plan = (
                catalog_plan(state, corrected, verified_brand=verified_brand)
                or browse_plan(state, corrected)
                or literal_brief(state, corrected)
            )
            if validated_plan and corrected != message:
                original_message = original_message or message
                message = corrected
            elif not validated_plan:
                spelled = fix_spellings(state.storefront_id, message)
                if spelled != message:
                    original_message = original_message or message
                    message = spelled
                validated_plan = literal_brief(state, message)
        if not direct_reply and not accepted_offer and scoped_attributes(state, message):
            validated_plan = shared_refinement_plan(state, message)
        elif (
            not direct_reply
            and not validated_plan
            and (
                not state.browsing_paused
                or re.search(
                    r"\b(?:show|find|give|want|need|looking for|recommend|browse|search|do you have)\b",
                    message,
                    re.I,
                )
            )
        ):
            resolved = resolve_request(state, message)
            if resolved:
                validated_plan = resolved.plan(state, message)

    if state.active() and not (validated_plan or direct_reply or service_turn):
        pairing = state.active().sources.pop("pairing_offer", None)
        if (
            pairing
            and dialogue
            and dialogue[-1]["content"] == state.pending_question
            and re.fullmatch(r"\s*(?:yes(?: please)?|sure|okay|ok|go ahead)[!.\s]*", message, re.I)
        ):
            original_message = message
            message = "Show me " + pairing["value"]
            goal = re.sub(r"^an?\s+", "", pairing["value"], flags=re.I)
            validated_plan = IntentPlan(
                intent="new_task",
                scope="shopping",
                evidence=message,
                recommendation_requested=True,
                changes=[Change(field="query", value=goal, evidence=goal)],
            )
            resolved = None
    if state.active() and not (validated_plan or direct_reply or service_turn):
        short = normalized(message).strip(" .!?")
        if (
            state.pending_kind == "unsupported"
            and re.fullmatch(
                r"(?:yes(?:[, ]+(?:please|continue|proceed|go ahead|without (?:that|those|it|them)))?"
                r"|yeah|yep|sure(?: thing)?|okay|ok|go ahead|continue|proceed"
                r"|(?:proceed|continue) without (?:that|those|it|them)(?: requirements?)?"
                r"|(?:skip|drop) (?:that|those)(?: requirements?)?"
                r"|no(?:[, ]+thanks)?|nope|never ?mind|cancel|forget it|don['’]t continue|do not continue)",
                short,
            )
        ) or (
            state.pending_kind == "review_count"
            and re.fullmatch(
                r"(?:yes(?:[, ]+(?:please|use ratings(?: instead)?|go ahead|do that))?"
                r"|yeah|yep|sure(?: thing)?|okay|ok|go ahead|use ratings(?: instead)?"
                r"|that works|sounds good|do that"
                r"|no(?:[, ]+thanks)?|nope|never ?mind|cancel|forget it|skip it)",
                short,
            )
        ):
            validated_plan = IntentPlan(
                intent="refine",
                scope="shopping",
                evidence=message,
                recommendation_requested=True,
            )
            resolved = None
        elif state.pending_kind == "preference_detail" and re.fullmatch(
            r"(?:(?:please )?(?:avoid |no |without )?(?:added )?fragrance|fragrance[ -]free)",
            short,
        ):
            if not re.search(r"fragrance[ -]free", short):
                original_message = original_message or message
                message = "fragrance-free"
            validated_plan = IntentPlan(
                intent="refine",
                scope="shopping",
                evidence=message,
                recommendation_requested=True,
                changes=[
                    Change(
                        field="attribute.fragrance_free",
                        value=True,
                        evidence="fragrance-free"
                        if not re.search(r"fragrance[ -]free", short)
                        else message,
                    )
                ],
            )
            resolved = None
    accepted = re.fullmatch(
        r"\s*(?:yes(?:[, ]+please)?|sure|okay|ok|go ahead)[.!?\s]*", message, re.I
    )
    offer = dialogue[-1].get("offered_filter_removal") if dialogue else None
    if (
        offer
        and not validated_plan
        and state.active()
        and offer["task_id"] == state.active_task_id
        and accepted
    ):
        edit = f"For task {state.active_task_id}, remove {offer['field']}"
        if validated_plan := filter_edit_plan(edit):
            original_message = original_message or message
            message = edit
    if (
        state.storefront_id == "clothing"
        and state.active()
        and dialogue
        and dialogue[-1]["content"].rstrip().endswith(DROP_MOISTURIZING)
        and accepted
    ):
        benefit = next(
            (
                need.value
                for need in state.active().needs
                if re.fullmatch(r"moisturi[sz]ing(?: benefits?)?", need.value, re.I)
            ),
            None,
        )
        if benefit:
            original_message = original_message or message
            message = f"Remove the concern about {benefit}"
            validated_plan = IntentPlan(
                intent="refine",
                evidence=message,
                recommendation_requested=True,
                changes=[Change(field="need", value=None, evidence=message)],
            )
    unseen = bool(state.storefront_id and unseen_products_requested(message))
    unseen_stock = unseen and bool(re.search(r"\bfresh stocks?\b", message, re.I))
    if (
        state.storefront_id == "clothing"
        and len(dialogue) >= 2
        and dialogue[-1].get("action") == "handoff"
        and re.match(r"\s*(?:no|instead|what about)\b", message, re.I)
        and re.search(r"\b(?:in|from) (?:the )?clothing\b", message, re.I)
        and (
            benefit := re.search(
                r"\bmoisturi[sz]ing(?: benefits?)?\b", dialogue[-2]["content"], re.I
            )
        )
    ):
        original_message = original_message or message
        message = "Show me new clothing options with " + benefit.group()
        validated_plan = IntentPlan(
            intent="new_task",
            scope="shopping",
            evidence=message,
            recommendation_requested=True,
            changes=[
                Change(field="query", value="clothing", evidence="clothing"),
                Change(field="need", value=benefit.group(), evidence=benefit.group()),
            ],
        )
    if state.storefront_id == "clothing" and re.fullmatch(
        r"\s*(?:(?:leave it|never mind)[.!?,\s]+)?(?:just )?"
        r"(?:show|give)(?: me)? the best (?:things|items|products|options)"
        r"(?: you (?:do )?have)? in (?:the|your) store[.!?\s]*",
        message,
        re.I,
    ):
        original_message = original_message or message
        message = TOP_RATED_CLOTHING
        validated_plan = IntentPlan(
            intent="new_task",
            scope="shopping",
            evidence=message,
            recommendation_requested=True,
            changes=[Change(field="query", value="clothing", evidence="clothing")],
        )
    if not validated_plan and (focused := focused_catalog_request(state, message)):
        original_message = original_message or message
        message = focused
    return PreparedTurn(
        state=state,
        dialogue=dialogue,
        message=message,
        original_message=original_message,
        command=command,
        direct_reply=direct_reply,
        resolved=resolved,
        plan=validated_plan,
        restart=bool(restart),
        unseen=unseen,
        unseen_stock=unseen_stock,
    )
