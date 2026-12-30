"""Account-level outfit and basket planning with independently scoped searches."""

import re
from decimal import Decimal

from fastapi import HTTPException

from app.commerce_text import product_mentions
from app.outfit_search import build_outfit
from app.outfit_selection import (
    SAVE,
    SUPPORTED,
    SWAP,
    parse_combination,
    viable,
    work_outfit,
)
from app.outfit_selection import choose as choose
from app.outfit_selection import work_options as work_options
from app.portal_shop import (
    ShopItemChange,
    allowed_sections,
    apply_change,
    load_shop_products,
    price_in_usd,
    record_shop_event,
)
from app.portal_shop_chat import store_reply
from app.request_runtime import check_deadline
from app.sales_results import latest_saved
from app.storefronts import FAMILY_STOREFRONT


def shopping_bundle(store, search, record, body, identity):
    text = body.message.lower().replace("’", "'").strip(" !?.")
    swap_text = re.sub(
        rf"^i (?:like|love|want to keep) (?:the )?(?P<keep>(?:{SUPPORTED})(?: and (?:the )?(?:{SUPPORTED}))*)[.,! ]+(?=(?:can |could |please )?(?:we |you )?(?:just |only )?(?:swap|change|replace|switch) )(.+)$",
        r"\2. keep \g<keep>",
        text,
    )
    swap = SWAP.fullmatch(swap_text)
    spec = parse_combination(text)
    saving = SAVE.fullmatch(text)
    changing = re.fullmatch(
        r"(?:make (?:that|it)|change (?:the |my )?(?:total|budget) to|keep it|try) (under |below |up to )?\$(\d{1,6}(?:\.\d{1,2})?)(?: total)?",
        text,
    )
    remaining = re.fullmatch(
        r"(?:what(?:'s| is)|how much (?:is|do i have)) left(?: (?:in|of) my budget)?", text
    )
    if not (spec or changing or saving or remaining or swap):
        if record.get("storefront_id") != "clothing" or len(text) > 180:
            return None
        first_day = work_outfit(text) or re.fullmatch(
            r"(?:(?:i have|i've got|my budget is) \$?(\d{1,6}(?:\.\d{1,2})?)(?: dollars)?[,. ]+)?(?:i need |i want |help me (?:find|pick) )?(?:everything|an outfit|a full outfit|something to wear) for (?:my |the )?first day (?:at work|in the office|at my new job)(?: (under|up to) \$?(\d{1,6}(?:\.\d{1,2})?)(?: total)?)?",
            text,
        )
        dress_code = re.fullmatch(
            r"(?:it's |it is |probably )?(formal|business formal|business casual|smart casual|casual)(?: please)?",
            text,
        )
        occasion = re.fullmatch(
            r"(?:(?:hey|hi|bro)[, .]+)*(?:(?:i(?:'ve)? (?:have|have got|got)|i(?:'m| am) (?:going to|attending)) (?:a |an )?)(?:job )?(wedding|date|interview|party|dinner)(?: (?:next week|tomorrow|this weekend|tonight))?(?:[., ]+(?:and )?(?:i don.t know what to wear|help me (?:pick something|choose|dress)|what should i wear))?",
            text,
        )
        occasion = occasion or re.fullmatch(
            r"(?:what should i wear (?:to|for)|i need (?:an? )?outfit for|help me dress for) (?:my |a |an )?(?:job )?(wedding|date|interview|party|dinner)(?: tomorrow| this weekend| tonight)?",
            text,
        )
        pieces_text_input = re.sub(
            r"^(?:i(?:'d like| want| need)|let's do|maybe|please) ", "", text
        )
        pieces_text_input = re.sub(
            r", *(?:and )?", " and ", pieces_text_input.removesuffix(" please")
        )
        pieces = re.fullmatch(
            r"(?:a )?(?:shirt and (?:pants|trousers)|dress and (?:a )?jacket)(?: (?:with|and|plus) shoes)?",
            pieces_text_input,
        )
        budget = re.fullmatch(
            r"(?:around |about |under |up to )?\$?\d{1,6}(?:\.\d{1,2})?(?: dollars)?", text
        )
        if not (occasion or pieces or budget or first_day or dress_code):
            return None
    owner, cid = record["owner_id"], record["id"]
    with store.connect() as db:
        grants = allowed_sections(store, db, owner)
        previous_id, last = latest_saved(db, cid)
        if last.get("dialogue_act") in {"thanks", "appreciation", "social", "check_in"}:
            _, last = latest_saved(db, cid, "substantive")
    previous = last.get("outfit")
    if not (spec or changing or saving or remaining or swap):
        event = last.get("shopping_occasion")
        reply = None
        brief = {}
        pieces_text = ""
        if first_day and not (first_day[1] and first_day[3]):
            event = "first day at work"
            brief = {
                "limit": first_day[1] or first_day[3],
                "strict": first_day[2] == "under",
                "step": "dress_code",
            }
            reply = (
                "Congratulations on the new job! Is the dress code formal, smart casual or casual?"
            )
        elif dress_code and last.get("work_brief", {}).get("step") == "dress_code":
            brief = {**last["work_brief"], "code": dress_code[1], "step": "pieces"}
            reply = "Would you like a shirt and trousers or a dress and jacket? I can include shoes too."
        elif (
            event == "first day at work"
            and last.get("work_brief", {}).get("step") == "pieces"
            and pieces
        ):
            brief = {**last["work_brief"], "step": "budget"}
            pieces_text = pieces_text_input.replace(" with shoes", " and shoes")
            if not brief["limit"]:
                reply = "What’s your total budget for those items?"
        elif event == "first day at work" and last.get("pieces") and budget:
            amount = re.search(r"\d+(?:\.\d{1,2})?", text)[0]
            if Decimal(amount) <= 0:
                reply = "What positive total budget should I use for those items?"
                brief = last["work_brief"]
                pieces_text = last["pieces"]
            else:
                brief = {
                    **last["work_brief"],
                    "limit": amount,
                    "strict": text.startswith("under"),
                }
                pieces_text = last["pieces"]
        elif occasion:
            event = occasion[1]
            reply = f"For your {event}, would you like a shirt and trousers, a dress and jacket, or a different combination?"
        elif event and event != "first day at work" and not last.get("pieces") and pieces:
            pieces_text = pieces_text_input.replace(" with shoes", " and shoes")
            reply = f"What would you like to spend in total for your {event}?"
        elif event and last.get("pieces") and budget:
            amount = re.search(r"\d+(?:\.\d{1,2})?", text)[0]
            if Decimal(amount) <= 0:
                reply = f"What positive total budget should I use for your {event}?"
                pieces_text = last["pieces"]
            else:
                limit = "under" if text.startswith("under") else "up to"
                spec = parse_combination(f"{last['pieces']} for my {event} {limit} ${amount} total")
        if brief and pieces_text and brief["limit"]:
            code = brief["code"]
            limit = "under" if brief["strict"] else "up to"
            spec = parse_combination(f"{pieces_text} for work {limit} ${brief['limit']} total")
            if spec:
                spec["dress_code"] = code
        if reply:
            with store.connect() as db:
                db.execute("BEGIN IMMEDIATE")
                store.check_commit_access(db, cid)
                return store_reply(
                    store,
                    db,
                    record,
                    body,
                    identity,
                    reply,
                    {
                        "action": "clarify",
                        "journey_stage": "discovery",
                        "shopping_occasion": event,
                        "pieces": pieces_text,
                        **({"work_brief": brief} if brief else {}),
                    },
                )
        if not spec:
            return None
    if not spec:
        if not previous:
            return None
        spec = previous["spec"].copy()
        if changing:
            if Decimal(changing[2]) <= 0:
                with store.connect() as db:
                    db.execute("BEGIN IMMEDIATE")
                    store.check_commit_access(db, cid)
                    return store_reply(
                        store,
                        db,
                        record,
                        body,
                        identity,
                        "What positive total budget should I use?",
                        {"action": "clarify", "outfit": previous},
                    )
            spec.update(budget=changing[2], strict=changing[1] in {"under ", "below "})
    names = spec["names"]
    families = [product_mentions(name)[0][2] for name in names]
    sections = [FAMILY_STOREFRONT[fam] for fam in families]

    def finish(reply, **meta):
        with store.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            store.check_commit_access(db, cid)
            check_deadline()
            if latest_saved(db, cid)[0] != previous_id:
                raise HTTPException(409, "The selection changed. Please review it again.")
            if not set(sections) <= set(allowed_sections(store, db, owner)):
                return store_reply(
                    store,
                    db,
                    record,
                    body,
                    identity,
                    "This combination needs access to another shopping section. Which item should we start with here?",
                    {"action": "clarify"},
                )
            if meta.get("saved_bundle"):
                for pid in previous["ids"]:
                    line = apply_change(
                        store, db, owner, ShopItemChange(action="save", product_id=pid), fresh
                    )
                    record_shop_event(db, owner, cid, "save", line)
            return store_reply(
                store,
                db,
                record,
                body,
                identity,
                reply,
                {"action": "answer", "journey_stage": "comparison", **meta},
            )

    if not set(sections) <= set(grants):
        return finish("")
    if saving and (
        ("two" in text or "both" in text) and len(names) != 2 or "three" in text and len(names) != 3
    ):
        return finish(
            "Which items do you mean? To save the entire set, say “save this combination”.",
            outfit=previous,
            action="clarify",
        )

    def reload_selection():
        return load_shop_products(search.database_url, set(previous["ids"]))

    if saving or remaining:
        if not previous.get("ids"):
            return finish(
                "There isn’t a complete combination to use yet. What total should I try?",
                outfit=previous,
            )
        if remaining:
            return finish(
                f"Your listed items come to ${previous['total']}, leaving ${Decimal(spec['budget']) - Decimal(previous['total']):.2f} before demo shipping and discounts.",
                outfit=previous,
            )
        fresh = reload_selection()
        for pid, scope, amount in zip(previous["ids"], sections, previous["prices"], strict=True):
            if (
                pid not in fresh
                or fresh[pid][0] != scope
                or price_in_usd(fresh[pid][1]) != Decimal(amount)
                or not viable(fresh[pid][1])
            ):
                return finish(
                    "The selection changed or became unavailable. Please review a new combination before saving."
                )
        return finish(
            f"Saved all {len(names)} items to your wishlist. You can choose sizes and colors before adding them to your cart.",
            saved_bundle=True,
            action="basket",
            journey_stage="completion",
        )
    return build_outfit(
        search, record, spec, sections, families, previous, swap, finish, reload_selection
    )
