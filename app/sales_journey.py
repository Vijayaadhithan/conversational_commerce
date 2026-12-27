"""Account-level outfit and basket planning with independently scoped searches."""

import re
from decimal import Decimal
from itertools import product

from fastapi import HTTPException

from app.commerce_feedback import rejected_ids
from app.commerce_models import shopping_state_for
from app.commerce_text import CLOTHING_COLOR, product_keys, product_mentions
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
from app.search_models import MAX_EXCLUDED_PRODUCTS, ProductFilters, ProductSearchRequest
from app.storefronts import FAMILY_STOREFRONT, category_allowed

BUDGET = re.compile(
    r"(?:,? (?:with )?(?:a )?(?:total (?:budget (?:of |is )?)?|combined budget (?:of |is )?)|[.,]? (?:my )?(?:total )?budget (?:of |is )?)?(?P<limit>under|below|up to|at most|within)? *\$ *(?P<amount>\d{1,6}(?:\.\d{1,2})?)(?: (?:in )?(?:total|combined|altogether|together|overall|for (?:both|everything|all)))?$"
)
OCCASIONS = r"interview|work|office|wedding|date|dinner|party|summer|college|everyday wear"
PREFIX = r"(?:(?:please|i need|i want|show me|find me|find|recommend|suggest|put together|help me find|i'm looking for|i would like) )*"
SAVE = re.compile(
    r"(?:please )?(?:save|wishlist) (?:this (?:outfit|combination|set|bundle)|the (?:outfit|combination|set|bundle)|those (?:two|three)|them both|both)(?: to my wishlist)?"
)
SUPPORTED = r"shirts?|t[ -]shirts?|blouses?|blazers?|pants|trousers|jeans|skirts?|dress(?:es)?|jackets?|hoodies?|sweaters?|sneakers?|shoes?|boots?|sandals?|loafers?|socks?|bags?|handbags?|necklaces?|earrings?|bracelets?|watches|watch|belts?|wallets?|shampoos?|conditioners?|moisturizers?|lipsticks?"
STYLE = {
    "interview": "professional office dress formal",
    "office": "professional business",
    "work": "smart casual",
    "date": "smart casual",
    "dinner": "smart casual",
    "wedding": "elegant formal",
    "summer": "linen lightweight",
    "party": "party",
    "college": "casual",
    "everyday wear": "casual everyday",
}


def parse_combination(text):
    if not re.search(
        r"\b(?:total|combined|altogether|together|overall|for both|for everything|for all)\b", text
    ):
        return None
    match = BUDGET.search(text)
    if not match:
        return None
    brief = text[: match.start()].strip(" .,").removesuffix(" for")
    occasion = re.search(rf" for (?:my |a |an )?({OCCASIONS})$", brief)
    if occasion:
        brief = brief[: occasion.start()]
    brief = re.sub(r"^(?:which|what) ", "", brief)
    brief = re.sub(r" (?:together|combined|altogether)(?: are| would be| come to)?$", "", brief)
    brief = re.sub("^" + PREFIX, "", brief)
    department = re.match(r"(?:a |an )?(men['’]?s|women['’]?s) ", brief)
    if department:
        brief = brief[department.end() :]
    names = re.split(r"(?:,? (?:and|plus|&) |, *)", brief)
    names = [re.sub("^an? ", "", name) for name in names]
    if not 2 <= len(names) <= 4 or len(set(names)) != len(names):
        return None
    if any(not re.fullmatch(SUPPORTED, name) or len(product_mentions(name)) != 1 for name in names):
        return None
    return {
        "names": names,
        "budget": match["amount"],
        "strict": match["limit"] in {"under", "below"},
        "occasion": occasion[1] if occasion else "",
        "department": ("mens" if department[1].startswith("men") else "womens")
        if department
        else "",
    }


def viable(row):
    quality = row.get("listing_quality", {})
    return (
        price_in_usd(row) is not None
        and (row.get("demo_inventory") or {}).get("quantity", 0) > 0
        and not quality.get("contradicted_concerns")
        and not quality.get("feedback_conflicts")
        and not quality.get("cautions")
    )


# The word "dress" also occurs in tactical uniforms and black-tie listings.
WORK_CONFLICT = re.compile(
    r"\b(tactical|camo|camouflage|tuxedo|satin stripe|military|uniform|security|joggers?|gym|athletic wear|sportswear|sweat[ -]?pants?|french terry|lounge[ -]?pants?|track[ -]?pants?|workout|skate(?:board)? shoes?|punk|athletic shoes?|running shoes?|airsoft|painter|combat|costumes?|pajamas?|beach|swim|cufflinks?|tie clips?|food service|motorcycle|aloha|motorsports?)\b",
    re.I,
)
WORK_DETAILS = (
    (r"dress[ -]pants", "dress pants"),
    (r"oxford", "Oxford styling"),
    (r"dress[ -]shirts?", "a dress shirt"),
    (r"button[ -]down", "a button-down"),
    (r"tailored", "a tailored cut"),
    (r"chinos?|khaki", "chinos or khakis"),
    (r"loafers?", "loafers"),
    (r"dress[ -]shoes?", "dress shoes"),
)


def work_detail(row):
    for rank, (pattern, detail) in enumerate(WORK_DETAILS):
        if re.search(rf"\b(?:{pattern})\b", row["title"], re.I):
            return rank, detail
    return len(WORK_DETAILS), ""


def work_options(pool):
    return sorted(
        (row for row in pool if not WORK_CONFLICT.search(row["title"])),
        key=lambda row: work_detail(row)[0],
    )


def department(row):
    """Only use a collection when there is one clear label."""
    label = ((row.get("attributes") or {}).get("department") or {}).get("value", "")
    words = str(label) + " " + row.get("title", "")
    groups = {
        group
        for group, pattern in (
            ("mens", r"\bmen(?:['’]?s)?\b"),
            ("womens", r"\bwomen(?:['’]?s)?\b"),
            ("boys", r"\bboys?\b"),
            ("girls", r"\bgirls?\b"),
        )
        if re.search(pattern, words, re.I)
    }
    if len(groups) > 1:
        # "Women & Girls" must not act as a wildcard in a men's outfit.
        return "mixed"
    return next(iter(groups), None)


def choose(pools, cap):
    """Bounded exact combination search. Prefer stronger ranks, then smaller totals."""
    best = None
    labels = {row["product_id"]: department(row) for pool in pools for row in pool}
    for picks in product(*(enumerate(pool[:12]) for pool in pools)):
        rows = [row for _, row in picks]
        if len({r["product_id"] for r in rows}) != len(rows):
            continue
        selected = {labels[r["product_id"]] for r in rows} - {None}
        if "mixed" in selected or len(selected) > 1:
            continue
        total = sum(price_in_usd(row) for row in rows)
        if total <= cap:
            candidate = (sum(index for index, _ in picks), total, rows)
            if best is None or candidate[:2] < best[:2]:
                best = candidate
    return best


SWAP = re.compile(
    rf"(?:(?:can|could) (?:we|you) |please )?(?:just |only )?(?:swap|replace|change|switch) (?:only |just )?(?:the |my )?"
    rf"(?P<item>{SUPPORTED}) (?:for|with|to) (?:a |an |some )?(?P<color>{CLOTHING_COLOR})(?: ones?| (?P=item))?"
    r"(?:[?.!, ]+keep (?:the )?(?P<keep>[\w ,]+))?"
)


def matching_tasks(state, name, scope):
    if state.storefront_id != scope:
        return []
    keys = product_keys(name)
    return [task for task in state.tasks if keys & product_keys(task.query)]


def work_outfit(text):
    """Read an occasion, goal and one optional total, irrespective of clause order."""
    if not re.search(r"\b(?:first day|start(?:ing)? (?:a |my )?new (?:job|role))\b", text):
        return None
    if not re.search(r"\b(?:work|office|job|role)\b", text):
        return None
    if not re.search(
        r"\b(?:outfit|what to wear|clothes|something to wear|everything|look)\b", text
    ):
        return None
    price = list(
        re.finditer(
            r"(?:(under|below|less than|up to|at most|within) )?\$(\d{1,6}(?:\.\d\d?)?)(?![\d.,]\d)",
            text,
        )
    )
    if len(price) > 1 or (price and not 0 < Decimal(price[0][2]) <= 999999):
        return None
    # Decline incomplete parsing rather than losing a size, a recipient or other conditions.
    remainder = text if not price else text[: price[0].start()] + " " + text[price[0].end() :]
    if re.search(r"\b(?:not|don't want|without|except|no|avoid|each|per)\b", remainder):
        return None
    filler = set(
        "i i'm im i’ve i've my me a the an at for to of on is in and with it can could you help please need want have got starting start new job role work office first day tomorrow next week outfit everything full something wear what clothes look pick choose find put together get dress suggest recommend spend budget total altogether overall max maximum only just keep around today don't know should do some".split()
    )
    if set(re.findall(r"[\w'$]+", remainder)) - filler:
        return None
    if not price:
        return (text, None, None, None)
    return (
        text,
        None,
        "under" if price[0][1] in {"under", "below", "less than"} else "up to",
        price[0][2],
    )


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
            brief = {
                **last["work_brief"],
                "limit": re.search(r"\d+(?:\.\d{1,2})?", text)[0],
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
            spec.update(budget=changing[2], strict=changing[1] in {"under ", "below "})
    names = spec["names"]
    cap = Decimal(spec["budget"]) - (Decimal("0.01") if spec["strict"] else Decimal(0))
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
        fresh = load_shop_products(search.database_url, set(previous["ids"]))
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
    if cap <= 0:
        return finish("What positive total budget would you like me to use?")
    state = shopping_state_for(record)
    pinned = {}
    swap_index = None
    if swap:
        targets = [
            i for i, name in enumerate(names) if product_keys(name) & product_keys(swap["item"])
        ]
        if len(targets) != 1 or not previous.get("ids"):
            return finish(
                "Which item in the combination should I replace?", action="clarify", outfit=previous
            )
        swap_index = targets[0]
        keep = swap["keep"]
        if keep and keep not in {"the rest", "rest", "everything else", "everything else the same"}:
            parts = re.split(r",? and |, *", keep)
            unchanged = {name for i, name in enumerate(names) if i != swap_index}
            if any(p.removeprefix("the ") not in unchanged for p in parts):
                return finish(
                    "Which pieces should stay the same?", action="clarify", outfit=previous
                )
        spec["colors"] = {**spec.get("colors", {}), names[swap_index]: swap["color"]}
        fresh = load_shop_products(search.database_url, set(previous["ids"]))
        for i, pid in enumerate(previous["ids"]):
            if i == swap_index:
                continue
            if (
                pid not in fresh
                or fresh[pid][0] != sections[i]
                or not viable(fresh[pid][1])
                or price_in_usd(fresh[pid][1]) != Decimal(previous["prices"][i])
            ):
                return finish(
                    "One of the pieces has changed. Shall we review the combination again?",
                    action="clarify",
                )
            pinned[i] = fresh[pid][1]
    workwear = spec["occasion"] in {"office", "interview", "work"}
    pools = []
    builds = set()
    for i, (name, family, scope) in enumerate(zip(names, families, sections, strict=True)):
        if i in pinned:
            pools.append([pinned[i]])
            continue
        matches = matching_tasks(state, name, scope)
        if len(matches) > 1 or matches and matches[0].unsupported:
            return finish(
                f"Which requirements should I use for the {name}? I don’t want to drop a saved preference.",
                action="clarify",
            )
        task = matches[0] if matches else None
        fields = task.filters.model_dump() if task else {}
        attrs = fields.get("attributes", {}).copy()
        if task:
            fields["exclude_product_ids"] = list(
                dict.fromkeys([*fields["exclude_product_ids"], *rejected_ids(task)])
            )
        if name in spec.get("colors", {}):
            attrs["color"] = spec["colors"][name]
        if swap_index == i:
            fields["exclude_product_ids"] = list(
                dict.fromkeys([*fields.get("exclude_product_ids", []), previous["ids"][i]])
            )
        if spec["department"] and attrs.get("department", spec["department"]) != spec["department"]:
            return finish(
                f"Your saved {name} search uses a different department. Which should I use?",
                action="clarify",
            )
        if scope in {"clothing", "footwear"} and spec["department"]:
            attrs["department"] = spec["department"]
        elif (
            scope in {"clothing", "footwear"}
            and not (task and task.recipient)
            and record["defaults"].get("department")
        ):
            attrs.setdefault("department", record["defaults"]["department"])
        if (
            not spec["department"]
            and not (task and task.recipient)
            and family == "apparel"
            and name.rstrip("s") == "shirt"
            and record["defaults"].get("size")
        ):
            attrs.setdefault("size", record["defaults"]["size"])
        style = spec.get("dress_code") or STYLE.get(spec["occasion"], "")
        if workwear:
            hints = {
                "trousers": "office chinos dress pants slacks",
                "pants": "office chinos dress pants slacks",
                "shoes": "office dress shoes leather loafers",
                "shirt": "office button-down dress shirt",
            }
            style = (style + " " + hints.get(name, "")).strip()
            # Narrow the replacement search using the department of the fixed pieces.
            labels = {department(row) for row in pinned.values()} - {None, "mixed"}
            if len(labels) == 1 and scope in {"clothing", "footwear"}:
                attrs.setdefault("department", next(iter(labels)))
        query = " ".join(
            x for x in [task.query if task else name, style, task.need if task else ""] if x
        )
        limit = min(cap, fields["max_price"]) if fields.get("max_price") is not None else cap
        if swap:
            limit = min(limit, cap - sum(price_in_usd(r) for r in pinned.values()))
        if (
            limit <= 0
            or (fields.get("min_price") or 0) > limit
            or len(query.encode()) > 1000
            or len(fields.get("exclude_product_ids", [])) > MAX_EXCLUDED_PRODUCTS
        ):
            return finish(
                f"I can’t fit the saved {name} requirements into that total. Which requirement should we change?",
                action="clarify",
                outfit=previous if swap else {"spec": spec},
            )
        if workwear and scope in {"clothing", "footwear"}:
            if fields.get("audience") in {"baby", "newborn"}:
                return finish(
                    f"Should I start a separate adult search for {name}?", action="clarify"
                )
            fields["audience"] = "adult"
        fields.update(
            storefront_id=scope,
            family=family,
            max_price=limit,
            demo_in_stock=True,
            attributes=attrs,
        )
        filters = ProductFilters.model_validate(fields)
        check_deadline()
        result = search.search(
            ProductSearchRequest(
                query=query,
                product_goal=task.query if task else name,
                filters=filters,
                limit=20 if workwear else 12,
                rerank=False,
                concerns=[n.value for n in task.needs] if task else [],
            )
        )
        builds.add(result["build_id"])
        if len(builds) > 1 or (
            swap and previous.get("build_id") and previous["build_id"] != str(result["build_id"])
        ):
            return finish("The catalog changed while I was checking those items. Please try again.")
        pool = [
            row
            for row in result["results"]
            if category_allowed(row["category"], scope)
            and viable(row)
            and price_in_usd(row) <= limit
            and row["product_id"] not in filters.exclude_product_ids
        ]
        if workwear and scope in {"clothing", "footwear"}:
            pool = work_options(pool)
            if spec.get("dress_code") in {
                "smart casual",
                "business casual",
                "casual",
            } and name not in {"shoes", "pants", "trousers"}:
                pool.sort(
                    key=lambda row: not re.search(
                        r"\b(casual|chinos?|khaki|button.down|loafers?)\b", row["title"], re.I
                    )
                )
        if not pool:
            if task and not swap:
                requirements = []
                if filters.attributes.get("fragrance_free"):
                    requirements.append("with a fragrance-free claim")
                requirements.append(f"up to ${limit:.2f}")
                return finish(
                    f"I couldn’t verify a {name} "
                    + " ".join(requirements)
                    + " with all your saved filters. Which requirement should we change?",
                    action="clarify",
                    outfit={"spec": spec},
                )
            if swap:
                return finish(
                    f"I couldn’t find replacement {name} in {swap['color']} with the other pieces and budget unchanged. Would another color work?",
                    outfit=previous,
                    action="clarify",
                )
            return finish(
                f"I couldn’t verify a suitable {name} option within that total. Should we try a different item or budget?",
                outfit={"spec": spec},
            )
        pools.append(pool)
    choice = choose(pools, cap)
    if not choice:
        if not swap and sum(min(price_in_usd(r) for r in pool) for pool in pools) <= cap:
            return finish(
                "I couldn’t put together a consistent set from those listings. Which department should I look in?",
                action="clarify",
                outfit={"spec": spec},
            )
        if swap:
            return finish(
                "I couldn’t match that change to the rest of the outfit. I kept your original picks. Would you like another color?",
                outfit=previous,
                action="clarify",
            )
        return finish(
            "I couldn’t fit all those items into your budget from the options I checked. Would you like to change the total or drop an item?",
            outfit={"spec": spec},
        )
    _, total, rows = choice
    picked = {
        "build_id": str(result["build_id"]),
        "spec": spec,
        "ids": [r["product_id"] for r in rows],
        "prices": [str(price_in_usd(r)) for r in rows],
        "total": f"{total:.2f}",
    }
    lines = [
        f"{name.capitalize()} · {row['title'][:105]} · ${price_in_usd(row):.2f}"
        for name, row in zip(names, rows, strict=True)
    ]
    intro = (
        "For your " + spec["occasion"] + ", I’d start here."
        if spec["occasion"]
        else "Here’s a combination within your budget."
    )
    if spec.get("dress_code"):
        intro = f"For a {spec['dress_code']} first day, I’d start here."
    if workwear:
        details = list(dict.fromkeys(detail for row in rows if (detail := work_detail(row)[1])))
        if len(details) >= 2:
            intro += f" I’d pair {details[0]} with {details[1]} for a polished look."
    if swap:
        intro = (
            f"I changed only the {names[swap_index]} to {swap['color']} and kept the other pieces."
        )
    if (
        swap
        and re.search(r"\b(?:sneakers?|trainers?)\b", rows[swap_index]["title"], re.I)
        and workwear
    ):
        intro += " These are sneakers, so check that your office allows them."
    lines.append(
        f"Total ${total:.2f} · ${Decimal(spec['budget']) - total:.2f} left before demo shipping and discounts. Prices are historical USD and availability is simulated. Check sizes and colors before checkout. Say “save this combination” or give me a new total."
    )
    return finish(intro + "\n" + "\n".join(lines), outfit=picked)
