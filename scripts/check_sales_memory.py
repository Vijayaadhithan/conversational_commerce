"""Check cross-chat memory and decision support with an isolated demo account."""

import json
from dataclasses import replace
from decimal import Decimal
from pathlib import Path
from tempfile import TemporaryDirectory
from uuid import uuid4

from app.config import Settings
from scripts.evaluation_client import evaluation_client


def check(client):
    steps = 0

    def chat():
        cid = client.post(
            "/conversations", json={"mode": "commerce", "storefront_id": "clothing"}
        ).json()["id"]

        def send(text):
            nonlocal steps
            response, _ = client.timed_turn(cid, text)
            response.raise_for_status()
            c = response.json()["commerce"]
            assert not c.get("validation_recovered"), text
            print(
                json.dumps(
                    {"turn": text, "reply": c["reply"][:260], "count": len(c["products"])},
                    ensure_ascii=False,
                ),
                flush=True,
            )
            steps += 1
            return c

        return send

    send = chat()
    assert not send("show my shopping memory")["memory_enabled"]
    assert send("enable shopping memory")["memory_enabled"]
    socks = send("show me socks")["products"]
    assert len(socks) > 2
    assert send("Hmm, it's nice but I don't know")["guidance_topic"] == "hesitation"
    assert send("the price")["guidance_topic"] == "price"
    cheaper = send("under $20")
    assert cheaper["products"] and all(
        Decimal(r["price"]["amount"]) < 20 for r in cheaper["products"]
    )
    assert send("Which is the best value?")["guidance_topic"] == "value"
    send("I like option 1")
    send("I dislike option 2")
    first, second = cheaper["products"][:2]
    another = chat()
    overview = another("show my shopping memory")["reply"]
    assert "Liked" in overview and "Disliked" in overview
    rows = another("show me socks")["products"]
    assert rows and second["product_id"] not in {r["product_id"] for r in rows}
    alternatives = chat()("something like what I liked")
    assert alternatives["products"] and not {
        first["product_id"],
        second["product_id"],
    }.intersection(r["product_id"] for r in alternatives["products"])
    assert another("I’m just looking")["preferences"]["browsing_paused"]
    work = chat()
    assert "dress code" in work("I have $150. I need everything for my first day at work.")["reply"]
    assert "shoes" in work("smart casual")["reply"]
    outfit = work("shirt and trousers with shoes")["outfit"]
    assert len(outfit["ids"]) == 3 and Decimal(outfit["total"]) <= 150
    item = next(row for row in socks if row["demo_inventory"]["quantity"] > 0)
    sku = next(v["sku"] for v in item["demo_inventory"]["variants"] if v["quantity"] > 0)
    change = client.post(
        "/portal/shop",
        json={
            "operation_id": str(uuid4()),
            "action": "add",
            "product_id": item["product_id"],
            "sku": sku,
        },
    )
    change.raise_for_status()
    assert work("checkout")["demo_quote"]
    oid = work("confirm demo order")["demo_order_id"]
    assert chat()("something like my last purchase")["products"]
    assert work("cancel demo order #" + oid)["order_status"] == "cancelled"
    assert not chat()("something like my last purchase")["products"]
    assert not work("clear shopping memory")["memory_enabled"]
    assert not chat()("show my shopping memory")["memory_enabled"]
    print(json.dumps({"passed": steps}))


if __name__ == "__main__":
    with (
        TemporaryDirectory() as tmp,
        evaluation_client(
            replace(Settings(), database=str(Path(tmp) / "coach.sqlite3")),
            portal_sections=["clothing", "footwear"],
        ) as client,
    ):
        check(client)
