"""Capture real synthetic conversations for explicit AI or human review."""

import argparse
import hashlib
import json
import sys
from dataclasses import replace
from datetime import datetime, timezone
from pathlib import Path
from statistics import median
from tempfile import TemporaryDirectory

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from evaluation_client import evaluation_client

from app.commerce_prompts import (
    COMPACT_PLANNER_PROMPT,
    DIALOGUE_PROMPT,
    PLANNER_PROMPT,
    SCOPE_PROMPT,
    STOREFRONT_PROMPT,
)
from app.config import ROOT, Settings
from app.conversation_evaluation import check_turn_expectations, dialogue_metrics
from app.storefront_evaluation import check_storefront_response


def provider_token_usage(store):
    with store.connect() as db:
        rows = db.execute(
            "SELECT provider, model, operation, prompt_tokens, completion_tokens "
            "FROM provider_usage ORDER BY provider, model, operation"
        ).fetchall()
    groups = {}
    for provider, model, operation, prompt, completion in rows:
        groups.setdefault((provider, model, operation), []).append((prompt, completion))
    summary = []
    for (provider, model, operation), tokens in groups.items():
        inputs = [prompt for prompt, _ in tokens if prompt is not None]
        outputs = [completion for _, completion in tokens if completion is not None]
        summary.append(
            {
                "provider": provider,
                "model": model,
                "operation": operation,
                "calls": len(tokens),
                "input_calls_reported": len(inputs),
                "median_input_tokens": median(inputs) if inputs else None,
                "median_output_tokens": median(outputs) if outputs else None,
            }
        )
    return summary


def verify_cart(client, session, last):
    """Complete a pending selection only in the temporary portal and verify persistence."""
    commerce = last.get("commerce", {})
    picker = commerce.get("sales_variants", [])
    target = commerce.get("basket_target") or {}
    expected = None
    if len(picker) == 1:
        product = picker[0]["product"]
        choice = next((v for v in product["demo_inventory"]["variants"] if v["quantity"] > 0), None)
        if not choice:
            return {"passed": False, "reason": "no available variant"}
        expected = (product["product_id"], choice["sku"])
        prior = client.get("/portal/shop").json()["cart"]
        result = client.post(
            f"/conversations/{session}/messages",
            json={
                "message": "Use these variants for my cart",
                "cart_variants": {
                    "turn_id": last["message_id"],
                    "choices": {expected[0]: expected[1]},
                },
            },
        )
        result.raise_for_status()
        target = result.json()["commerce"].get("basket_target") or {}
    if not target:
        return {"passed": False, "reason": "no basket mutation"}
    key = (target["product_id"], target["sku"])

    def quantity(lines):
        return sum(r["quantity"] for r in lines if (r["product_id"], r["sku"]) == key)

    count = quantity(client.get("/portal/shop").json()["cart"])
    return {
        "passed": (expected == key and count == quantity(prior) + 1) if expected else count >= 1,
        "product_id": key[0],
        "sku": key[1],
        "quantity": count,
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", required=True)
    parser.add_argument(
        "--cases", type=Path, help="Replay fixture. Defaults to the storefront sales smoke suite."
    )
    parser.add_argument("--repetitions", type=int, default=1, choices=range(1, 6))
    parser.add_argument(
        "--portal", action="store_true", help="Replay through an isolated portal account"
    )
    parser.add_argument(
        "--fast-path",
        choices=["on", "off"],
        help="Override fast routing for paired captures; otherwise use .env",
    )
    parser.add_argument(
        "--compact-planner",
        choices=["on", "off"],
        help="Override compact planning for paired captures; otherwise use .env",
    )
    args = parser.parse_args()
    cases_path = args.cases or ROOT / "evals/conversations_sales.json"
    portal = args.portal or args.cases is None
    settings = Settings()
    if args.fast_path:
        settings = replace(settings, commerce_fast_path=args.fast_path == "on")
    if args.compact_planner:
        settings = replace(settings, commerce_compact_planner=args.compact_planner == "on")
    planner_prompt = COMPACT_PLANNER_PROMPT if settings.commerce_compact_planner else PLANNER_PROMPT
    output = Path(args.output)
    output.parent.mkdir(parents=True, exist_ok=True)
    cases = json.loads(cases_path.read_text())
    sections = sorted({case["storefront_id"] for case in cases if case.get("storefront_id")})
    if portal and (not sections or any(not case.get("storefront_id") for case in cases)):
        parser.error("--portal requires a storefront_id for each case")
    if portal:
        settings = replace(settings, commerce_sales_shortlists=True)
    if args.repetitions > 1:
        cases = [
            {**case, "id": f"{case['id']}__run{run}"}
            for run in range(1, args.repetitions + 1)
            for case in cases
        ]
    report = {
        "created_at": datetime.now(timezone.utc).isoformat(),
        "review_type": "unreviewed synthetic conversations",
        "human_reviewed": False,
        "portal_replay": portal,
        "repetitions": args.repetitions,
        "chat_model": settings.model,
        "planner_model": settings.commerce_planner_model or settings.model,
        "chat_provider": settings.provider,
        "natural_replies": settings.commerce_natural,
        "fast_path": settings.commerce_fast_path,
        "listing_highlights": settings.commerce_listing_highlights,
        "compact_planner": settings.commerce_compact_planner,
        "focused_planner_examples": settings.commerce_focused_planner_examples,
        "planner_prompt_sha256": hashlib.sha256(
            (planner_prompt + SCOPE_PROMPT + STOREFRONT_PROMPT + DIALOGUE_PROMPT).encode()
        ).hexdigest(),
        "code_sha256": {
            name: hashlib.sha256((ROOT / "app" / name).read_bytes()).hexdigest()
            for name in (
                "commerce.py",
                "search_filters.py",
                "catalog_enrichment.py",
                "commerce_literal_search.py",
                "commerce_task_updates.py",
                "product_reranking.py",
                "reranker_fallback.py",
                "commerce_models.py",
                "commerce_prompts.py",
                "commerce_answer.py",
                "commerce_answer_context.py",
                "commerce_feedback.py",
                "commerce_replies.py",
                "commerce_service.py",
                "commerce_performance.py",
                "commerce_recommendations.py",
                "commerce_taxonomy.py",
                "commerce_storefront.py",
                "commerce_browsing.py",
                "commerce_retrieval.py",
                "storefronts.py",
                "search_normalization.py",
                "product_search.py",
                "listing_explanations.py",
                "listing_quality.py",
                "commerce_task_selection.py",
                "conversation_service.py",
                "commerce_store_help.py",
                "sales_requests.py",
                "sales_decision.py",
                "sales_results.py",
                "sales_cart.py",
                "sales_assistant.py",
                "sales_sequence.py",
                "conversation_evaluation.py",
            )
        },
        "case_set_sha256": hashlib.sha256(cases_path.read_bytes()).hexdigest(),
        "cases": [],
    }
    with TemporaryDirectory(prefix="commerce-evaluation-") as tmp:
        with evaluation_client(
            replace(settings, database=str(Path(tmp) / "conversations.sqlite3")),
            portal_sections=sections if portal else (),
        ) as client:
            for case in cases:
                body = {"mode": "commerce"}
                if case.get("storefront_id"):
                    body["storefront_id"] = case["storefront_id"]
                created = client.post("/conversations", json=body)
                created.raise_for_status()
                session = created.json()["id"]
                observed = {**case, "observations": []}
                previous = None
                history = []
                for turn_index, message in enumerate(case["turns"]):
                    response, seconds = client.timed_turn(session, message)
                    payload = response.json()
                    observed["observations"].append(
                        {
                            "message": message,
                            "http_status": response.status_code,
                            "seconds": round(seconds, 4),
                            "response": payload,
                            "scenario_checks": check_turn_expectations(
                                payload,
                                case.get("expectations", [{}] * len(case["turns"]))[turn_index],
                                previous,
                                history=history,
                            ),
                            "storefront_checks": check_storefront_response(
                                case["storefront_id"],
                                payload,
                                case.get("expected_destinations") if turn_index == 0 else None,
                            )
                            if case.get("storefront_id")
                            else None,
                            "preferences": client.get(
                                f"/conversations/{session}/preferences"
                            ).json(),
                        }
                    )
                    previous = payload
                    history.append(payload)
                    print(f"{case['id']}: HTTP {response.status_code}: {message}", flush=True)
                if portal and case.get("verify_cart"):
                    proof = verify_cart(client, session, previous)
                    observed["cart_verification"] = proof
                    checks = observed["observations"][-1]["scenario_checks"]
                    checks["checks"]["persisted_cart"] = proof["passed"]
                    checks["passed"] = all(checks["checks"].values())
                report["cases"].append(observed)
                report["mechanical_metrics"] = dialogue_metrics(report["cases"])
                report["provider_token_usage"] = provider_token_usage(client.app.state.store)
                output.write_text(json.dumps(report, indent=2))
    print(f"Saved {len(cases)} conversations to {output}")


if __name__ == "__main__":
    main()
