"""Answer store service questions using the demo's actual capabilities and catalog."""

import re

import psycopg
from fastapi import HTTPException

from app.catalog import CatalogError
from app.commerce_feedback import PINNED_PRODUCTS, has_product_reference, resolved_products
from app.commerce_models import shopping_state_for
from app.commerce_text import product_mentions
from app.demo_inventory import inventory_question, inventory_reply
from app.demo_orders import POLICY
from app.portal_shop import load_shop_products
from app.portal_shop_chat import store_reply
from app.request_runtime import check_deadline
from app.sales_cart import size_variants
from app.sales_requests import SIZE
from app.sales_results import displayed_products, latest_saved

SERVICE_REQUEST = re.compile(
    r"^(?:(?:please|hey|hi)[, ]+)*(?:(?:i (?:want|need|would like) to) |"
    r"what|when|where|how|which|can|could|would|will|do|does|is|are|has|have"
    r"|track|check|show|tell|cancel|return|refund|deliver|ship|buy|checkout|place|my order"
    r"|(?:delivery|shipping|return|refund|stock|order)\s+(?:policy|status|time|cost|tracking|options)"
    r")\b",
    re.I,
)
POLICIES = {
    "shipping": re.compile(
        r"\b(?:shipping\s+(?:costs?|rates?|fees?|time|policy|options|address|to|status)"
        r"|delivery\s+(?:time|estimate|fees?|policy|options|cost|charges|address|date|to|status)"
        r"|(?:about|offer|check|confirm|free|estimate)\s+(?:shipping|delivery)(?=[,?.!]|$)"
        r"|(?:do|can|could|will|you)\s+(?:you\s+)?(?:ship|deliver)"
        r"|(?:ship|deliver)\s+(?:it|this|to|by)|arrive|reach me)\b",
        re.I,
    ),
    "returns": re.compile(
        r"\b(?:return (?:policy|window|period|label|process|fees?|shipping|this|these|it|(?:an?|the) item|my order)"
        r"|returns(?: policy)?|returnable|exchange (?:it|this|policy|window)|exchanges)\b",
        re.I,
    ),
    "refunds": re.compile(r"\b(?:refund(?:s|ed|able)?|money back)\b", re.I),
    "orders": re.compile(
        r"\b(?:my orders?|my package|order (?:status|tracking|history|number|confirmation)"
        r"|track(?:ing)? (?:it|this|order|(?:my |the |a )?(?:package|shipment))|checkout"
        r"|check out(?=\s+(?:my|the)\s+(?:cart|basket|order)\b|\s+(?:now|here|please)\b|\s*(?:[?!.,]|$))"
        r"|place an order|place (?:my|the|this) order|buy (?:this|it))\b",
        re.I,
    ),
}
LIVE_STOCK = re.compile(
    r"\b(?:in stock|(?:live|real|actual|demo|seller) stock|stock (?:left|level|status|check|availability)|sold out|available to (?:buy|ship|order))\b",
    re.I,
)
UNQUALIFIED_STOCK = re.compile(
    r"^(?:what|which|how many)\s+(?:(?:is|are)\s+)?(?:the\s+)?"
    r"(?:stock(?: level| status)?|(?:available )?(?:sizes?|colou?rs?|variants?|units?))\b",
    re.I,
)
LIVE_QUALIFIER = re.compile(
    r"\b(?:real|really|live|actual|actually|seller|amazon|right now)\b", re.I
)
FRAGRANCE_DEFINITION = re.compile(
    r"^(?:what\s+(?:do you mean by|does|is)|can you explain)\s+[‘’'\"“”]?"
    r"(?:fragrance[ -]free|unscented)\b[‘’'\"“”]?(?:\s+mean)?\s*[?!.]?"
    r"(?:\s*(?:please\s+)?(?:don't|don’t|do not)\s+(?:suggest|recommend|show)\b[^.!?]*[.!?]?)?$",
    re.I,
)


def _request_body(text):
    return re.sub(
        r"^(?:(?:please|hey|hi)[, ]+)*(?:(?:can|could|would|will) (?:you|i) )?(?:please )?",
        "",
        text.strip(),
        flags=re.I,
    )


def is_stock_search(text):
    stripped = _request_body(text)
    return (
        bool(
            re.match(
                r"^(?:show|find|suggest|recommend|see|get|give|what|which|do you have|are there)\b",
                stripped,
                re.I,
            )
        )
        and not re.match(
            r"^(?:what|which)\s+(?:sizes?|colou?rs?|variants?|stock)\b", stripped, re.I
        )
        and bool(product_mentions(text))
    )


def store_question(message):
    text = PINNED_PRODUCTS.sub("", message).strip()
    if not SERVICE_REQUEST.match(text):
        return ()
    if FRAGRANCE_DEFINITION.fullmatch(text):
        return ("fragrance_definition",)
    topics = [topic for topic, pattern in POLICIES.items() if pattern.search(text)]
    if (
        topics
        and re.match(
            r"^(?:show|find|suggest|recommend|see|get|give|do you have|are there)\b",
            _request_body(text),
            re.I,
        )
        and (mentions := product_mentions(text))
        and not re.search(
            r"\b(?:policy|policies|rates?|fees?|costs?|window|status|tracking)\b", text, re.I
        )
    ):
        # Shipping and money-back qualifiers can describe a product search.
        # Keep explicit service questions such as "show my orders for shirts".
        topics = [
            topic
            for topic in topics
            if topic not in {"shipping", "refunds"}
            or POLICIES[topic].search(text).start() < mentions[0][0]
        ]
    if re.search(r"\b(?:stock|sold out|demo inventory)\b", text, re.I):
        if (
            LIVE_STOCK.search(text)
            and LIVE_QUALIFIER.search(text)
            and not re.search(r"\bdemo\b", text, re.I)
        ):
            topics.append("live_stock")
        elif inventory_question(text) or LIVE_STOCK.search(text):
            if not is_stock_search(text):
                topics.append("demo_stock")
    elif inventory_question(text) and not is_stock_search(text):
        topics.append("demo_stock")
    return tuple(topics)


def split_policy_and_search(message):
    """Separate an independently answerable policy question from an explicit search."""
    for match in re.finditer(r"[,;?!.]?\s+(?:and(?: also)?|also|then)\s+|[?!.]\s+", message, re.I):
        first, second = message[: match.start()].strip(), message[match.end() :].strip()
        for policy, search in ((first, second), (second, first)):
            topics = store_question(policy)
            if not topics or "demo_stock" in topics:
                continue
            if re.match(
                r"^(?:(?:can|could|would) you |please )?(?:show|find|recommend|suggest|look for)\b",
                search,
                re.I,
            ) and not set(store_question(search)) - {"demo_stock", "live_stock"}:
                query = re.sub(r"^(?:(?:can|could|would) you |please )+", "", search, flags=re.I)
                return topics, query
    return (), message


def service_reply(topics):
    shipping = "shipping rates or delivery dates" if "shipping" in topics else ""
    returns = "return and exchange policies" if "returns" in topics else ""
    refunds = "refund eligibility or status" if "refunds" in topics else ""
    stock = "real seller stock" if "live_stock" in topics else ""
    missing = [detail for detail in (shipping, returns, refunds, stock) if detail]
    lines = []
    if "fragrance_definition" in topics:
        lines.append(
            "Fragrance-free means the product is described as having no added fragrance. "
            "Unscented means it has no noticeable scent and may still contain masking ingredients. "
            "I can check what the listing says about a specific option."
        )
    if "orders" in topics:
        lines.append(
            "Real purchases and shipments are handled outside the demo. For a simulated purchase, say “track my order” to see its status."
        )
    if missing:
        fields = ", ".join(missing[:-1]) + " and " + missing[-1] if len(missing) > 1 else missing[0]
        lines.append(
            f"Check with the seller for {fields}. Querix has no connected seller data for this."
        )
    if set(topics).intersection({"shipping", "orders", "returns", "refunds"}):
        lines.append(POLICY + " Say “checkout” in a signed-in shop chat to simulate an order.")
    return " ".join(lines)


def store_help_turn(store, database_url, record, body, identity, topics):
    check_deadline()
    source = "querix_demo_capabilities"
    focus = {}
    if "demo_stock" in topics:
        state = shopping_state_for(record)
        task = state.active()
        products = []
        with store.connect() as db:
            result_id, snapshot = latest_saved(db, record["id"], "catalog")
        if task:
            shown = displayed_products(task.shown, body.sales_result_sort)
            if has_product_reference(body.message, task):
                products = resolved_products(task.model_copy(update={"shown": shown}), body.message)
            elif len(shown) == 1 and UNQUALIFIED_STOCK.match(body.message.strip()):
                products = shown
        if products:
            try:
                fresh = load_shop_products(
                    database_url, {product["product_id"] for product in products}
                )
            except (CatalogError, psycopg.Error, OSError):
                raise HTTPException(
                    503, "Demo stock is temporarily unavailable. Try again shortly."
                ) from None
            current = [
                entry[1]
                for product in products
                if (entry := fresh.get(product["product_id"])) and entry[0] == state.storefront_id
            ]
            size = re.search(rf"\bsize ({SIZE})(?=[\s?!,]|\.$|$)", body.message.casefold())
            if not size and re.search(r"\bmy size\b", body.message, re.I):
                saved_size = task.filters.attributes.get("size", "")
                if isinstance(saved_size, str) and re.fullmatch(SIZE, saved_size.casefold()):
                    size_value = saved_size.casefold()
                else:
                    size_value = ""
            else:
                size_value = size[1] if size else ""
            if not current:
                reply = "That listing is unavailable in the current demo catalog."
            elif size_value and len(current) == 1 and current[0].get("demo_inventory"):
                product = current[0]
                available = sum(v["quantity"] for v in size_variants(product, size_value))
                status = f"{available} available" if available else "unavailable"
                reply = f"{product['title']} in size {size_value.upper()} · {status} in the simulated demo inventory."
            else:
                reply = inventory_reply(current)
            if len(current) == 1 and current[0]["product_id"] in {
                item["product_id"] for item in snapshot.get("products", [])
            }:
                focus = {
                    "sales_focus_id": current[0]["product_id"],
                    "sales_focus_result": result_id,
                }
            source = "active_demo_inventory"
        else:
            reply = (
                "Which listing should I check for demo stock? Give me its name or option number."
            )
        if policy := service_reply(topics):
            reply += "\n\n" + policy
    else:
        reply = service_reply(topics)
    with store.connect() as db:
        db.execute("BEGIN IMMEDIATE")
        store.check_commit_access(db, record["id"])
        check_deadline()
        return store_reply(
            store,
            db,
            record,
            body,
            identity,
            reply,
            {"action": "answer", "service_topics": list(topics), "answer_source": source, **focus},
        )
