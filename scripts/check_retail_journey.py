"""Offline account, real configured catalog. Never touch customer carts or place real orders."""

import json
import re
from dataclasses import replace
from decimal import Decimal
from pathlib import Path
from tempfile import TemporaryDirectory
from uuid import uuid4

from app.config import Settings
from scripts.evaluation_client import evaluation_client


def check(client):
    cid = client.post(
        "/conversations", json={"mode": "commerce", "storefront_id": "clothing"}
    ).json()["id"]
    samples = []

    def send(text):
        response, seconds = client.timed_turn(cid, text)
        response.raise_for_status()
        c = response.json()["commerce"]
        assert not c.get("validation_recovered"), text
        rows = c["products"]
        print(
            json.dumps(
                {
                    "input": text,
                    "seconds": round(seconds, 3),
                    "reply": c["reply"][:650],
                    "products": [row["title"][:100] for row in rows[:3]],
                    "cache": (c.get("search") or {}).get("cache"),
                },
                ensure_ascii=False,
            ),
            flush=True,
        )
        samples.append(seconds)
        return c

    assert send("Hey buddy")["action"] == "smalltalk"
    for text, pattern in [
        ("hey buddy do you have socks", r"\bsocks?\b"),
        ("Just show me only BABY socks", r"\b(baby|babies|infants?|newborns?)\b"),
        (
            "can you just show me the ones which have flower or frill designs in it ?",
            r"flower|floral|frill|ruffle",
        ),
        ("can I have some hankys ?", r"handkerchief|hankies"),
    ]:
        rows = send(text)["products"]
        assert rows and all(
            re.search(pattern, row["title"], re.I)
            and not re.search("hanky hem", row["title"], re.I)
            for row in rows
        ), text
    assert send("which one should I buy?")["journey_stage"] == "decision"
    assert send("I have an interview tomorrow")["action"] == "clarify"
    assert send("a shirt and trousers")["action"] == "clarify"
    assert Decimal(send("Under $100")["outfit"]["total"]) < 100
    recommendation = send(
        "Find me a men's shirt, trousers and shoes for my interview under $120 total"
    )
    assert not re.search(
        r"\b(tactical|tuxedo|cufflinks|joggers|military)\b", recommendation["reply"], re.I
    )
    outfit = recommendation["outfit"]
    assert Decimal(outfit["total"]) < 120 and len(outfit["ids"]) == 3
    assert send("save this combination")["saved_bundle"]
    shop = client.get("/portal/shop").json()
    assert len(shop["wishlist"]) == 3
    for line in shop["wishlist"]:
        product = line["product"]
        variant = next(
            item for item in product["demo_inventory"]["variants"] if item["quantity"] > 0
        )
        change = client.post(
            "/portal/shop",
            json={
                "operation_id": str(uuid4()),
                "action": "move",
                "product_id": line["product_id"],
                "sku": variant["sku"],
            },
        )
        change.raise_for_status()
    assert "10%" in send("Any offers today?")["reply"]
    review = send("checkout")
    assert " ()" not in review["reply"]
    quote = review["demo_quote"]
    assert quote["subtotal"] == outfit["total"]
    oid = send("confirm demo order")["demo_order_id"]
    assert send("track my order")["order_status"] == "processing"
    assert send("cancel demo order #" + oid)["order_status"] == "cancelled"
    assert not client.get("/portal/shop").json()["cart"]
    print(json.dumps({"passed": len(samples), "total_seconds": round(sum(samples), 3)}))


if __name__ == "__main__":
    with (
        TemporaryDirectory() as tmp,
        evaluation_client(
            replace(
                Settings(), database=str(Path(tmp) / "demo.sqlite3"), commerce_sales_shortlists=True
            ),
            portal_sections=["clothing", "footwear", "fashion", "beauty"],
        ) as session,
    ):
        check(session)
