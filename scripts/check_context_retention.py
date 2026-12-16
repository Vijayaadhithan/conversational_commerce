"""Exercise multi-turn filters using disposable portal accounts on the configured catalogue.

Run python -m scripts.check_context_retention from the project root. A zero-result
turn is allowed only with the requested constraints intact. No customer state is used.
"""

import json
import tempfile
from dataclasses import replace
from decimal import Decimal
from pathlib import Path

from app.config import Settings
from app.storefronts import STOREFRONTS, category_allowed
from scripts.evaluation_client import evaluation_client


def check(client):
    checks = 0

    def session(section):
        response = client.post(
            "/conversations", json={"mode": "commerce", "storefront_id": section}
        )
        response.raise_for_status()
        return response.json()["id"]

    def turn(cid, text, goal, maximum, *, include=None, exclude=None, audience=None, attr=None):
        nonlocal checks
        response = client.post(f"/conversations/{cid}/messages", json={"message": text})
        response.raise_for_status()
        c = response.json()["commerce"]
        preferences = c["preferences"]
        active = next(
            (t for t in preferences["tasks"] if t["id"] == preferences.get("active_task_id")), None
        )
        print(
            json.dumps(
                {
                    "turn": text,
                    "action": c["action"],
                    "goal": active and active["query"],
                    "results": len(c["products"]),
                    "filters": active and active["filters"],
                }
            ),
            flush=True,
        )
        assert c["action"] == "recommend" and not c.get("validation_recovered"), text
        assert active["query"] == goal, text
        for filters in [active["filters"], c["search"]["filters_applied"]]:
            assert Decimal(str(filters["max_price"])) == Decimal(maximum), text
            assert filters.get("listing_terms", []) == (include or []), text
            assert filters.get("excluded_terms", []) == (exclude or []), text
            assert filters.get("audience") == audience, text
            for key, value in (attr or {}).items():
                assert filters["attributes"].get(key) == value, text
        for product in c["products"]:
            assert category_allowed(product["category"], preferences["storefront_id"]), text
            assert Decimal(str(product["price"]["amount"])) <= Decimal(maximum), text
        checks += 1

    cid = session("clothing")
    turn(cid, "show me newborn clothing under $40", "clothing", "39.99", audience="newborn")
    turn(
        cid,
        "just socks in polka dots",
        "socks",
        "39.99",
        include=[["polka dots"]],
        audience="newborn",
    )
    turn(
        cid,
        "replace polka dots with grips",
        "socks",
        "39.99",
        include=[["grips"]],
        audience="newborn",
    )
    turn(cid, "drop the grips filter", "socks", "39.99", audience="newborn")
    turn(cid, "anything except hoodies under $50", "clothing", "49.99", exclude=["hoodies"])

    cid = session("footwear")
    turn(cid, "boots with side zippers under $80", "boots", "79.99", include=[["side zippers"]])
    turn(cid, "without laces", "boots", "79.99", include=[["side zippers"]], exclude=["laces"])
    turn(
        cid,
        "only the black ones",
        "boots",
        "79.99",
        include=[["side zippers"]],
        exclude=["laces"],
        attr={"color": "black"},
    )
    turn(
        cid,
        "just sneakers instead",
        "sneakers",
        "79.99",
        include=[["side zippers"]],
        exclude=["laces"],
        attr={"color": "black"},
    )

    cid = session("footwear")
    turn(cid, "boots with zippers under $70", "boots", "69.99", include=[["zippers"]])
    turn(
        cid,
        "I was wondering if you could narrow those down to the ones with rubber soles",
        "boots",
        "69.99",
        include=[["zippers"], ["rubber soles"]],
    )
    turn(
        cid,
        "I changed my mind about the zippers. Drop just that requirement.",
        "boots",
        "69.99",
        include=[["rubber soles"]],
    )
    turn(cid, "How about a pair of sandals at the same budget?", "sandals", "69.99")

    cid = session("fashion")
    turn(cid, "backpacks with pockets under $65", "backpacks", "64.99", include=[["pockets"]])
    turn(
        cid,
        "only ones with buckles or zippers",
        "backpacks",
        "64.99",
        include=[["pockets"], ["buckles", "zippers"]],
    )
    turn(cid, "wallets, same budget", "wallets", "64.99")

    cid = session("beauty")
    turn(cid, "moisturizers with a pump under $30", "moisturizers", "29.99", include=[["pump"]])
    turn(cid, "without glitter", "moisturizers", "29.99", include=[["pump"]], exclude=["glitter"])
    turn(cid, "shampoo, same budget", "shampoo", "29.99")
    print(json.dumps({"turns": checks, "passed": True}))


if __name__ == "__main__":
    with tempfile.TemporaryDirectory() as d:
        settings = replace(Settings(), database=str(Path(d) / "isolated.sqlite3"))
        with evaluation_client(settings, portal_sections=list(STOREFRONTS)) as client:
            check(client)
