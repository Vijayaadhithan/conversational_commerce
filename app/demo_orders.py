"""Explicit, account-scoped simulated checkout. No external payment or fulfillment."""

import json
import re
import secrets
import time
from decimal import ROUND_HALF_UP, Decimal

from app.choice_memory import remember
from app.portal_shop import allowed_sections, get_shop, record_shop_event
from app.portal_shop_chat import store_reply
from app.request_runtime import check_deadline
from app.sales_results import latest_saved

DAY = 86400
POLICY = "Demo orders get 10% off at $75, free shipping from $50 before discounts ($5 otherwise), and simulated delivery in 3 days. Return a complete demo order within 30 days of delivery for a simulated refund."
CHECKOUT = re.compile(
    r"(?:please )?(?:(?:i(?:'d| would) like to|i want to|i(?:'m| am) ready to|let's|can i|can we|ready to) )?"
    r"(?:(?:proceed|go) to )?"
    r"(?:check ?out(?: (?:my |the )?cart)?|place (?:my |the |a |an )?(?:demo )?order|buy (?:my |the )?cart)"
)
CONFIRM = re.compile(
    r"(?:(?:yes|ok|okay|sure)[, ]+)?(?:please )?confirm (?:my |the |this )?demo order(?: please)?"
)
ORDER = re.compile(
    r"(?:(?:can|could|would) you (?:please )?|please )?"
    r"(?P<verb>track|where is|where[’']s|show|cancel|return|refund|check)"
    r"(?:(?: (?:my|the|last|latest))* (?:demo )?(?:orders?|package|order status)(?: #?(?P<id>[a-f0-9]{10}))?| #(?P<bare_id>[a-f0-9]{10}))"
)
SUPPORT = re.compile(
    r"(?:can i |let me |i want to |please )?(?:talk to|speak (?:to|with)|contact|connect me (?:to|with)) (?:a |an |your )?(?:real |human )?(?:human|person|agent|salesperson|support|customer service)"
)
OFFERS = re.compile(
    r"(?:(?:do you (?:have|offer)|are there|can i get|what are|what is|what[’']s) )?"
    r"(?:(?:any|the|your|a) )?(?:discounts?|deals?|promos?|promotions?|offers?|free shipping|coupons?|demo (?:shipping|delivery|discounts?|promotions?|returns?|offers?|policy)|shipping (?:cost|fees)|delivery time|return window|discount policy)(?: (?:today|available|on my cart|for my cart|right now))?"
)


def quote(cart):
    subtotal = sum((Decimal(row["line_total"]) for row in cart), Decimal(0))
    discount = (
        (subtotal * Decimal("0.10")).quantize(Decimal(".01"), rounding=ROUND_HALF_UP)
        if subtotal >= 75
        else Decimal(0)
    )
    shipping = Decimal(0 if subtotal >= 50 else 5)
    return {
        **{
            key: format(amount, ".2f")
            for key, amount in (
                ("subtotal", subtotal),
                ("discount", discount),
                ("shipping", shipping),
                ("total", subtotal - discount + shipping),
            )
        },
        "items": [
            {
                key: row[key]
                for key in (
                    "storefront",
                    "product_id",
                    "sku",
                    "title",
                    "options",
                    "quantity",
                    "unit_price",
                    "line_total",
                )
            }
            for row in cart
        ],
    }


def status(order, now):
    if order["status"] != "placed":
        return order["status"]
    days = (now - order["created_at"]) // DAY
    return "delivered" if days >= 3 else "in transit" if days >= 1 else "processing"


def demo_turn(store, url, record, body, identity):
    text = body.message.replace("’", "'").casefold().strip(" .?!\n")
    checkout = CHECKOUT.fullmatch(text)
    confirm = bool(CONFIRM.fullmatch(text))
    request = ORDER.fullmatch(text)
    support = SUPPORT.fullmatch(text)
    offers = OFFERS.fullmatch(text)
    if not (checkout or confirm or request or support or offers):
        return None
    owner = record["owner_id"]
    cid = record["id"]
    # No network calls in the SQLite write transaction.
    cart = get_shop(store, url, owner)["cart"] if checkout or confirm or offers else []
    with store.connect() as db:
        db.execute("BEGIN IMMEDIATE")
        store.check_commit_access(db, cid)
        allowed = allowed_sections(store, db, owner)
        check_deadline()
        now = int(time.time())

        def answer(reply, **metadata):
            return store_reply(
                store,
                db,
                record,
                body,
                identity,
                reply,
                {
                    "action": "answer",
                    "answer_source": "simulated_demo_service",
                    "simulated": True,
                    **metadata,
                },
            )

        if support:
            task = record.get("shopping_state") or {}
            goals = [item["query"] for item in task.get("tasks", []) if item.get("query")]
            summary = ", ".join(goals[-3:]) or "my shopping request"
            return answer(
                "There’s no live agent in this demo. Here’s a note you can share with a salesperson.\n\nI’d like help with "
                + summary
                + ". Please check the available options and current prices.",
                handoff_note=True,
            )
        if offers:
            if not cart or any(row["line_total"] is None for row in cart):
                return answer(POLICY)
            receipt = quote(cart)
            subtotal = Decimal(receipt["subtotal"])
            savings = (
                f"Your demo cart already qualifies for ${receipt['discount']} off."
                if subtotal >= 75
                else f"Your demo cart is ${75 - subtotal:.2f} away from the 10% discount."
            )
            return answer(
                f"{savings} Shipping is ${receipt['shipping']}, bringing the total to ${receipt['total']}. "
                + POLICY
            )
        if request:
            order_id = request["id"] or request["bare_id"]
            orders = db.execute(
                "SELECT * FROM portal_demo_orders WHERE user_id=? AND (? IS NULL OR id=?) ORDER BY created_at DESC,rowid DESC LIMIT 50",
                (owner, order_id, order_id),
            ).fetchall()
            visible = [
                o
                for o in orders
                if all(i["storefront"] in allowed for i in json.loads(o["receipt"])["items"])
            ]
            if not visible:
                return answer(
                    "I couldn’t find a demo order for this account. Say “checkout” to review your cart."
                )
            verb = request["verb"]
            if verb in {"cancel", "return", "refund"}:
                if not order_id or verb == "refund":
                    return answer(
                        f"To change an order, include its number. For example, “{('cancel' if verb == 'cancel' else 'return')} demo order #{visible[0]['id']}”. "
                        + POLICY
                    )
                order = visible[0]
                current = status(order, now)
                if verb == "cancel" and current == "processing":
                    result = "cancelled"
                elif (
                    verb == "return"
                    and current == "delivered"
                    and now < order["created_at"] + 33 * DAY
                ):
                    result = "returned"
                else:
                    return answer(
                        f"Demo order #{order['id']} is {current}. Cancellation is available before dispatch. "
                        + POLICY
                    )
                db.execute(
                    "UPDATE portal_demo_orders SET status=? WHERE id=? AND user_id=?",
                    (result, order["id"], owner),
                )
                db.execute(
                    "DELETE FROM portal_choice_memory WHERE user_id=? AND order_id=?",
                    (owner, order["id"]),
                )
                return answer(
                    f"Demo order #{order['id']} {result}. Simulated refund of ${json.loads(order['receipt'])['total']}. No money moved.",
                    demo_order_id=order["id"],
                    order_status=result,
                )
            lines = []
            for order in visible[: 5 if "orders" in text else 1]:
                receipt = json.loads(order["receipt"])
                current = status(order, now)
                eta = max(0, 3 - (now - order["created_at"]) // DAY)
                detail = (
                    f", estimated delivery in {eta} day{'s' if eta != 1 else ''}"
                    if current in {"processing", "in transit"}
                    else ""
                )
                lines.append(f"Demo order #{order['id']} · ${receipt['total']} · {current}{detail}")
            return answer(
                "\n".join(lines),
                demo_order_id=visible[0]["id"],
                order_status=status(visible[0], now),
            )
        if not cart:
            return answer(
                "Your demo cart is empty. Add an item and choose its variant before checkout."
            )
        if any(item["line_total"] is None for item in cart):
            return answer(
                "One of those items is unavailable at the requested quantity. Please update your cart before checkout."
            )
        actual = {
            (row["product_id"], row["sku"], row["storefront"], row["quantity"])
            for row in db.execute(
                "SELECT * FROM portal_shop_items WHERE user_id=? AND sku<>''", (owner,)
            )
            if row["storefront"] in allowed
        }
        if actual != {
            (row["product_id"], row["sku"], row["storefront"], row["quantity"]) for row in cart
        }:
            return answer("Your cart changed. Say “checkout” to review the new total.")
        receipt = quote(cart)
        if not confirm:
            lines = []
            for line in cart[:8]:
                options = ", ".join(str(v) for v in line["options"].values() if v)
                variant = f" ({options})" if options else ""
                lines.append(
                    f"{line['quantity']} × {line['title'][:80]}{variant} · ${line['line_total']}"
                )
            summary = "\n".join(lines)
            if len(cart) > 8:
                summary += (
                    f"\nPlus {len(cart) - 8} more lines. Review the full cart before confirming."
                )
            return answer(
                f"Demo checkout · historical USD prices\n{summary}\nSubtotal ${receipt['subtotal']} · discount ${receipt['discount']} · shipping ${receipt['shipping']}\nTotal ${receipt['total']}. Simulated delivery in 3 days. No payment or shipment. Say “confirm demo order” to place it.",
                demo_quote=receipt,
                quoted_at=now,
            )
        _, last = latest_saved(db, cid)
        if last.get("demo_quote") != receipt or not 0 <= now - last.get("quoted_at", 0) < 900:
            return answer(
                "Please say “checkout” to review the current cart and total before confirming."
            )
        oid = secrets.token_hex(5)
        db.execute(
            "INSERT INTO portal_demo_orders(id,user_id,created_at,status,receipt) VALUES(?,?,?,'placed',?)",
            (oid, owner, now, json.dumps(receipt)),
        )
        for line in receipt["items"]:
            remember(db, owner, line["storefront"], line["product_id"], "purchase", order_id=oid)
            db.execute(
                "DELETE FROM portal_shop_items WHERE user_id=? AND product_id=? AND sku=?",
                (owner, line["product_id"], line["sku"]),
            )
            record_shop_event(db, owner, cid, "remove", line)
        return answer(
            f"Demo order #{oid} placed for ${receipt['total']}. No payment or real shipment. Say “track my order” for updates or “cancel demo order #{oid}” before dispatch.",
            action="basket",
            demo_order_id=oid,
            order_status="processing",
        )
