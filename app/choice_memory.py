"""Opt-in cross-chat choices. Keep identifiers, never free-form preference inferences."""

import re
from collections import Counter
from datetime import datetime, timedelta, timezone
from uuid import uuid4

from fastapi import HTTPException

from app.commerce_text import normalized, product_mentions
from app.listing_quality import CHILD, title_product_type
from app.portal_shop import load_shop_products
from app.portal_shop_chat import store_reply

CONTROL = re.compile(
    r"(?:please )?(?P<verb>enable|turn on|disable|turn off|clear|forget|delete|show|review|check)(?: my)? (?:shopping|behavioral|behavioural) memory"
)
RECALL = re.compile(
    r"(?:(?:can|could) you )?(?:show me |find me |i want |i'd like |recommend )?"
    r"(?:something|more|other options) (?:similar to|like) "
    r"(?:(?:my )?(?:last|previous) (?:demo )?(?P<source>purchase|order|favorite|favourite|wishlist item)|"
    r"(?:what|the (?P<kind>[a-z -]{2,22})) i (?P<action>bought|liked|saved)(?: (?P<when>last time|last month|before|previously))?)"
)
OTHER = re.compile(
    r"\b(gift|present|for (?:my|our|a friend|someone)|kids?|children|baby|boys?|girls?|wife|husband|dad|mom|mother|father|son|daughter|brother|sister)\b",
    re.I,
)


def generation(db, owner):
    row = db.execute(
        "SELECT generation FROM portal_memory_consent WHERE user_id=?", (owner,)
    ).fetchone()
    return row[0] if row else None


def remember(db, owner, scope, pid, signal, cid=None, order_id=None):
    if not generation(db, owner):
        return
    db.execute(
        "DELETE FROM portal_choice_memory WHERE user_id=? AND created_at<unixepoch()-90*86400",
        (owner,),
    )
    if signal in {"unsave", "move", "save"}:
        db.execute(
            "DELETE FROM portal_choice_memory WHERE user_id=? AND product_id=? AND signal='save'",
            (owner, pid),
        )
        if signal != "save":
            return
    if signal in {"like", "dislike"}:
        db.execute(
            "DELETE FROM portal_choice_memory WHERE user_id=? AND product_id=? AND signal IN ('like','dislike')",
            (owner, pid),
        )
    db.execute(
        "INSERT INTO portal_choice_memory(user_id,storefront,product_id,signal,conversation_id,order_id) VALUES (?,?,?,?,?,?)",
        (owner, scope, pid, signal, str(cid) if cid else None, order_id),
    )
    db.execute(
        """DELETE FROM portal_choice_memory WHERE user_id=? AND id IN
        (SELECT id FROM portal_choice_memory WHERE user_id=? ORDER BY id DESC LIMIT -1 OFFSET 60)""",
        (owner, owner),
    )


def read_choices(db, owner, scope):
    token = generation(db, owner)
    if not token:
        return None
    rows = db.execute(
        """SELECT product_id,signal,created_at,order_id FROM portal_choice_memory
        WHERE user_id=? AND storefront=? AND created_at>=unixepoch()-90*86400 ORDER BY id DESC""",
        (owner, scope),
    )
    return {"token": token, "rows": [dict(row) for row in rows]}


def check_consent(db, record):
    memory = record.get("memory")
    if memory and generation(db, record["owner_id"]) != memory["token"]:
        raise HTTPException(409, "Shopping memory changed. Please try again.")


def learn_feedback(db, record, state, message):
    check_consent(db, record)
    task = state.active()
    if not task or not task.feedback or task.recipient or OTHER.search(message):
        return
    old = next(
        (x for x in (record["shopping_state"] or {}).get("tasks", []) if x["id"] == task.id), {}
    )
    if len(task.feedback) <= len(old.get("feedback", [])):
        return
    item = task.feedback[-1]
    if not re.search(
        r"\b(?:like|love|dislike|hate|reject|don.t want|not my style)\b", message, re.I
    ):
        return
    for pid in item.product_ids:
        remember(db, record["owner_id"], state.storefront_id, pid, item.sentiment, record["id"])


def kind(row):
    family = row["category"]["family"]
    title = re.sub(r"\bdress[ -](?=shirts?|pants?|shoes?)", "", row["title"], flags=re.I)
    word = title_product_type(title, family)
    if not word:
        return None
    matches = product_mentions(word)
    if len(matches) == 1 and matches[0][2] == family and matches[0][1] == len(word):
        return normalized(matches[0][3])
    return None


def traits(row):
    result = set()
    for name in ("color", "material", "style", "brand"):
        value = (row.get("brand") if name == "brand" else row.get("attributes", {}).get(name)) or {}
        text = value.get("value") if isinstance(value, dict) else None
        if isinstance(text, str) and re.fullmatch(r"[\w &/-]{2,36}", text):
            result.add((name, normalized(text)))
    return result


def live_choices(record, url, rows):
    products = load_shop_products(url, {r["product_id"] for r in rows}, include_category=True)
    return [
        (r, products[r["product_id"]][1])
        for r in rows
        if r["product_id"] in products and products[r["product_id"]][0] == record["storefront_id"]
    ]


def memory_turn(store, url, record, body, identity):
    text = normalized(body.message).strip(" .?!")
    control, recall = CONTROL.fullmatch(text), RECALL.fullmatch(text)
    if not (control or recall):
        return None
    owner, cid = record["owner_id"], record["id"]
    memory = record.get("memory")
    rows = memory["rows"] if memory else []
    action = control["verb"] if control else "recall"
    reply = None
    if recall and memory:
        signal = {"liked": "like", "saved": "save", "bought": "purchase"}.get(recall["action"])
        if not signal:
            signal = {"purchase": "purchase", "order": "purchase", "wishlist item": "save"}.get(
                recall["source"], "like"
            )
        source = [r for r in rows if r["signal"] == signal]
        if recall["when"] == "last month":
            end = datetime.now(timezone.utc).replace(
                day=1, hour=0, minute=0, second=0, microsecond=0
            )
            start = (end - timedelta(days=1)).replace(day=1)
            source = [r for r in source if start.timestamp() <= r["created_at"] < end.timestamp()]
        wanted = recall["kind"]
        if not wanted and source:
            source = (
                [r for r in source if r["order_id"] == source[0]["order_id"]]
                if signal == "purchase"
                else source[:1]
            )
        candidates = {}
        for entry, row in live_choices(record, url, source):
            goal = kind(row)
            if goal and (not wanted or goal.rstrip("s") == wanted.rstrip("s")):
                candidates.setdefault(entry["product_id"], (goal, row))
                if wanted:
                    break
        if len(candidates) == 1:
            pid, (goal, row) = next(iter(candidates.items()))
            record["anchor"] = row
            return "Show me " + goal
        if len(candidates) > 1:
            names = ", ".join(dict.fromkeys(goal for goal, _ in candidates.values()))
            reply = f"Which item from that order should I match? I can check {names}. Try “something like the shirt I bought”."
        else:
            reply = "I couldn’t identify a matching item from your recent choices in this section. Which product should I look for?"
    if action in {"show", "review", "check"} and memory:
        labels = {
            "like": "Liked",
            "dislike": "Disliked",
            "purchase": "Demo purchase",
            "save": "Saved",
        }
        examples = live_choices(record, url, rows[:8])
        reply = (
            "Shopping memory is on. Recent choices in this section include"
            if examples
            else "Shopping memory is on. I have no recent matching items in this section."
        )
        for entry, row in examples:
            reply += f"\n{labels[entry['signal']]} · {row['title'][:90]}"
        reply += "\nSay “clear shopping memory” to erase learned choices across sections and turn it off."
    with store.connect() as db:
        db.execute("BEGIN IMMEDIATE")
        store.check_commit_access(db, cid)
        if action in {"enable", "turn on"}:
            db.execute(
                "INSERT OR IGNORE INTO portal_memory_consent VALUES (?,?)", (owner, uuid4().hex)
            )
            reply = "Shopping memory is on for this account. I’ll use new likes, dislikes, wishlist saves and demo purchases across chats for up to 90 days. Say “show my shopping memory” to review or “clear shopping memory” to erase it."
        elif action in {"disable", "turn off", "clear", "forget", "delete"}:
            db.execute("DELETE FROM portal_memory_consent WHERE user_id=?", (owner,))
            reply = "Shopping memory is off. I erased learned choices across sections. Your chats, orders, wishlist and explicitly saved preferences are unchanged."
        else:
            check_consent(db, record)
            if not memory:
                reply = "Shopping memory is off. Say “turn on shopping memory” to use future likes, dislikes, wishlist saves and demo purchases across chats."
        return store_reply(
            store,
            db,
            record,
            body,
            identity,
            reply,
            {
                "action": "answer",
                "dialogue_act": "shopping_memory",
                "memory_enabled": bool(generation(db, owner)),
            },
        )


def prepare_choices(record, request, message, url):
    """Use soft preferences only on simple requests. Never override explicit filters."""
    memory = record.get("memory")
    anchor = record.get("anchor")
    if not memory or not memory["rows"] or request.filters.storefront_id != record["storefront_id"]:
        return None
    if not anchor and (
        OTHER.search(message)
        or request.filters.audience in {"baby", "newborn"}
        or request.concerns
        or request.avoid_terms
        or not re.fullmatch(
            r"(?:(?:please|can you|could you|show me|find me|find|recommend|i need|i want|some|a|an) )*"
            + re.escape(normalized(request.product_goal))
            + r"(?: (?:under|up to|below) \$?\d+(?:\.\d+)?)?",
            normalized(message).strip(" .!?"),
        )
    ):
        return None
    signals = {}
    for entry in memory["rows"]:
        signals.setdefault(entry["product_id"], entry["signal"])
    avoid = {pid for pid, s in signals.items() if s == "dislike"}
    if anchor:
        return avoid | {anchor["product_id"]}, traits(anchor), set()
    examples = live_choices(
        record, url, [{"product_id": pid} for pid, s in signals.items() if s != "dislike"][:16]
    )
    target = normalized(request.product_goal).rstrip("s")
    matching = [
        r
        for _, r in examples
        if (kind(r) or "").rstrip("s") == target and not re.search(CHILD, r["title"], re.I)
    ]
    common = Counter(value for row in matching for value in traits(row))
    return (
        avoid,
        {value for value, n in common.items() if n >= 2},
        {r["product_id"] for r in matching if signals[r["product_id"]] in {"like", "save"}},
    )


def personalize(result, choices, *, anchor=None):
    if not choices:
        return result
    avoid, preferred, liked = choices
    rows = [r for r in result["results"] if r["product_id"] not in avoid]

    # A broad match such as "sock" should not promote infant socks for an
    # adult reference. Prefer a consistent audience without inventing a filter.
    def priority(row):
        quality = row.get("listing_quality") or {}
        if (
            any(quality.get(k) for k in ("cautions", "contradicted_concerns", "feedback_conflicts"))
            or (
                anchor
                and bool(re.search(CHILD, row["title"], re.I))
                != bool(re.search(CHILD, anchor["title"], re.I))
            )
            or (row.get("demo_inventory") or {}).get("quantity") == 0
        ):
            return -1
        return len(preferred & traits(row)) + int(row["product_id"] in liked)

    ranked = sorted(rows, key=priority, reverse=True) if preferred or liked else rows
    if ranked and priority(ranked[0]) > 0:
        return {**result, "results": ranked, "memory_match": True}
    return {**result, "results": ranked if anchor else rows}
