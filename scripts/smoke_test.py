"""Check the running shopping API, or opt in to the general chat recall test."""

import argparse
import json
from decimal import Decimal
from urllib.request import Request, urlopen
from uuid import uuid4

if __package__:
    from .api_credentials import authorization_headers
else:
    from api_credentials import authorization_headers


def request(method, path, body=None):
    req = Request(
        "http://127.0.0.1:8000" + path,
        data=json.dumps(body).encode() if body is not None else None,
        headers={
            "Content-Type": "application/json",
            "Idempotency-Key": str(uuid4()),
            **authorization_headers(),
        },
        method=method,
    )
    with urlopen(req, timeout=600) as response:
        return json.load(response) if response.status != 204 else None


def check_shopping(path):
    first = request("POST", path + "/messages", {"message": "A moisturizer under $30"})["commerce"]
    products = first["products"]
    assert first["action"] == "recommend" and len(products) >= 2
    assert all(
        row["category"]["family"] == "skin_care" and Decimal(row["price"]["amount"]) < 30
        for row in products
    )
    compared = request("POST", path + "/messages", {"message": "Compare the first two"})["commerce"]
    assert compared["action"] == "compare"
    assert [row["product_id"] for row in compared["products"]] == [
        row["product_id"] for row in products[:2]
    ]
    saved = request("GET", path + "/preferences")["preferences"]
    assert saved["storefront_id"] == "beauty"
    assert len(request("GET", path + "/messages")["messages"]) == 4
    print("PASS: budget, product comparison and saved shopping history.")


def check_chat(path):
    prompts = ["My name is Adhi and my favourite colour is cobalt blue. Reply only OK."]
    prompts += ["Reply only OK." for _ in range(7)]
    prompts += ["What is my name and my favourite colour? Answer in one short sentence."]
    for index, text in enumerate(prompts, 1):
        result = request("POST", path + "/messages", {"message": text})
        print(f"Turn {index}: {result['reply']}", flush=True)
    reply = result["reply"].lower()
    assert "adhi" in reply and "cobalt blue" in reply, "Model did not recall the saved facts"
    record = request("GET", path)
    assert record["summarized_through"] > 0 and record["summary"], "Compaction did not run"
    assert len(request("GET", path + "/messages")["messages"]) == 18
    print("PASS: actual local model retained context after summary compaction.", flush=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--general-chat", action="store_true", help="Requires COMMERCE_ONLY=0")
    args = parser.parse_args()
    request("GET", "/health")
    body = {"title": "Temporary backend smoke test", "mode": "chat"}
    if not args.general_chat:
        body.update(mode="commerce", storefront_id="beauty")
    session = request("POST", "/conversations", body)["id"]
    path = f"/conversations/{session}"
    try:
        if args.general_chat:
            check_chat(path)
        else:
            check_shopping(path)
    finally:
        request("DELETE", path)


if __name__ == "__main__":
    main()
