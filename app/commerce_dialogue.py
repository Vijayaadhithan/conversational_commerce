"""Handle the conversational subject before applying shopping-state changes."""

import re

from app.commerce_errors import IntentError
from app.commerce_followups import REQUEST, guided_plan, product_reaction, recall_search
from app.commerce_memory import unified_memory_summary
from app.commerce_models import Concern, IntentPlan
from app.commerce_text import (
    evidence_ok,
    normalized,
    product_mentions,
)
from app.shopper_language import conversation_answer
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
        "Who are you shopping for? I can adjust the results.",
        "Which collection would you like to see?",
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
    r"\b(?:"
    r"(?:stop|quit|pause) (?:the )?(?:shopping|browsing|suggestions|recommendations)"
    r"|no more (?:suggestions|recommendations|shopping|browsing)\b"
    r"|(?:stop|quit|pause|don.t|do not|no more) (?:the |keep (?:on )?)?"
    r"(?:show(?:ing)?|recommend(?:ing)?|suggest(?:ing)?|products)"
    r"(?: (?:me|us|the|any(?:thing|more)?|more|new|other|products?|items?|options?|suggestions?|recommendations?|things?))*"
    r"(?: (?:yet|now|right now|for now|anymore|please|at all|here))?"
    r"(?=$|[.,!?;:]|\s+(?:i (?:just|only|simply)\b|let.s\b|we can\b|what\b))"
    r"|(?:just|only|simply) (?:want to )?(?:simply )?(?:chat|talk))\b"
)
LEAVE = re.compile(
    r"\b(?:come out of (?:that|it|this)|move on from|drop (?:that|this|the) (?:topic|search|occasion)|change (?:the )?(?:subject|topic)|stop (?:talking about|clinging to)|forget (?:about )?(?:that|this) (?:search|topic))\b"
)
META = re.compile(
    r"\b(?:i (?:already )?(?:said|told you) (?:just |only )?(?:my|what i) need|why (?:are |do |did |would )?you|do you (?:guess|assume)|keep in mind|remember (?:that|me)|i (?:hate|love) you|i (?:already )?(?:told|asked) you|you (?:keep|still)|stop showing)\b",
    re.I,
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
        r"\b(?:show me|find me|give me|instead show|recommend|suggest|switch to|browse|"
        r"(?:now )?i (?:want|need|would like)(?: to (?:see|buy|find|look for))?)\b",
        text,
    ):
        return "leave_topic"
    if re.fullmatch(
        r"(?:(?:no thanks|thanks|don['’]?t buy anything|do not buy anything)[,.! ]+)?(?:i(?:'m|’m| am) )?(?:only|just) (?:looking|browsing)(?: around)?(?: for now)?(?:,? thanks)?|i(?:'ll|’ll| will) think (?:about it|it over)",
        greeting,
    ):
        return "pause"
    if (
        PAUSE.search(text)
        and not product_mentions(text)
        and not re.search(r"\b(?:instead|but|and show|find me)\b", text)
    ):
        return "pause"
    if (
        PHOTO.search(text)
        and MISSING.search(text)
        and not re.search(r"\b(?:find|show|only|exclude)\b.*\b(?:with|without)\b", text)
        and not re.search(
            r"\b(?:graphic|print(?:ed)?|plain)\b"
            r"|\b(?:with|without) (?:a |any )?(?:photos?|pictures?|images?|pics?) (?:on|of)\b"
            r"|\b(?:want|need|prefer|like)\b.*\b(?:with|without) (?:a |any )?(?:photos?|pictures?|images?|pics?)\b"
            r"|\bmatch(?:es|ing)? (?:the )?(?:photos?|pictures?|images?|pics?)\b"
            r"|\blook(?:s|ing)? (?:like|different from) (?:the )?(?:photos?|pictures?|images?|pics?)\b",
            text,
        )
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
        and not re.search(
            r"\b(?:instead|show me|find me|give me|i (?:want|need|asked for|meant)|looking for)\b",
            text,
        )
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


def _conversation_fragment(text):
    text = normalized(text).strip(" ?.!")
    if re.fullmatch(
        r"any materials?|(?:explain )?(?:how many|what) .{1,70} (?:do you|you|u) have", text
    ):
        return True
    match = re.fullmatch(r"(?:just )?(?:buying|need) some (?:baby )?(.+?)(?: for me)?", text)
    return bool(match and any(term == match[1] for *_, term in product_mentions(match[1])))


def clean_concerns(state):
    """Remove old conversational sentences that were accidentally saved as requirements."""
    for task in [*state.tasks, *state.archived_tasks]:
        if not task.need or not (
            META.search(task.need)
            or LEAVE.search(normalized(task.need))
            or any(_conversation_fragment(x) for x in task.need.split(";"))
        ):
            continue
        needs = task.needs or [
            Concern(value=phrase.strip(), evidence=phrase)
            for phrase in task.need.split(";")
            if phrase.strip()
        ]
        task.needs = [
            n
            for n in needs
            if not META.search(n.value)
            and not LEAVE.search(normalized(n.value))
            and not _conversation_fragment(n.value)
        ]
        task.need = "; ".join(n.value for n in task.needs)
        task.sources.pop("retrieval_interpretation", None)
        task.sources.pop("need", None)
        if task.needs:
            task.sources["need"] = {
                "value": task.need,
                "items": [n.model_dump() for n in task.needs],
            }


def dialogue_turn(state, act, *, profile=None, command=None, failed=(), memory=None):
    task = state.active()
    repeat = state.last_dialogue_act == act
    if command:
        if command[0] == "read" and (memory is not None or not state.session_brief.is_empty()):
            reply = unified_memory_summary(state, profile, memory)
        else:
            reply = profile_reply(command, profile)
    else:
        reply = REPLIES[act][int(repeat)]
    if act == "social" and not repeat and not command:
        if state.session_brief.occasion:
            reply = f"Hi! Still happy to help you get ready for your {state.session_brief.occasion} — what would you like to look at next?"
        elif task and task.query and not state.browsing_paused:
            reply = f"Hi! I’m here whenever you’re ready to keep looking at {task.query} or try something new."
    if act == "thanks" and not repeat and task and task.query and not state.browsing_paused:
        reply = f"You’re welcome! Let me know if you’d like to compare any of the {task.query} or tweak anything."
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
    if act == "audience_question":
        department = task.filters.attributes.get("department") if task else None
        label = {"mens": "men’s", "womens": "women’s", "girls": "girls’", "boys": "boys’"}.get(
            department
        )
        if state.pending_kind == "recipient":
            reply = "I won’t assume your gender. Which styles would you like me to look for?"
        elif label:
            reply = f"The {label} collection is selected for this search. Who are you shopping for?"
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


def prepare_dialogue(state, message, record):
    # A bare range could be a budget, garment measurement, size or age.
    # Ask without writing either endpoint into the current task unless a price
    # range was just requested.
    span = re.fullmatch(
        r"(\d{1,7}(?:\.\d{1,2})?)\s*[-–—]\s*(\d{1,7}(?:\.\d{1,2})?)[?.!]?", message.strip()
    )
    if span and state.pending_kind == "budget_conflict":
        span = None
    if len(message) <= 500 and (span or (reply := conversation_answer(state, message))):
        action = "clarify" if span else "answer"
        if span:
            reply = f"Is {span[1]}–{span[2]} a price range or a size? For prices, say “${span[1]} to ${span[2]}”."
        state.turns += 1
        return (
            None,
            {
                "action": action,
                "reply": reply,
                "products": [],
                "search": None,
                "dialogue_act": "shopper_question",
            },
            IntentPlan(
                intent=action, scope="shopping", evidence=message, recommendation_requested=False
            ),
        )
    context = record.get("result_context")
    defaults = record.get("defaults", {})
    if state.browsing_paused:
        short = normalized(message).strip(" .!?")
        explicit_resume = bool(
            re.fullmatch(
                r"(?:please )?(?:resume|continue|unpause)(?: (?:the )?(?:shopping|browsing|suggestions))?|back to shopping",
                short,
            )
        )
        if explicit_resume or (
            state.last_dialogue_act == "paused"
            and re.fullmatch(
                r"(?:yes(?:[, ]+please)?|yeah|yep|sure(?: thing)?|okay|ok|resume|continue|go ahead|let['’]s (?:resume|shop))",
                short,
            )
        ):
            state.browsing_paused = False
            state.last_dialogue_act = ""
            state.turns += 1
            active = state.active()
            reply = (
                f"Great — I’ve resumed shopping for {active.query}. What would you like to see or change?"
                if active and active.query
                else "Great — I’ve resumed shopping. What would you like to see?"
            )
            return (
                None,
                {
                    "action": "answer",
                    "reply": reply,
                    "products": [],
                    "search": None,
                    "dialogue_act": "resume",
                },
                IntentPlan(
                    intent="answer",
                    scope="shopping",
                    evidence=message[:500],
                    recommendation_requested=False,
                ),
            )
        if state.last_dialogue_act == "paused" and re.fullmatch(
            r"(?:no(?:[, ]+thanks)?|nope|not yet|keep paused|stay paused)", short
        ):
            state.turns += 1
            return (
                None,
                {
                    "action": "smalltalk",
                    "reply": "Okay, I’ll keep suggestions paused until you ask.",
                    "products": [],
                    "search": None,
                    "dialogue_act": "paused",
                },
                IntentPlan(
                    intent="smalltalk",
                    scope="shopping",
                    evidence=message[:500],
                    recommendation_requested=False,
                ),
            )
    command = profile_command(message) if "defaults" in record else None
    act = "profile" if command else classify(state, message)
    if act:
        direct_reply = dialogue_turn(
            state,
            act,
            profile=defaults,
            command=command,
            failed=context.failed_images if context else (),
            memory=record.get("memory"),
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
