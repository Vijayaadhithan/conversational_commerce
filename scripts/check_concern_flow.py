"""Replay typo-containing concern discovery through real local models and catalog.

The conversation database is temporary; existing user conversations are untouched.
"""

import argparse
import json
import sys
from dataclasses import replace
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from pydantic import ValidationError

from app.commerce import IntentError, handle_turn
from app.commerce_models import ShoppingState, ShoppingTask
from app.config import ROOT, Settings
from scripts.evaluation_client import evaluation_client


def check_concerns(client, observations):
    session = client.post("/conversations", json={"mode": "commerce"}).json()["id"]

    def send(message):
        response, seconds = client.timed_turn(session, message)
        assert response.status_code == 200, f"{message}: {response.status_code} {response.text}"
        result = response.json()["commerce"]
        task = next(
            item
            for item in result["preferences"]["tasks"]
            if item["id"] == result["preferences"]["active_task_id"]
        )
        observations.append(
            {
                "message": message,
                "seconds": round(seconds, 3),
                "result": result,
            }
        )
        print(f"Passed: {message} -> {result['action']}, concerns: {task['need']}", flush=True)
        return result, task

    first, task = send("i need a prduct that lightens my face")
    assert first["action"] in {"clarify", "recommend"}
    assert "lighten" in task["need"]
    if first["action"] == "clarify":
        assert first["preferences"]["pending_kind"] == "skin_profile" and not task["query"]
    else:
        assert (
            task["query"] == "skin care"
            and task["sources"]["query"]["source"] == "concern_guided_discovery"
        )
    result, task = send("something that is kess chemincal")
    assert result["action"] == "clarify" and "ingredient" in result["reply"]
    assert "chemincal" in task["need"] and "lighten" in task["need"]
    assert task["filters"]["attributes"] == {}
    result, task = send("that lighten my face, reduce pimble, and so on")
    assert (
        result["action"] in {"clarify", "recommend"}
        and "pimble" in task["need"]
        and "lighten" in task["need"]
    )
    if result["action"] == "recommend":
        assert result["intent"]["recommendation_requested"] is True
    count = len(task["needs"])
    result, task = send("that lighten my face, reduce pimble, and so on")
    assert len(task["needs"]) == count
    result, task = send("oily skin, under $20, show me options")
    assert result["action"] == "recommend" and len(result["products"]) >= 2
    assert task["query"] == "skin care" and "pimble" in task["need"] and "lighten" in task["need"]
    assert result["search"]["filters_applied"]["max_price"] == "19.99"
    assert result["search"]["filters_applied"]["family"] == "skin_care"
    assert result["search"]["reranking"]["applied"]
    for row in result["products"]:
        assert row["category"]["family"] == "skin_care" and Decimal(row["price"]["amount"]) < 20
    ids = [row["product_id"] for row in result["products"]]
    result, task = send("Compare the first two")
    assert [row["product_id"] for row in result["products"]] == ids[:2]
    # Continue the shape saved by the older implementation's generic question.
    session = client.post("/conversations", json={"mode": "commerce"}).json()["id"]
    legacy = ShoppingState(
        tasks=[
            ShoppingTask(
                id=1,
                need="lightens my face",
                sources={
                    "need": {
                        "value": "lightens my face",
                        "evidence": "lightens my face",
                        "source": "user",
                    }
                },
            )
        ],
        active_task_id=1,
        turns=1,
        pending_kind="product_type",
        pending_question="What type of product are you looking for—for example a moisturizer, cleanser, shirt, or bag?",
    )
    client.app.state.store.commit_commerce_turn(
        session,
        "i need a prduct that lightens my face",
        legacy,
        {"reply": legacy.pending_question},
        0,
    )
    result, task = send("that lighten my face, reduce pimble, and so on")
    assert (
        result["action"] in {"clarify", "recommend"}
        and "pimble" in task["need"]
        and "lightens my face" in task["need"]
    )
    if result["action"] == "recommend":
        assert result["intent"]["recommendation_requested"] is True
    # Multiple product types, including two from the same family, then a named follow-up.
    session = client.post("/conversations", json={"mode": "commerce"}).json()["id"]
    result, task = send("shampoo under $15 and moisturizer under $25")
    assert result["action"] == "multi" and len(result["groups"]) == 2
    assert [item["query"] for item in result["preferences"]["tasks"]] == [
        "shampoo",
        "moisturizer",
    ]
    assert [item["filters"]["max_price"] for item in result["preferences"]["tasks"]] == [
        "14.99",
        "24.99",
    ]
    assert all(group["products"] for group in result["groups"])
    result, task = send("Compare the first two")
    assert (
        result["action"] == "clarify" and result["preferences"]["pending_kind"] == "task_selection"
    )
    result, task = send("shampoo under $10 instead")
    assert result["action"] == "recommend" and task["query"] == "shampoo"
    assert task["filters"]["max_price"] == "9.99"
    assert result["preferences"]["tasks"][1]["filters"]["max_price"] == "24.99"
    session = client.post("/conversations", json={"mode": "commerce"}).json()["id"]
    result, task = send("cleanser under $20 and moisturizer under $30")
    assert result["action"] == "multi" and len(result["groups"]) == 2
    assert [item["query"] for item in result["preferences"]["tasks"]] == [
        "cleanser",
        "moisturizer",
    ]
    return session


def check_intent(client, observations):
    session = client.post("/conversations", json={"mode": "commerce"}).json()["id"]

    def send(message):
        response, seconds = client.timed_turn(session, message)
        assert response.status_code == 200, f"{message}: {response.status_code} {response.text}"
        result = response.json()["commerce"]
        observations.append(
            {
                "message": message,
                "seconds": round(seconds, 3),
                "result": result,
            }
        )
        print(
            f"Passed: {message} -> {result['action']}; browse={result['intent']['recommendation_requested']}",
            flush=True,
        )
        return result

    send("i need a prduct that lightens my face")
    send("something that is kess chemincal")
    snapshot = ShoppingState.model_validate(client.app.state.store.get(session)["shopping_state"])
    assert "lighten" in snapshot.active().need and "chemincal" in snapshot.active().need
    # Reproduce the reported unresolved state even if the improved
    # planner already offered broad discovery on the initial request.
    snapshot = ShoppingState(
        tasks=[ShoppingTask(id=1, need=snapshot.active().need, needs=snapshot.active().needs)],
        active_task_id=1,
        pending_kind="preference_detail",
        pending_question="Which ingredient do you want to avoid? You can also ask for related products now.",
    )
    # Start each phrasing from the same unresolved conversation, so an
    # earlier successful search cannot hide a failure to start discovery.
    for message in [
        "give me soem products with the above conditions",
        "what would you pick for me?",
        "anything matching what we discussed?",
        "don't ask more questions, give me a few choices based on that",
    ]:
        session = client.post("/conversations", json={"mode": "commerce"}).json()["id"]
        client.app.state.store.commit_commerce_turn(
            session,
            "something that is kess chemincal",
            snapshot,
            {"reply": snapshot.pending_question},
            0,
        )
        result = send(message)
        assert result["intent"]["recommendation_requested"] is True
        assert result["action"] == "recommend" and result["products"]
        assert result["intent_attempts"] == 1
        task = result["preferences"]["tasks"][0]
        assert "lighten" in task["need"] and "chemincal" in task["need"]
        assert task["filters"]["family"] == "skin_care" and task["filters"]["attributes"] == {}
        assert all(row["category"]["family"] == "skin_care" for row in result["products"])

    for message in ["Don't suggest products yet", "What does 'show options' do?"]:
        result = send(message)
        assert result["intent"]["recommendation_requested"] is False
        assert result["products"] == [] and result["search"] is None
    return session


def run_case(scenario, report, description):
    observations = []

    def observed_turn(saved, plan, message, search):
        try:
            return handle_turn(saved, plan, message, search)
        except (IntentError, ValidationError, InvalidOperation) as exc:
            print(f"Rejected synthetic-test proposal ({exc}): {plan.model_dump_json()}", flush=True)
            raise

    def preferences(client, session):
        response = client.get(f"/conversations/{session}/preferences")
        response.raise_for_status()
        return response.json()["preferences"]

    with (
        TemporaryDirectory(prefix="commerce-concerns-") as temporary,
        patch("app.main.handle_turn", observed_turn),
    ):
        settings = replace(Settings(), database=str(Path(temporary) / "conversations.sqlite3"))
        with evaluation_client(settings) as client:
            session = scenario(client, observations)
            expected = preferences(client, session)
        with evaluation_client(settings) as restarted:
            assert preferences(restarted, session) == expected
    output = ROOT / "data/search" / report
    output.parent.mkdir(parents=True, exist_ok=True)
    output.write_text(
        json.dumps(
            {
                "passed": True,
                "created_at": datetime.now(timezone.utc).isoformat(),
                "evaluation_type": description,
                "turns": len(observations),
                "observations": observations,
            },
            indent=2,
        )
    )
    print(f"Passed {len(observations)} live turns and restart. Report: {output}")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--case", choices=["concerns", "intent", "all"], default="concerns")
    args = parser.parse_args()
    if args.case in ("concerns", "all"):
        run_case(
            check_concerns,
            "concern_flow_report.json",
            "Live typo preferences, multi-product conversations, legacy continuation and restart",
        )
    if args.case in ("intent", "all"):
        run_case(
            check_intent,
            "recommendation_intent_report.json",
            "Live recommendation-intent regression and restart",
        )


if __name__ == "__main__":
    main()
