"""Choose among displayed options using shopper priorities and visible listing facts."""

import re

from app.commerce_feedback import focus_products, rejected_ids
from app.commerce_models import shopping_state_for
from app.commerce_text import normalized
from app.portal_shop import price_in_usd
from app.portal_shop_chat import store_reply
from app.sales_decision import listing_rating
from app.sales_results import displayed_products, latest_saved
from app.sales_selection import eligible_for_advice

ADVICE = re.compile(
    r"(?:(?:so|ok|okay|please|honestly)[, ]+)*"
    r"(?:(?:which|what)(?: one| option| product)? "
    r"(?:should i (?:buy|choose|get|go (?:with|for)|pick)"
    r"|would you (?:choose|buy|pick|wear|go (?:with|for)|recommend)"
    r"|do you (?:prefer|recommend)"
    r"|is (?:your pick|(?:the )?best|better))"
    r"|what(?:['’]s| is) (?:your (?:pick|recommendation)|the best(?: one| option)?)"
    r"|(?:(?:can|could) you |help me |you )?(?:pick|choose)(?: one)?"
    r"|help me decide|(?:can|could) you recommend one)"
    r"(?: for me| if you were me| from these| out of these)?"
)
PAIRINGS = {
    "shirt": "trousers",
    "blouse": "a skirt",
    "sneaker": "socks",
    "shampoo": "conditioner",
    "necklace": "earrings",
    "dress": "a jacket",
    "trouser": "a shirt",
    "pants": "a shirt",
}


def pick(task, rows, preferences):
    choices = []
    rejected = set(rejected_ids(task))
    liked = {
        pid
        for feedback in task.feedback
        if feedback.sentiment == "like"
        for pid in feedback.product_ids
    }
    for pos, row in enumerate(rows, 1):
        quality = row.get("listing_quality", {})
        if row["product_id"] in rejected or not eligible_for_advice(row):
            continue
        price = price_in_usd(row)
        if price is None:
            continue
        facts = []
        if row["product_id"] in liked:
            facts.append("you liked it earlier")
        for item in row.get("concern_evidence", []):
            if item.get("support") == "positive":
                quote = next(
                    (
                        e["text"]
                        for e in item.get("evidence", [])
                        if e.get("support") == "positive"
                        and 0 < len(e.get("text", "")) <= 120
                        and not re.search(r"[<>\n]|https?://", e["text"])
                    ),
                    None,
                )
                if quote:
                    facts.append(f"the listing says “{quote}”")
        for key in ("material", "color", "style", "skin_type", "hair_type", "item_form"):
            claim = (row.get("attributes", {}).get(key) or {}).get("value")
            if (
                isinstance(claim, str)
                and len(claim) <= 55
                and not re.search(r"[<>\n]|https?://", claim)
            ):
                target = task.filters.attributes.get(key) or preferences.get(key)
                if target and str(target).casefold() in claim.casefold():
                    facts.append(
                        f"the listed {key.replace('_', ' ')} matches your preference for {target}"
                    )
        primary = row.get("selection") or {}
        if "My pick" in primary.get("roles", []) and primary.get("reasons"):
            reason = primary["reasons"][0]
            facts.append(("it " if reason.startswith("matches") else "it’s ") + reason)
        rating = listing_rating(row)
        count = (row.get("rating") or {}).get("count") or 0
        choices.append(
            (
                row["product_id"] in liked,
                "My pick" in primary.get("roles", []),
                len(facts),
                quality.get("supported_concerns", 0),
                rating if count >= 10 else 0,
                -price,
                -pos,
                row,
                facts,
            )
        )
    if not choices:
        return None
    *_, negative_cost, negative_pos, winner, facts = max(choices)
    pos = -negative_pos
    reason = facts[0] if facts else ""
    if not reason:
        if listing_rating(winner) and (winner.get("rating") or {}).get("count"):
            reason = f"it has a listed rating of {listing_rating(winner)} out of 5 from {winner['rating']['count']} ratings"
        else:
            reason = "it has the lowest listed price among the options I could recommend"
    reply = f"I’d pick option {pos} at ${-negative_cost:.2f} because {reason}."
    cheapest = max(choices, key=lambda c: c[-4])
    if cheapest[-4] > negative_cost:
        reply += f" If price matters more, option {-cheapest[-3]} saves you ${cheapest[-4] - negative_cost:.2f}."
    if task.need and not winner.get("listing_quality", {}).get("supported_concerns"):
        reply += " I couldn’t verify every preference in the listing."
    return winner, reply + " Prices are historical USD."


def advice_turn(store, record, body, identity):
    text = normalized(body.message).replace("’", "'").strip(" .?!")
    if not ADVICE.fullmatch(text):
        return None
    state = shopping_state_for(record)
    task = state.active()
    if not task or not task.shown or state.browsing_paused or len(state.displayed_task_ids) > 1:
        return None
    with store.connect() as db:
        db.execute("BEGIN IMMEDIATE")
        store.check_commit_access(db, record["id"])
        reset, _ = latest_saved(db, record["id"], "reset")
        last_id, last = latest_saved(db, record["id"], "catalog", reset or 0)
        rows = displayed_products(task.shown, body.sales_result_sort)
        if {r["product_id"] for r in rows} != {r["product_id"] for r in last.get("products", [])}:
            return None
        prefs = {} if task.recipient else record.get("defaults", {})
        selected = pick(task, rows, prefs)
        extra = {
            "action": "answer",
            "journey_stage": "decision",
            "answer_source": "listing_comparison",
        }
        if not selected:
            reply = "I’d hold off on these options. Which matters most to you right now, the style, price or a particular feature?"
            extra["action"] = "clarify"
        else:
            winner, reply = selected
            focus_products(task, [winner])
            extra.update(sales_focus_id=winner["product_id"], sales_focus_result=last_id)
        state.turns += 1
        return store_reply(store, db, record, body, identity, reply, extra, shopping_state=state)
