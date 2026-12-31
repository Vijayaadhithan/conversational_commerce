"""Unified action router: execute natural-language cart, profile, memory, advice, outfit & consult plans."""

import asyncio
import re
from decimal import Decimal

from app.choice_memory import execute_memory_action, live_choices
from app.commerce_consult import consultative_answer
from app.commerce_feedback import focus_products, rejected_ids
from app.commerce_memory import unified_memory_summary
from app.commerce_models import Change, IntentPlan
from app.commerce_text import normalized, reference_positions
from app.demo_orders import demo_turn
from app.portal_shop import allowed_sections, get_shop, owned_shop_chat, price_in_usd
from app.sales_advice import pick
from app.sales_cart import remove_priciest, update_saved_products
from app.sales_decision import listing_rating
from app.sales_journey import shopping_bundle
from app.sales_requests import SalesMessage
from app.sales_results import displayed_products, latest_saved
from app.sales_selection import eligible_for_advice
from app.shopper_profile import profile_reply, validate_profile_updates

UNIFIED_INTENTS = frozenset({"consult", "cart_action", "profile_memory", "outfit_plan", "advice"})


def _cart_clarification(reply):
    return {"commerce": {"action": "clarify", "reply": reply, "products": [], "search": None}}


def _requested_operation(kind, message):
    """A planner proposal alone cannot authorize a cart or wishlist change."""
    text = normalized(message)
    if re.search(r"\b(?:don['’]?t|do not|not|never|cancel|avoid|without|no longer)\b", text):
        return False
    if re.search(r"\b(?:remove|delete|take .+ out)\b", text) and kind != "remove_cart":
        return False
    if re.search(
        r"\b(?:how (?:to|do i)|what if|what happens if|should i|what['’]?s (?:on|in))\b", text
    ):
        return False
    wishlist = re.search(r"\b(?:wish ?list|save|keep|hold|bookmark|set aside|for later)\b", text)
    if kind == "save_wishlist":
        return bool(wishlist)
    if kind == "add_cart":
        return not wishlist and bool(
            re.search(
                r"\b(?:add|put|place|toss|throw|pop|drop|move|stick|send|take|grab|buy)\b", text
            )
        )
    if kind == "checkout":
        return bool(re.search(r"\b(?:check ?out|place (?:my |the )?order|pay)\b", text))
    if kind == "remove_cart":
        return bool(re.search(r"\b(?:remove|drop|take|delete|get rid of)\b", text))
    return False


def _resolve_positions(rows, positions, focus_ids=()):
    if positions:
        chosen = []
        for pos in positions:
            match = next(
                (
                    row
                    for idx, row in enumerate(rows, 1)
                    if (row.get("display_position") or idx) == pos
                ),
                None,
            )
            if match is None:
                return []
            chosen.append(match)
        return chosen
    if len(focus_ids) == 1:
        focused = [row for row in rows if row["product_id"] in focus_ids]
        if len(focused) == 1:
            return focused
    if len(rows) == 1:
        return rows
    return []


def _handle_cart_action(runtime, record, state, plan, message, identity, *, portal, user_id, body):
    action = plan.assistant_action
    kind = action.kind if action else None
    if not portal or not user_id or body is None:
        return {
            "commerce": {
                "action": "clarify",
                "reply": (
                    "Cart, wishlist, and simulated checkout actions are available in signed-in "
                    "shop chats. Let me know if you’d like to compare or refine these options instead."
                ),
                "products": [],
                "search": None,
            }
        }
    store = runtime.store
    db_url = runtime.product_search.database_url
    cid = record["id"]

    if kind == "view_cart":
        shop = get_shop(store, db_url, user_id)
        count = shop["cart_count"]
        total = shop["subtotal"]
        if not count:
            reply = "Your cart is currently empty ($0.00). Let me know if you’d like to add any of the options we looked at."
        else:
            items_text = "; ".join(
                f"{line['title'][:60]}" + (f" × {line['quantity']}" if line["quantity"] > 1 else "")
                for line in shop["cart"][:6]
            )
            reply = f"You have {count} {'item' if count == 1 else 'items'} in your cart totaling ${total}: {items_text}."
            if any(line["line_total"] is None for line in shop["cart"]):
                reply += " Unavailable or unpriced items are excluded from the subtotal."
        return {
            "commerce": {
                "action": "answer",
                "reply": reply,
                "products": [],
                "search": None,
                "journey_stage": "basket",
            }
        }

    if not _requested_operation(kind, message):
        return _cart_clarification(
            "I haven’t changed anything. Would you like to add an item, save it for later, or just browse?"
        )

    if kind == "checkout":
        synthetic = body.model_copy(update={"message": "checkout"})
        record["_display_message"] = body.message
        try:
            direct = demo_turn(store, db_url, record, synthetic, identity)
        finally:
            record.pop("_display_message", None)
        if direct is not None:
            return {"response": direct}
        return {
            "commerce": {
                "action": "clarify",
                "reply": "Your cart is empty right now. Add an item first, then say checkout whenever you're ready.",
                "products": [],
                "search": None,
            }
        }

    if kind == "remove_cart":
        if re.search(r"\b(?:most expensive|priciest|highest[- ]priced)\b", message, re.I):
            direct = remove_priciest(store, db_url, user_id, record, body, identity)
            return {"response": direct}
        return {
            "commerce": {
                "action": "clarify",
                "reply": "Which item would you like me to remove from your cart? You can name it or ask me to remove the most expensive one.",
                "products": [],
                "search": None,
            }
        }

    operation = "save" if kind == "save_wishlist" else "add"
    positions = (action.positions if action and action.positions else plan.positions) or []
    size = (action.size if action and action.size else "") or ""

    with store.connect() as db:
        reset_id, _ = latest_saved(db, cid, "reset")
        last_id, last = latest_saved(db, cid)
        result_id, snapshot = latest_saved(db, cid, "catalog", reset_id or 0)
        batch_id, _ = latest_saved(db, cid, "batch", reset_id or 0)
        owned_shop_chat(db, user_id, cid, allowed_sections(store, db, user_id))

    if body.result_context and body.result_context.turn_id != result_id:
        return _cart_clarification(
            "That list has changed. Which item from the current results did you mean?"
        )
    if not result_id or not snapshot.get("products") or batch_id != result_id:
        verb = "save to your wishlist" if operation == "save" else "add to your cart"
        return {
            "commerce": {
                "action": "clarify",
                "reply": f"Which product would you like to {verb}? Let’s look up some options first or share an option number from the current list.",
                "products": [],
                "search": None,
            }
        }

    rows = displayed_products(snapshot["products"], body.sales_result_sort)
    focus = (
        [last["sales_focus_id"]]
        if last.get("sales_focus_result") == result_id and last.get("sales_focus_id")
        else []
    )
    if not focus and state.active():
        focus = list(state.active().focused_product_ids)
    stated = reference_positions(message, len(rows))
    if (
        (stated and positions and set(stated) != set(positions))
        or len(set(positions)) != len(positions)
        or len(snapshot.get("groups", [])) > 1
        and (stated or positions)
    ):
        return _cart_clarification(
            "Which item from the current results should I use? Please include its group if numbers repeat."
        )
    chosen = _resolve_positions(rows, stated or positions, focus)
    if not chosen:
        verb = "save" if operation == "save" else "add"
        return {
            "commerce": {
                "action": "clarify",
                "reply": f"Which option number should I {verb}? Give me the option number from the current results.",
                "products": [],
                "search": None,
            }
        }

    ids = [item["product_id"] for item in chosen]
    direct = update_saved_products(
        store,
        db_url,
        user_id,
        record,
        body,
        identity,
        result_id,
        ids,
        [],
        {},
        last_id,
        operation,
        size,
    )
    return {"response": direct}


def _handle_profile_memory(
    runtime, record, state, plan, message, identity, *, portal, user_id, body
):
    action = plan.assistant_action
    kind = action.kind if action else "profile_read"
    store = runtime.store
    db_url = runtime.product_search.database_url
    defaults = record.get("defaults", {})
    memory = record.get("memory")

    if (
        kind == "profile_read"
        or kind == "memory_show"
        and re.search(
            r"\b(?:remember about me|my preferences|my profile|everything you remember)\b",
            message,
            re.I,
        )
    ):
        recent_titles = []
        if memory and memory.get("rows") and portal:
            try:
                examples = live_choices(record, db_url, memory["rows"][:5])
                labels = {
                    "like": "Liked",
                    "dislike": "Disliked",
                    "purchase": "Bought",
                    "save": "Saved",
                }
                recent_titles = [
                    f"{labels.get(e['signal'], e['signal'])}: {row['title'][:60]}"
                    for e, row in examples
                ]
            except Exception:
                recent_titles = []
        reply = unified_memory_summary(state, defaults, memory, recent_titles=recent_titles)
        return {
            "commerce": {
                "action": "answer",
                "reply": reply,
                "products": [],
                "search": None,
                "dialogue_act": "profile",
                "memory_enabled": bool(memory),
            }
        }

    if kind in {"memory_enable", "memory_disable", "memory_show", "memory_recall"}:
        if not portal or not user_id or body is None:
            return {
                "commerce": {
                    "action": "answer",
                    "reply": "Cross-chat shopping memory is available for signed-in shop accounts.",
                    "products": [],
                    "search": None,
                    "dialogue_act": "shopping_memory",
                }
            }
        verb = {
            "memory_enable": "enable",
            "memory_disable": "clear",
            "memory_show": "show",
            "memory_recall": "recall",
        }[kind]
        signal = None
        wanted = None
        when = "last month" if re.search(r"\blast month\b", message, re.I) else None
        if verb == "recall":
            if re.search(r"\b(?:bought|ordered|purchase|order)\b", message, re.I):
                signal = "purchase"
            elif re.search(r"\b(?:saved|wishlist)\b", message, re.I):
                signal = "save"
            elif re.search(r"\b(?:liked|loved|favou?rite)\b", message, re.I):
                signal = "like"
            if action and action.topic:
                wanted = action.topic.strip().lower()
        outcome = execute_memory_action(
            store, db_url, record, body, identity, verb, signal=signal, wanted=wanted, when=when
        )
        if isinstance(outcome, str):
            goal = outcome.removeprefix("Show me ")
            recall_plan = IntentPlan(
                intent="new_task",
                scope="shopping",
                evidence=outcome,
                recommendation_requested=True,
                changes=[Change(field="query", value=goal, evidence=goal)],
            )
            return {"rewrite_search": (outcome, recall_plan)}
        return {"response": outcome}

    if not portal or "defaults" not in record:
        return {
            "commerce": {
                "action": "answer",
                "reply": "I'll keep that in mind for this chat! Saving defaults across future chats is available in signed-in shop accounts.",
                "products": [],
                "search": None,
                "dialogue_act": "profile",
            }
        }

    if kind == "profile_clear":
        command = ("clear", {})
        return {
            "command": command,
            "commerce": {
                "action": "answer",
                "reply": profile_reply(command, {}),
                "products": [],
                "search": None,
                "dialogue_act": "profile",
            },
        }

    if kind == "profile_forget":
        raw = action.memory_fields if action and action.memory_fields else {}
        validated = validate_profile_updates({k: None for k in raw})
        if not validated:
            return {
                "commerce": {
                    "action": "clarify",
                    "reply": "Which saved preference would you like me to forget — for example your size, color, material, skin type, or your whole profile?",
                    "products": [],
                    "search": None,
                    "dialogue_act": "profile",
                }
            }
        command = ("forget", validated)
        return {
            "command": command,
            "commerce": {
                "action": "answer",
                "reply": profile_reply(command, defaults),
                "products": [],
                "search": None,
                "dialogue_act": "profile",
            },
        }

    # profile_save
    raw = action.memory_fields if action and action.memory_fields else {}
    validated = {k: v for k, v in validate_profile_updates(raw).items() if v is not None}
    if not validated:
        return {
            "commerce": {
                "action": "clarify",
                "reply": (
                    "What preference would you like me to save for future chats? I can remember "
                    "things like your clothing or shoe size, fit, favorite colors or fabrics, "
                    "skin or hair type, fragrance-free preference, or style."
                ),
                "products": [],
                "search": None,
                "dialogue_act": "profile",
            }
        }
    command = ("save", validated)
    return {
        "command": command,
        "commerce": {
            "action": "answer",
            "reply": profile_reply(command, {**defaults, **validated}),
            "products": [],
            "search": None,
            "dialogue_act": "profile",
        },
    }


def _handle_advice(state, record, plan, body):
    action = plan.assistant_action
    kind = action.kind if action else "advice_hesitation"
    task = state.active()
    if not task or not task.shown:
        return {
            "commerce": {
                "action": "clarify",
                "reply": "I don't have any options up yet to weigh in on. Tell me what you're shopping for and I'll find a few to compare.",
                "products": [],
                "search": None,
                "journey_stage": "discovery",
            }
        }
    sort = body.sales_result_sort if body is not None else record.get("sales_result_sort")
    rows = displayed_products(task.shown, sort)
    rejected = set(rejected_ids(task))
    eligible = [
        (i, row)
        for i, row in enumerate(rows, 1)
        if row["product_id"] not in rejected and eligible_for_advice(row)
    ]
    prices = sorted(
        ((price_in_usd(row), i, row) for i, row in eligible if price_in_usd(row) is not None),
        key=lambda x: x[:2],
    )
    prefs = {} if task.recipient else record.get("defaults", {})

    if kind == "advice_pick":
        selected = pick(task, rows, prefs)
        if selected:
            winner, reply = selected
            focus_products(task, [winner])
            return {
                "commerce": {
                    "action": "answer",
                    "reply": reply,
                    "products": [winner],
                    "search": task.last_search,
                    "journey_stage": "decision",
                    "guidance_topic": "pick",
                    "sales_focus_id": winner["product_id"],
                },
                "allow_natural": True,
            }
        return {
            "commerce": {
                "action": "clarify",
                "reply": "None of these stand out cleanly yet. What matters most to you right now — price, style, or a specific feature?",
                "products": [],
                "search": None,
                "journey_stage": "decision",
            }
        }

    if kind == "advice_value":
        rated = [
            item
            for item in prices
            if (listing_rating(item[2]) or 0) >= 4
            and ((item[2].get("rating") or {}).get("count") or 0) >= 10
        ]
        if not prices:
            reply = "I don't have enough price data on these options to call a clear best value."
            return {
                "commerce": {
                    "action": "answer",
                    "reply": reply,
                    "products": rows[:3],
                    "search": task.last_search,
                    "journey_stage": "decision",
                    "guidance_topic": "value",
                },
                "allow_natural": True,
            }
        price, pos, winner = (rated or prices)[0]
        focus_products(task, [winner])
        reason = (
            "the lowest listed price with at least 4 stars and 10 ratings"
            if rated
            else "the lowest listed price among the eligible options"
        )
        reply = f"For overall value, I'd look at option {pos} at ${price:.2f} — it has {reason}. Prices are historical USD."
        return {
            "commerce": {
                "action": "answer",
                "reply": reply,
                "products": [winner],
                "search": task.last_search,
                "journey_stage": "decision",
                "guidance_topic": "value",
                "sales_focus_id": winner["product_id"],
            },
            "allow_natural": True,
        }

    if kind == "advice_price":
        reply = "What price range feels comfortable? I'll keep your other preferences and find options that fit."
        if prices:
            price, pos, _ = prices[0]
            reply = (
                f"Option {pos} is the lowest listed price here at ${price:.2f} (historical USD). "
                + reply
            )
        return {
            "commerce": {
                "action": "clarify",
                "reply": reply,
                "products": [],
                "search": None,
                "journey_stage": "decision",
                "guidance_topic": "price",
            }
        }

    if kind == "advice_fit":
        sizes = []
        for i, row in eligible:
            values = list(
                dict.fromkeys(
                    str(v["options"]["size"])
                    for v in (row.get("demo_inventory") or {}).get("variants", [])
                    if v.get("quantity", 0) > 0 and v.get("options", {}).get("size")
                )
            )
            if values:
                sizes.append(f"option {i} in {', '.join(values[:5])}")
            if len(sizes) == 2:
                break
        if sizes:
            reply = (
                "Demo stock shows "
                + " and ".join(sizes)
                + ". Fit can vary by brand, so checking the size chart helps — what size do you usually wear?"
            )
        else:
            reply = "I can check listed sizes for you, though fit can vary by brand. What size do you usually wear?"
        return {
            "commerce": {
                "action": "clarify",
                "reply": reply,
                "products": [],
                "search": None,
                "journey_stage": "decision",
                "guidance_topic": "fit",
            }
        }

    if kind == "advice_quality":
        rated = [
            (listing_rating(row), row["rating"]["count"], i, row)
            for i, row in eligible
            if listing_rating(row) and (row["rating"].get("count") or 0) >= 10
        ]
        if rated:
            stars, count, pos, winner = max(rated)
            focus_products(task, [winner])
            reply = (
                f"Option {pos} has the strongest customer feedback here at {stars}/5 from {count:,} ratings, "
                "though ratings alone can't guarantee long-term durability. Are there specific materials or details you want me to check?"
            )
            return {
                "commerce": {
                    "action": "answer",
                    "reply": reply,
                    "products": [winner],
                    "search": task.last_search,
                    "journey_stage": "decision",
                    "guidance_topic": "quality",
                },
                "allow_natural": True,
            }
        return {
            "commerce": {
                "action": "clarify",
                "reply": "These listings don't have enough rating history to judge durability on their own. Is there a specific fabric, ingredient, or feature you'd like me to filter for?",
                "products": [],
                "search": None,
                "journey_stage": "decision",
                "guidance_topic": "quality",
            }
        }

    if kind == "advice_style":
        reply = "Totally fair — what would you tweak about the look? A preferred color, material, or vibe (like simpler or more dressed up) will help me narrow it down."
        return {
            "commerce": {
                "action": "clarify",
                "reply": reply,
                "products": [],
                "search": None,
                "journey_stage": "decision",
                "guidance_topic": "style",
            }
        }

    # advice_hesitation (default)
    focus = (
        "the fit, the style, or the price"
        if state.storefront_id in {"clothing", "footwear"}
        else "the features, the look, or the price"
    )
    return {
        "commerce": {
            "action": "clarify",
            "reply": f"No rush at all! Is it {focus} that's giving you pause? I can compare two options or look for alternatives whenever you're ready.",
            "products": [],
            "search": None,
            "journey_stage": "decision",
            "guidance_topic": "hesitation",
        }
    }


def _handle_outfit_plan(runtime, record, state, plan, identity, *, portal, body):
    action = plan.assistant_action
    occasion = (
        action.occasion if action and action.occasion else ""
    ) or state.session_brief.occasion
    items = [i.strip().lower() for i in (action.items if action else []) if i.strip()]
    budget = (action.total_budget if action and action.total_budget else "") or ""

    if occasion:
        state.session_brief.occasion = occasion[:160]
    if budget:
        clean_amount = budget.lstrip("$").strip()
        try:
            if Decimal(clean_amount) > 0:
                state.session_brief.session_budget = f"${clean_amount} total"
        except Exception:
            clean_amount = ""
    else:
        clean_amount = ""

    if portal and body is not None and len(items) >= 2 and clean_amount:
        joined = (
            " and ".join(items) if len(items) == 2 else ", ".join(items[:-1]) + " and " + items[-1]
        )
        for_event = f" for my {occasion}" if occasion else ""
        synthetic_msg = f"{joined}{for_event} up to ${clean_amount} total"
        synthetic_body = SalesMessage(
            message=synthetic_msg,
            result_context=body.result_context,
            sales_result_sort=body.sales_result_sort,
        )
        record["_display_message"] = body.message
        try:
            direct = shopping_bundle(
                runtime.store, runtime.product_search, record, synthetic_body, identity
            )
        finally:
            record.pop("_display_message", None)
        if direct is not None:
            return {"response": direct}

    event_label = f" for your {occasion}" if occasion else ""
    if not items:
        reply = (
            f"I'd love to help put an outfit together{event_label}! "
            "Which pieces are you thinking of — for example a shirt and trousers, or a dress and jacket (with or without shoes)?"
        )
    elif not clean_amount:
        joined = " and ".join(items)
        reply = f"Got it — {joined}{event_label}. What total budget in USD would you like to stay within?"
    else:
        reply = (
            f"I can help build a coordinated look{event_label} within ${clean_amount}. "
            "Which main piece would you like to start with first?"
        )
    return {
        "commerce": {
            "action": "clarify",
            "reply": reply,
            "products": [],
            "search": None,
            "journey_stage": "discovery",
            **({"shopping_occasion": occasion} if occasion else {}),
        }
    }


async def execute_unified_plan(
    runtime,
    chat,
    record,
    state,
    plan,
    message,
    dialogue,
    identity,
    *,
    portal=False,
    user_id=None,
    body=None,
    timings=None,
):
    """Execute unified LLM intents (consult, cart_action, profile_memory, advice, outfit_plan)."""
    if plan.intent not in UNIFIED_INTENTS:
        return None

    if plan.intent == "consult":
        topic = plan.assistant_action.topic if plan.assistant_action else None
        reply, suggested_search, gen_meta, usage = await consultative_answer(
            chat,
            state,
            message,
            dialogue,
            defaults=record.get("defaults"),
            topic=topic,
            timings=timings,
        )
        state.turns += 1
        return {
            "commerce": {
                "action": "consult",
                "reply": reply,
                "products": [],
                "search": None,
                "journey_stage": "consultation",
                "answer_generation": gen_meta,
                **({"suggested_search": suggested_search} if suggested_search else {}),
            },
            "inference": usage,
        }

    if plan.intent == "cart_action":
        return await asyncio.to_thread(
            _handle_cart_action,
            runtime,
            record,
            state,
            plan,
            message,
            identity,
            portal=portal,
            user_id=user_id,
            body=body,
        )

    if plan.intent == "profile_memory":
        return await asyncio.to_thread(
            _handle_profile_memory,
            runtime,
            record,
            state,
            plan,
            message,
            identity,
            portal=portal,
            user_id=user_id,
            body=body,
        )

    if plan.intent == "advice":
        result = _handle_advice(state, record, plan, body)
        state.turns += 1
        return result

    if plan.intent == "outfit_plan":
        result = await asyncio.to_thread(
            _handle_outfit_plan,
            runtime,
            record,
            state,
            plan,
            identity,
            portal=portal,
            body=body,
        )
        if "commerce" in result:
            state.turns += 1
        return result

    return None
