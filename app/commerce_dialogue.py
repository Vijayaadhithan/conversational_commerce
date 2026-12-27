"""Handle the conversational subject before applying shopping-state changes."""

import re

from app.commerce_errors import IntentError
from app.commerce_feedback import (
    PINNED_PRODUCTS,
    focus_products,
    products_by_id,
    record_feedback,
    resolved_products,
)
from app.commerce_models import Change, Concern, IntentPlan
from app.commerce_preferences import SKIN_PROFILE
from app.commerce_recipients import recipient_evidence
from app.commerce_text import (
    CLOTHING_COLOR,
    evidence_ok,
    garment_mismatch,
    normalized,
    product_mentions,
    task_matches,
)
from app.listing_constraints import already_applied
from app.sales_advice import PAIRINGS
from app.shopper_profile import profile_command, profile_reply

REPLIES = {
    "check_in": (
        "Hey! I’m doing well, thanks for asking. How are you?",
        "I’m doing well. How’s your day going?",
    ),
    "social": ("Hi! What’s on your mind?", "I’m here. What would you like to talk about?"),
    "thanks": ("You’re welcome!", "Anytime!"),
    "appreciation": (
        "That’s kind of you to say! I’m glad we’re chatting.",
        "Thanks for the kind words!",
    ),
    "frustration": (
        "I’m sorry I frustrated you. What did I get wrong?",
        "I’m listening. What would you like me to do differently?",
    ),
    "pause": (
        "Of course. I’ll pause the suggestions. What’s on your mind?",
        "We can just chat. I’ll wait for you to ask before showing anything else.",
    ),
    "leave_topic": (
        "Let’s leave that search there. What’s on your mind?",
        "We can move on. I’ve put that search aside.",
    ),
    "audience_question": (
        "Sorry, I showed a department you didn’t ask for. Who are you shopping for?",
        "I’ll leave the department open until you tell me who it’s for.",
    ),
    "photo_problem": (
        "Sorry the photos aren’t showing.",
        "I understand you mean the photos on the last results.",
    ),
    "paused": (
        "I’ve kept the suggestions paused. Would you like to resume shopping?",
        "I’ll wait until you ask me to show something.",
    ),
}
PAUSE = re.compile(
    r"\b(?:(?:stop|quit|pause|don.t|do not|no more) (?:the |keep (?:on )?)?(?:show(?:ing)?|recommend(?:ing)?|suggest(?:ing)?|shopping|browsing|products|suggestions|recommendations)|(?:just|only|simply) (?:want to )?(?:simply )?(?:chat|talk))\b"
)
LEAVE = re.compile(
    r"\b(?:come out of (?:that|it|this)|move on from|drop (?:that|this|the) (?:topic|search|occasion)|change (?:the )?(?:subject|topic)|stop (?:talking about|clinging to)|forget (?:about )?(?:that|this) (?:search|topic))\b"
)
META = re.compile(
    r"\b(?:i (?:already )?(?:said|told you) (?:just |only )?(?:my|what i) need|why (?:are |do |did |would )?you|do you (?:guess|assume)|keep in mind|remember (?:that|me)|i (?:hate|love) you|i (?:already )?(?:told|asked) you|you (?:keep|still)|stop showing)\b",
    re.I,
)
REQUEST = re.compile(
    r"\b(?:show|find|give|recommend|suggest|search|browse|resume|continue|do you have|looking for|i (?:need|want)|more options|cheaper|instead)\b"
)
PHOTO = re.compile(r"\b(?:photos?|pictures?|images?|thumbnails?|pics?)\b")
MISSING = re.compile(
    r"\b(?:no|missing|blank|broken|fail\w*|unavailable|where|why|can.t|cannot|won.t|not|don.t|aren.t|isn.t|without|nothing)\b"
)


def classify(state, message):
    text = normalized(message).strip(" ?!.,…")
    greeting = re.sub(
        r"^(?:hi|hey|hello|good morning|good afternoon|good evening)\b[,!.\s]*(?:(?:dude|there|buddy|man|friend|bro|mate)\b[,!.\s]*)?",
        "",
        text,
    ).strip()
    if not greeting and text:
        return "social"
    if re.fullmatch(
        r"(?:how (?:are|r) (?:you|u)(?: doing)?|how.s (?:it going|your day)|what.s up)(?: today| buddy| dude)?",
        greeting,
    ):
        return "check_in"
    if LEAVE.search(text) and not re.search(
        r"\b(?:show me|find me|instead show|now i want)\b", text
    ):
        return "leave_topic"
    if re.fullmatch(
        r"(?:(?:no thanks|thanks)[, ]+)?(?:i(?:'m|’m| am) )?(?:only|just) (?:looking|browsing)(?: around)?(?: for now)?(?:,? thanks)?|i(?:'ll|’ll| will) think (?:about it|it over)",
        greeting,
    ):
        return "pause"
    if PAUSE.search(text) and not re.search(r"\b(?:instead|but|and show|find me)\b", text):
        return "pause"
    if (
        PHOTO.search(text)
        and MISSING.search(text)
        and not re.search(r"\b(?:find|show|only|exclude)\b.*\b(?:with|without)\b", text)
    ):
        return "photo_problem"
    if (
        state.last_dialogue_act == "photo_problem"
        and not REQUEST.search(text)
        and re.match(r"(?:i mean|the (?:last|recent)|all of|those|the ones)", text)
    ):
        return "photo_problem"
    if (
        re.search(r"\b(?:why|guess|assume|assumed|assumption)\b", text)
        and re.search(r"\b(?:gender|girls?|boys?|women|men|ladies|female|male)\b", text)
        and re.search(r"\b(?:showing|showed|guess|assume|assumed|assumption)\b", text)
        and not re.search(r"\b(?:instead|show me|find me)\b", text)
    ):
        return "audience_question"
    if re.fullmatch(
        r"(?:i (?:really )?)?(?:love|like|appreciate|adore) you(?:[, ]+(?:man|buddy|too|so much))?|you.re (?:great|awesome|the best)",
        text,
    ):
        return "appreciation"
    if re.fullmatch(
        r"(?:i (?:really )?)?(?:(?:hate|dislike|can.t stand) you|(?:am |m )?(?:angry|frustrated|upset) with you|you(?:.re| are) (?:annoying|useless|terrible)|you (?:don.t|do not|never) (?:understand|listen)(?: to me| me)?)(?:[, ]+(?:man|buddy|so much))?",
        text,
    ):
        return "frustration"
    if re.fullmatch(
        r"(?:hi|hello|hey|good (?:morning|evening|afternoon))(?: there| buddy| friend)?|how are you",
        text,
    ):
        return "social"
    if re.fullmatch(r"(?:thank you|thanks)(?: so much| buddy| a lot)?", text):
        return "thanks"
    return None


def clean_concerns(state):
    """Remove old conversational sentences that were accidentally saved as requirements."""
    for task in [*state.tasks, *state.archived_tasks]:
        if not task.need or not (META.search(task.need) or LEAVE.search(normalized(task.need))):
            continue
        needs = task.needs or [
            Concern(value=phrase.strip(), evidence=phrase)
            for phrase in task.need.split(";")
            if phrase.strip()
        ]
        task.needs = [
            n for n in needs if not META.search(n.value) and not LEAVE.search(normalized(n.value))
        ]
        task.need = "; ".join(n.value for n in task.needs)
        task.sources.pop("retrieval_interpretation", None)
        task.sources.pop("need", None)
        if task.needs:
            task.sources["need"] = {
                "value": task.need,
                "items": [n.model_dump() for n in task.needs],
            }


def dialogue_turn(state, act, *, profile=None, command=None, failed=()):
    task = state.active()
    repeat = state.last_dialogue_act == act
    reply = profile_reply(command, profile) if command else REPLIES[act][int(repeat)]
    if act == "frustration" and task and task.shown:
        if task.filters.excluded_terms:
            reply = (
                "I’ll keep excluding "
                + ", ".join(task.filters.excluded_terms)
                + ". What else should I change?"
            )
        elif task.filters.max_price is not None:
            reply = f"I’ll keep your ${task.filters.max_price:.2f} limit. What did I miss about the {task.query}?"
        else:
            reply = f"Let’s fix that. What did I miss about the {task.query}?"
    if act == "audience_question" and state.pending_kind == "recipient":
        reply = "I won’t assume your gender. Which styles would you like me to look for?"
    if act == "photo_problem":
        rows = task.shown if task else []
        linked = sum(bool(row.get("image_urls")) for row in rows)
        if rows and not linked:
            reply += (
                " Those listings don’t include photos. I can still help with the listed details."
            )
        elif rows:
            count = sum(row["product_id"] in failed for row in rows)
            if count:
                reply += f" Your browser reported {count} failed photo loads."
            reply += f" {linked} of {len(rows)} listings have photo links. Try reopening a listing or refreshing the page."
        else:
            reply += " Which results are you looking at?"
    if act in {"pause", "leave_topic"}:
        state.browsing_paused = True
        state.pending_request = state.pending_shared_refinement = None
        state.pending_kind = state.pending_question = ""
        if act == "leave_topic":
            state.active_task_id = None
            state.displayed_task_ids = []
    state.last_dialogue_act = act
    state.turns += 1
    return {
        "action": "smalltalk"
        if act in {"check_in", "social", "thanks", "appreciation", "frustration", "pause", "paused"}
        else "answer",
        "reply": reply,
        "products": [],
        "search": None,
        "dialogue_act": act,
        **({"shopping_reset": True} if act == "leave_topic" else {}),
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
        and REQUEST.search(text)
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
    if state.storefront_id != "clothing":
        return None
    recipient = recipient_evidence(message)
    if (
        (state.last_dialogue_act == "audience_question" or state.pending_kind == "recipient")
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
        r"(?:remind me )?(?:what (?:budget|colou?r|size|material|filters|requirements|preferences)(?: and (?:budget|colou?r|size|material))? did i (?:ask for|set|mention)|what (?:was|is|were|are) my (?:budget|filters|preferences|requirements)|what did i ask for)(?: again| earlier)?",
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
        for key, value in filters.attributes.items():
            if key == "fragrance_free":
                details.append("labelled fragrance-free" if value else "listed with fragrance")
            elif key == "color":
                details.append(f"in {value}")
            else:
                details.append(f"{key.replace('_', ' ')} {value}")
        details.extend("with " + " or ".join(group) for group in filters.listing_terms)
        details.extend("without " + word for word in filters.excluded_terms)
        details.extend(x for x in (filters.brand, task.need, task.recipient) if x)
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


def prepare_dialogue(state, message, record):
    context = record.get("result_context")
    defaults = record.get("defaults", {})
    command = profile_command(message) if "defaults" in record else None
    act = "profile" if command else classify(state, message)
    if act:
        direct_reply = dialogue_turn(
            state,
            act,
            profile=defaults,
            command=command,
            failed=context.failed_images if context else (),
        )
        if act == "pause" and re.search(r"\b(?:looking|browsing|think)\b", message, re.I):
            direct_reply["reply"] = (
                "Of course. Take your time. I’m here if you’d like to compare anything."
            )
    else:
        direct_reply = recall_search(state, message) or product_reaction(
            state, message, context.viewed if context else None
        )
    if direct_reply:
        validated_plan = IntentPlan(
            intent=direct_reply["action"],
            scope="shopping",
            evidence=message[:500],
            recommendation_requested=False,
        )
    else:
        validated_plan = guided_plan(state, message, defaults=defaults)
        if (
            validated_plan
            and validated_plan.requested_storefront == "beauty"
            and state.storefront_id == "beauty"
            and state.active()
            and state.active().filters.family != "skin_care"
        ):
            state.active_task_id = None
            state.displayed_task_ids = []

    return command, direct_reply, validated_plan


def dialogue_decision(state, plan, message):
    """A planner may suggest a reply, but may not persist a complaint as a need."""
    if (
        plan.intent == "smalltalk"
        and plan.scope == "smalltalk"
        and not plan.dialogue_act
        and not (plan.changes or plan.requests or plan.feedback or plan.recommendation_requested)
    ):
        return "social"
    if (
        plan.dialogue_act
        and evidence_ok(plan.evidence, message)
        and not plan.requests
        and not plan.changes
        and not plan.recommendation_requested
        and not plan.feedback
        and plan.intent in {"smalltalk", "clarify", "answer"}
        and plan.scope not in {"off_topic", "unclear"}
    ):
        return plan.dialogue_act
    if (
        state.browsing_paused
        and plan.intent
        in {"search", "refine", "more", "new_task", "similar", "feedback", "clarify"}
        and not (
            REQUEST.search(normalized(message))
            or product_mentions(message)
            or plan.intent in {"more", "similar"}
        )
    ):
        return "paused"
    for changes in [plan.changes, *(r.changes for r in plan.requests)]:
        if any(
            c.field in {"need", "query", "recipient"}
            and isinstance(c.value, str)
            and (
                META.search(c.value)
                or re.search(r"\bi (?:said|asked|mean|meant|just wanted)\b", c.value, re.I)
            )
            for c in changes
        ):
            raise IntentError("Conversation about the assistant is not a product requirement")
    return None
