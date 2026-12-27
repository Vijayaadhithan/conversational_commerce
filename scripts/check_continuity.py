"""Replay shopping decisions on the configured catalogue in a disposable account."""

import json
import re
from dataclasses import replace
from decimal import Decimal
from pathlib import Path
from tempfile import TemporaryDirectory

from app.config import Settings
from app.outfit_selection import department
from app.storefronts import STOREFRONTS
from scripts.evaluation_client import evaluation_client


def check(client):
    elapsed = []

    def chat(section):
        created = client.post("/conversations", json={"mode": "commerce", "storefront_id": section})
        created.raise_for_status()
        cid = created.json()["id"]

        def send(message):
            response, seconds = client.timed_turn(cid, message)
            response.raise_for_status()
            c = response.json()["commerce"]
            elapsed.append(seconds)
            print(
                json.dumps(
                    {
                        "turn": len(elapsed),
                        "message": message,
                        "seconds": round(seconds, 3),
                        "action": c["action"],
                        "reply": c["reply"][:650],
                    },
                    ensure_ascii=False,
                ),
                flush=True,
            )
            assert not c.get("validation_recovered") and not c.get("planner_outcome"), message
            return c

        return send

    def task(c):
        p = c["preferences"]
        return next(t for t in p["tasks"] if t["id"] == p["active_task_id"])

    send = chat("clothing")
    shirts = send("I need office shirts for men under $40")["products"]
    assert len(shirts) >= 2
    liked = shirts[1]
    assert send("compare options 1 and 2")["action"] == "compare"
    send("I like option 2")
    send("Show me socks under $15")
    send("only black ones")
    assert send("I'm just looking")["preferences"]["browsing_paused"]
    send("thanks")
    assert task(send("back to the office shirts"))["filters"]["max_price"] == "39.99"
    recall = send("which shirt did I like earlier?")
    assert liked["title"][:80] in recall["reply"]
    cheaper = send("show me more like that one, but cheaper")
    assert task(cheaper)["sources"]["max_price"]["product_id"] == liked["product_id"]
    assert all(
        Decimal(r["price"]["amount"]) < Decimal(liked["price"]["amount"])
        for r in cheaper["products"]
    )
    socks = task(send("go back to the socks"))
    assert socks["filters"]["attributes"]["color"] == "black"
    summary = send("what budget and color did I ask for?")
    assert "14.99" in summary["reply"] and "black" in summary["reply"] and not summary["products"]
    handoff = send("Actually show me running shoes at the same budget.")
    assert "14.99" in handoff["handoff"]["targets"][0]["message"]

    send = chat("footwear")
    send("boots with zippers under $70")
    narrowed = send("Only ones with rubber soles too")
    assert narrowed["products"] and task(narrowed)["filters"]["listing_terms"] == [
        ["zippers"],
        ["rubber soles"],
    ]
    assert send("with rubber soles instead of rubber soles too")["action"] == "answer"
    edited = task(send("Actually zippers aren't a must, keep everything else"))
    assert edited["filters"]["listing_terms"] == [["rubber soles"]]
    gift = send("What about sandals for my sister at the same budget?")
    assert task(gift)["recipient"] == "my sister" and task(gift)["filters"]["max_price"] == "69.99"
    assert "sister" not in task(gift)["need"]
    assert gift["products"] and not any(
        re.search(r"\banklets?\b|foot jewelry", r["title"], re.I) for r in gift["products"]
    )

    assert send("7")["action"] == "clarify"
    sized = task(send("US 7"))
    assert (
        sized["filters"]["attributes"]["size"] == "US 7"
        and sized["filters"]["max_price"] == "69.99"
    )

    send = chat("beauty")
    send("Show me shampoo under $8 and conditioner under $10")
    pair = send("Which shampoo and conditioner together are under $30?")["outfit"]
    assert Decimal(pair["prices"][0]) < 8 and Decimal(pair["prices"][1]) < 10
    balance = send("what's left?")["reply"]
    send("thanks")
    assert balance == send("how much do I have left?")["reply"]
    both = send("only fragrance-free for both")
    assert len(both["groups"]) == 2
    assert all(
        t["filters"]["attributes"].get("fragrance_free") for t in both["preferences"]["tasks"]
    )
    changed = send("Actually the conditioner can have fragrance. Keep the shampoo fragrance-free.")
    attrs = {t["query"]: t["filters"]["attributes"] for t in changed["preferences"]["tasks"]}
    assert attrs["shampoo"]["fragrance_free"] and "fragrance_free" not in attrs["conditioner"]

    send = chat("clothing")
    assert send("hey! just looking around")["preferences"]["browsing_paused"]
    send("show me socks under $25")
    assert send("hmm idk, they're nice but I'm not sure")["guidance_topic"] == "hesitation"
    assert send("the price")["guidance_topic"] == "price"
    assert task(send("under $15 please"))["filters"]["max_price"] == "14.99"
    assert send("which is the best value?")["guidance_topic"] == "value"
    assert send("why that one over the second one?")["guidance_topic"] == "comparison"

    send = chat("clothing")
    send("I have $150. I need everything for my first day at work.")
    send("smart casual")
    first = send("shirt and trousers with shoes")
    outfit = first["outfit"]
    assert len(outfit["ids"]) == 3 and Decimal(outfit["total"]) <= 150
    change = send("Can we swap just the shoes for black ones? Keep the shirt and trousers.")
    for result in [first, change]:
        labels = {
            department({"title": line}) for line in result["reply"].splitlines() if " · " in line
        } - {None}
        assert len(labels) <= 1 and "mixed" not in labels
        assert "french terry" not in result["reply"].lower()
    new = change["outfit"]
    assert new["ids"][:2] == outfit["ids"][:2] and Decimal(new["total"]) <= 150
    if change["action"] == "clarify":
        assert new == outfit and "black" in change["reply"]
    else:
        assert new["ids"][2] != outfit["ids"][2] and new["spec"]["colors"]["shoes"] == "black"
    assert new["total"] in send("How much do I have left?")["reply"]
    print(
        json.dumps(
            {
                "passed": len(elapsed),
                "max_seconds": round(max(elapsed), 3),
                "total_seconds": round(sum(elapsed), 3),
            }
        )
    )


if __name__ == "__main__":
    with (
        TemporaryDirectory() as tmp,
        evaluation_client(
            replace(Settings(), database=str(Path(tmp) / "continuity.sqlite3")),
            portal_sections=list(STOREFRONTS),
        ) as client,
    ):
        check(client)
