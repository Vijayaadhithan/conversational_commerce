"""Choose among displayed options using shopper priorities and visible listing facts."""

import re
from decimal import Decimal

from app.commerce_feedback import focus_products, rejected_ids
from app.commerce_models import Change, IntentPlan, shopping_state_for
from app.portal_shop import price_in_usd
from app.portal_shop_chat import store_reply
from app.sales_decision import listing_rating
from app.sales_results import displayed_products, latest_saved

ADVICE = re.compile(
    r"(?:(?:so|ok|okay|please|honestly)[, ]+)*(?:(?:which|what)(?: one| option| product)? (?:should i (?:buy|choose|get|go (?:with|for)|pick)|would you (?:choose|buy|pick|wear|go (?:with|for)|recommend)|do you (?:prefer|recommend)|is (?:your pick|best))|what(?:'s| is) your (?:pick|recommendation)|(?:help me |you )?(?:pick|choose)(?: one)?)(?: for me| if you were me| from these| out of these)?"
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
        if (
            row["product_id"] in rejected
            or any(
                quality.get(k) for k in ("cautions", "feedback_conflicts", "contradicted_concerns")
            )
            or (row.get("demo_inventory") or {}).get("quantity") == 0
        ):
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
    text = body.message.strip(" .?!").lower()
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


HESITANT = re.compile(
    r"(?:(?:h+m+|well|actually|uh+)[,. ]+)?(?:idk[, ]+)?(?:(?:it(?:'s| is| looks)|that looks|they(?:'re| are| look)|these (?:are|look)) (?:nice|good|great)[, ]+but )?"
    r"(?:i(?:'m| am) (?:still |really )?(?:not sure|unsure|on the fence|hesitating)|i (?:don't know|can't decide|can't choose)|not sure|idk|maybe|i like it but|i'm torn)(?: (?:yet|about (?:it|this)|which one(?: to (?:buy|choose|get))?))?"
)
EXPENSIVE = re.compile(
    r"(?:(?:it|that|this|they|these|those)(?:'s|'re| is| are| looks?| seems?)? )?(?:(?:way|a bit|a little|much|still|really) )?(?:too (?:expensive|pricey|costly|much)|over (?:my )?budget|out of my (?:budget|price range))(?: for me)?|i can't afford (?:it|that|these|those)"
)
LIMIT = re.compile(
    r"(?:(?:my budget is|keep it|maybe|try) )?(?P<bound>under|below|up to|at most)? *\$? *(?P<price>\d{1,6}(?:\.\d{1,2})?)(?: dollars| max)?(?: please)?"
)
VALUE = re.compile(
    r"(?:which(?: one)? (?:is|offers|gives me|has) (?:the )?best value(?: for money)?|what(?:'s| is) (?:the )?best value|best value(?: for money)?)"
)
FIT = re.compile(
    r"(?:i(?:'m| am) (?:not sure|worried|unsure|concerned) about |what about |it's )?(?:the )?(?:fit|size|sizing)|will (?:it|this|that) fit(?: me)?"
)
STYLE_QUESTION = re.compile(
    r"(?:(?:it's |i don't like |what about |i'm not sure about )?(?:the )?(?:style|design|look|color|colour)|not my style)"
)
PRICE_ANSWER = re.compile(
    r"(?:(?:it's|mostly|probably|i think) )?(?:the )?(?:price|cost|budget|money)"
)
SIZE_REPLY = re.compile(
    r"(?:(?:i wear|i'm|usually|i usually wear) )?(?:a |an )?(?:size )?(xxs|xs|s|m|l|xl|xxl|[23]xl|(?:us|uk|eu) \d{1,2}(?:\.5)?)(?: please)?"
)
STYLE_REPLY = re.compile(
    r"(?:(?:i prefer|i like|the) )?(black|navy|white|blue|red|pink|green|brown|grey|gray|yellow|purple|beige|cotton|wool|linen|silk|denim)(?: please)?"
)
WHY_PICK = re.compile(
    r"why (?:did you (?:pick|choose|recommend) )?(?:that one|it|that|your pick|this one) "
    r"(?:over|instead of|rather than|vs\.?|compared (?:to|with)) (?:the )?(?:option |#)?(first|second|third|fourth|fifth|[1-9]\d?)(?: one| option)?"
)
CONTEXT_CHOICE = re.compile(
    r"(?:which (?:one )?(?:of (?:the )?(?:first (?:two|2)|these two|these|them) )?(?:(?:would you|should i|do you) (?:pick|choose|buy|recommend|prefer|wear)|(?:is|would be) (?:best|better))|"
    r"(?:what|which) would you (?:pick|choose|wear)|(?:which|what)(?:'s| is) better)"
    r" (?:for|in|on) (?:a |my |the )?(?P<use>(?:hot|warm|humid|summer)(?: (?:weather|days?|commute|climate))?|office|work|interview|daily wear|commuting)"
    r"(?:[, ]+and why)?"
)
DOUBT = re.compile(
    r"(?:h+m+[, ]+)?(?:i (?:really )?like (?:it|these|them|that one|the second one|option [1-9]\d?)[, ]+but )?"
    r"(?:(?:i'm |i am )?(?:still |a bit )?(?:not sure|worried|unsure|concerned|hesitant)(?: about (?:the |its )?(?P<issue>price|cost|fit|size|quality|style|design))?"
    r"|(?:it(?:'s| is) |they(?:'re| are) )?(?:a (?:little|bit) )?(?P<price>too much|pricey|too expensive|too pricey|over budget|out of my price range))"
)
QUALITY = re.compile(
    r"(?:(?:what|how) about )?(?:the )?quality|(?:is (?:it|this|that)|are (?:they|these)) worth (?:it|the (?:extra )?(?:money|price))"
)
GUIDED = (
    DOUBT,
    QUALITY,
    CONTEXT_CHOICE,
    WHY_PICK,
    HESITANT,
    EXPENSIVE,
    VALUE,
    FIT,
    STYLE_QUESTION,
    PRICE_ANSWER,
    LIMIT,
    SIZE_REPLY,
    STYLE_REPLY,
)


def guidance(store, record, body, identity):
    """Short follow-ups refer only to a current, single list with verified option numbers."""
    text = " ".join(body.message.casefold().replace("’", "'").strip(" .?!…").split())
    doubt = DOUBT.fullmatch(text)
    if doubt:
        text = doubt["issue"] or ("too expensive" if doubt["price"] else "not sure")
    if len(text) > 180 or not any(pattern.fullmatch(text) for pattern in GUIDED):
        return None
    state = shopping_state_for(record)
    task = state.active()
    if not task or not task.shown or state.browsing_paused or len(state.displayed_task_ids) > 1:
        return None
    with store.connect() as db:
        db.execute("BEGIN IMMEDIATE")
        store.check_commit_access(db, record["id"])
        _, last = latest_saved(db, record["id"], "substantive")
        source = last.get("guidance_topic")
        if not source and not (
            last.get("action") in {"recommend", "compare"}
            or last.get("journey_stage") == "decision"
            or last.get("dialogue_act") == "reaction"
        ):
            return None
        result_id, catalog = latest_saved(db, record["id"], "batch")
        if not result_id or {r["product_id"] for r in task.shown} != {
            r["product_id"] for r in catalog.get("products", [])
        }:
            return None
        if source and last.get("guidance_result") != result_id:
            return None
        rows = displayed_products(task.shown, body.sales_result_sort)
        rejected = set(rejected_ids(task))
        options = []
        for i, row in enumerate(rows, 1):
            quality = row.get("listing_quality") or {}
            if (
                row["product_id"] in rejected
                or (row.get("demo_inventory") or {}).get("quantity") == 0
                or any(
                    quality.get(k)
                    for k in ("cautions", "feedback_conflicts", "contradicted_concerns")
                )
            ):
                continue
            options.append((i, row))
        prices = [
            (price_in_usd(row), i, row) for i, row in options if price_in_usd(row) is not None
        ]
        prices.sort(key=lambda x: x[:2])
        topic = "hesitation"
        winner = None
        if (
            source == "fit"
            and (size := SIZE_REPLY.fullmatch(text))
            or source == "style"
            and STYLE_REPLY.fullmatch(text)
        ):
            if source == "fit":
                value = size[1].upper()
                if (" " in value) != (state.storefront_id == "footwear"):
                    return None
                field = "size"
            else:
                value = STYLE_REPLY.fullmatch(text)[1]
                field = (
                    "material" if value in {"cotton", "wool", "linen", "silk", "denim"} else "color"
                )
            return IntentPlan(
                intent="refine",
                scope="shopping",
                evidence=body.message,
                recommendation_requested=True,
                changes=[Change(field="attribute." + field, value=value, evidence=body.message)],
            )
        if context := CONTEXT_CHOICE.fullmatch(text):
            topic = "comparison"
            use = context["use"]
            label = (
                "a " + use
                if use.endswith("commute")
                else "an interview"
                if use == "interview"
                else "the office"
                if use == "office"
                else use
            )
            pair = options
            if "first " in text:
                pair = [(i, r) for i, r in options if i <= 2]
            elif len(task.comparison_ids) == 2:
                pair = [(i, r) for i, r in options if r["product_id"] in task.comparison_ids]
            if len(pair) != 2:
                reply = "Which two available options should I compare? Give me the option numbers."
                topic = "reference"
            else:
                task.comparison_ids = [row["product_id"] for _, row in pair]
                heat = bool(re.search(r"hot|summer|warm|humid", use))
                terms = (
                    r"\b(?:short[ -]sleeve(?:d|s)?|lightweight|breathable|sleeveless)\b"
                    if heat
                    else (
                        r"\b(?:non[ -]iron|tailored|dress shirt|button[ -]down|oxford)\b"
                        if use in {"office", "interview", "work"}
                        else r"\b(?:machine washable|lightweight|stretch|adjustable)\b"
                    )
                )
                facts = []
                for i, row in pair:
                    title = row["title"]
                    detail = re.search(terms, title, re.I)
                    if detail and not re.search(
                        r"\b(?:no|not|non|without)[ -]+$", title[: detail.start()], re.I
                    ):
                        facts.append((i, row, detail[0]))
                if heat and not facts and state.storefront_id == "clothing":
                    for i, row in pair:
                        material = (row.get("attributes", {}).get("material") or {}).get("value")
                        if isinstance(material, str) and re.fullmatch(
                            r"100\s*%\s*(?:cotton|linen)", material.strip(), re.I
                        ):
                            facts.append((i, row, material.strip()))
                if facts:
                    i, winner, detail = min(
                        facts, key=lambda item: price_in_usd(item[1]) or Decimal("Infinity")
                    )
                    reply = f"For {label}, I’d start with option {i}. Its listing says “{detail}”."
                else:
                    reply = f"I can’t tell which would work better for {label} from those listings."
                if heat and facts:
                    reply += " I can’t confirm which will feel cooler."
                priced = sorted(
                    (price_in_usd(r), i) for i, r in pair if price_in_usd(r) is not None
                )
                if len(priced) == 2 and priced[0][0] != priced[1][0]:
                    reply += f" Option {priced[0][1]} saves ${priced[1][0] - priced[0][0]:.2f} over option {priced[1][1]} at historical prices."
                if not facts:
                    reply += (
                        " Would you like me to look for lightweight options?"
                        if heat
                        else " Would you like to narrow the search by a specific feature?"
                    )
        elif QUALITY.fullmatch(text):
            topic = "quality"
            rated = [
                (listing_rating(row), row["rating"]["count"], i, row)
                for i, row in options
                if listing_rating(row) and (row["rating"].get("count") or 0) >= 10
            ]
            if rated:
                stars, count, i, _ = max(rated)
                reply = f"Option {i} has {stars}/5 from {count} ratings. Ratings alone can’t confirm durability. Which feature would make a higher price worthwhile for you?"
            else:
                reply = "I don’t have enough review evidence to judge quality. Is there a material or feature you want me to check?"
        elif why := WHY_PICK.fullmatch(text):
            if last.get("sales_focus_result") != result_id:
                return None
            positions = {
                w: i for i, w in enumerate(("first", "second", "third", "fourth", "fifth"), 1)
            }
            other = int(why[1]) if why[1].isdigit() else positions[why[1]]
            i = next(
                (n for n, r in enumerate(rows, 1) if r["product_id"] == last.get("sales_focus_id")),
                None,
            )
            if not i or other > len(rows):
                return None
            winner = rows[i - 1]
            topic = "comparison"
            if i == other:
                reply = f"Option {i} was my pick. Which other option should I compare it with?"
            else:
                a, b = price_in_usd(winner), price_in_usd(rows[other - 1])
                reply = f"I picked option {i}."
                if a is not None and b is not None:
                    reply += f" Option {i} is ${a:.2f} and option {other} is ${b:.2f}."
                    if a < b:
                        reply += f" You’d save ${b - a:.2f} with option {i}."
                    elif a > b:
                        reply += f" Option {other} costs ${a - b:.2f} less."
                if (
                    source == "value"
                    and (listing_rating(winner) or 0) >= 4
                    and ((winner.get("rating") or {}).get("count") or 0) >= 10
                ):
                    reply += " My value pick was the lowest-priced eligible option with at least 4 stars and 10 ratings."
                elif source == "value":
                    reply += " I went by the lowest listed price among eligible options because none met both rating thresholds."
                elif last.get("answer_source") == "listing_comparison":
                    reply += " " + last["reply"].split(" If price matters")[0].removesuffix(
                        " Prices are historical USD."
                    )
                reply += " Prices are historical USD."
        elif limit := LIMIT.fullmatch(text):
            if source != "price":
                return None
            amount = Decimal(limit["price"])
            bound = "under" if limit["bound"] in {"under", "below"} else "up to"
            if amount > 0 and (bound != "under" or amount > Decimal(".01")):
                return f"{bound} ${amount:.2f}"
            topic = "price"
            reply = "What positive price limit should I use?"
        elif EXPENSIVE.fullmatch(text) or (PRICE_ANSWER.fullmatch(text) and source):
            topic = "price"
            reply = "What’s the most you’d like to spend? I’ll keep the other requirements."
            if prices:
                price, i, _ = prices[0]
                reply = (
                    f"The lowest listed price I’d suggest here is ${price:.2f} for option {i}. "
                    + reply
                )
        elif HESITANT.fullmatch(text):
            concern = (
                "the fit, the style"
                if state.storefront_id in {"clothing", "footwear"}
                else "the features, the look"
            )
            reply = f"Take your time. Is it {concern}, or the price that’s making you hesitate?"
            if source == "hesitation":
                reply = "Take your time. I can compare two options whenever you’re ready."
        elif FIT.fullmatch(text) and state.storefront_id in {"clothing", "footwear"}:
            topic = "fit"
            reply = "I can check listed sizes, but I can’t guarantee the fit. Which option are you considering?"
            viewed = record.get("result_context")
            target = [viewed.viewed] if viewed and viewed.viewed else task.focused_product_ids
            sizes = []
            for i, row in options:
                if len(target) == 1 and row["product_id"] != target[0]:
                    continue
                values = list(
                    dict.fromkeys(
                        str(v["options"]["size"])
                        for v in (row.get("demo_inventory") or {}).get("variants", [])
                        if v.get("quantity", 0) > 0 and v.get("options", {}).get("size")
                    )
                )
                if values:
                    sizes.append(f"option {i} in " + ", ".join(values[:5]))
                if len(sizes) == 2:
                    break
            if sizes:
                reply = (
                    "Demo stock shows "
                    + " and ".join(sizes)
                    + ". Fit can vary by brand. What size do you usually wear?"
                )
        elif STYLE_QUESTION.fullmatch(text) and (source or "style" in text):
            topic = "style"
            reply = (
                "What should I change about the look? A color or material you prefer would help."
            )
            for field in ("style", "color", "material"):
                examples = {}
                for i, row in options:
                    value = (row.get("attributes", {}).get(field) or {}).get("value")
                    if isinstance(value, str) and re.fullmatch(r"[\w &/-]{2,38}", value):
                        examples.setdefault(value.lower(), i)
                if len(examples) >= 2:
                    a, b = list(examples)[:2]
                    reply = f"Would you prefer {a} like option {examples[a]}, {b} like option {examples[b]}, or something different?"
                    break
        elif VALUE.fullmatch(text):
            topic = "value"
            rated = [
                item
                for item in prices
                if (listing_rating(item[2]) or 0) >= 4
                and ((item[2].get("rating") or {}).get("count") or 0) >= 10
            ]
            if not prices:
                reply = "I don’t have enough reliable price information to pick a winner."
            else:
                price, i, winner = (rated or prices)[0]
                reason = (
                    "the lowest listed price among these options with at least 4 stars and 10 ratings"
                    if rated
                    else "the lowest listed price I’d recommend here"
                )
                reply = f"For value, I’d pick option {i} at ${price:.2f}. It has {reason}."
                if prices[0][0] < price:
                    reply += f" Option {prices[0][1]} saves ${price - prices[0][0]:.2f} if price comes first."
                reply += " Prices are historical USD."
        else:
            return None
        extra = {
            "action": "answer" if topic in {"value", "comparison"} else "clarify",
            "journey_stage": "decision",
            "guidance_result": result_id,
            "guidance_topic": topic,
        }
        if winner:
            focus_products(task, [winner])
            extra.update(sales_focus_id=winner["product_id"], sales_focus_result=result_id)
        state.turns += 1
        return store_reply(store, db, record, body, identity, reply, extra, shopping_state=state)
