"""Check live retrieval, reranking or listing evidence against the configured catalog."""

import argparse
import json
import os
import sys
import time
from datetime import datetime, timezone
from decimal import Decimal
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from dotenv import load_dotenv

from app.catalog import ROOT, connect_database
from app.commerce import explain_products
from app.commerce_models import Concern, ShoppingTask
from app.listing_explanations import evidence_fields
from app.product_search import ProductSearch, ProductSearchRequest

CASES = [
    ("moisturizer for dry skin", {"domain": "beauty", "family": "skin_care", "max_price": "30.00"}),
    ("shampoo for dry hair", {"domain": "beauty", "family": "hair_care", "max_price": "25.00"}),
    (
        "moisturizer for sensitive skin",
        {
            "domain": "beauty",
            "family": "skin_care",
            "max_price": "40.00",
            "attributes": {"fragrance_free": True},
        },
    ),
    ("red lipstick", {"domain": "beauty", "family": "makeup", "max_price": "25.00"}),
    ("floral perfume", {"domain": "beauty", "family": "fragrance", "max_price": "50.00"}),
    ("razor blades", {"domain": "beauty", "family": "shaving", "max_price": "30.00"}),
    ("crossbody handbag", {"domain": "fashion", "family": "bags", "max_price": "40.00"}),
    ("running shoes", {"domain": "fashion", "family": "footwear", "max_price": "75.00"}),
    ("silver necklace", {"domain": "fashion", "family": "jewelry", "max_price": "50.00"}),
    ("cotton t shirt", {"domain": "fashion", "family": "apparel", "max_price": "30.00"}),
    ("shirt", {"domain": "fashion", "max_price": "0.00"}),
    ("moisturizer", {"brand": "__catalog_smoke_nonexistent_brand__"}),
]


def check_filters(row, filters):
    for key in ("domain", "family"):
        if key in filters:
            assert row["category"][key] == filters[key]
    if "max_price" in filters:
        assert Decimal(row["price"]["amount"]) <= Decimal(filters["max_price"])
    for key, value in filters.get("attributes", {}).items():
        assert row["attributes"][key] is not None and row["attributes"][key]["value"] == value


def check_retrieval():
    service = ProductSearch()
    observed = []
    for query, filters in CASES:
        start = time.monotonic()
        response = service.search(
            ProductSearchRequest(query=query, filters=filters, limit=5, rerank=False)
        )
        seconds = time.monotonic() - start
        rows = response["results"]
        assert len(rows) == len({row["product_id"] for row in rows})
        assert len(rows) <= 5
        for row in rows:
            assert row["availability"] is None
            assert row["price"]["currency"] == "USD" and row["price"]["status"] == "historical"
            check_filters(row, filters)
        if response["eligible_products"] == 0:
            assert rows == []
        else:
            assert len(rows) == min(5, response["eligible_products"])
        observed.append(
            {
                "query": query,
                "filters": filters,
                "seconds": round(seconds, 4),
                "eligible_products": response["eligible_products"],
                "build_id": response["build_id"],
                "results": [
                    {
                        "product_id": row["product_id"],
                        "title": row["title"],
                        "historical_price": row["price"]["amount"],
                        "ranking": row["ranking"],
                    }
                    for row in rows
                ],
            }
        )
        print(f"Passed: {query} ({len(rows)} results, {seconds:.3f}s)", flush=True)
    output = ROOT / "data/search/smoke_report.json"
    output.parent.mkdir(parents=True, exist_ok=True)
    report = {
        "passed": True,
        "cases": len(observed),
        "created_at": datetime.now(timezone.utc).isoformat(),
        "evaluation_type": "live execution and structured-constraint smoke checks; no human relevance judgments",
        "observations": observed,
    }
    output.write_text(json.dumps(report, indent=2))
    print(f"Passed {len(observed)} cases. Report: {output}")


def check_reranking():
    service = ProductSearch()
    observations = []
    # Check the two known mismatch queries first, then the remaining smoke cases.
    cases = sorted(CASES, key=lambda item: item[0] not in {"running shoes", "razor blades"})
    for query, filters in cases:
        before = service.search(
            ProductSearchRequest(query=query, filters=filters, limit=20, rerank=False)
        )
        start = time.perf_counter()
        after = service.search(ProductSearchRequest(query=query, filters=filters, limit=20))
        seconds = time.perf_counter() - start
        before_ids = [row["product_id"] for row in before["results"]]
        after_ids = [row["product_id"] for row in after["results"]]
        assert set(after_ids) == set(before_ids) and len(after_ids) == len(set(after_ids))
        assert before["build_id"] == after["build_id"]
        assert before["filters_applied"] == after["filters_applied"]
        for row in after["results"]:
            check_filters(row, filters)
        if after_ids:
            assert after["reranking"]["applied"]
            scores = [row["ranking"]["rerank_score"] for row in after["results"]]
            assert scores == sorted(scores, reverse=True)
        else:
            assert after["reranking"]["reason"] == "no_candidates"

        def summarize(rows):
            return [
                {"product_id": row["product_id"], "title": row["title"], "ranking": row["ranking"]}
                for row in rows
            ]

        observations.append(
            {
                "query": query,
                "filters": filters,
                "seconds": round(seconds, 4),
                "reranking": after["reranking"],
                "baseline": summarize(before["results"]),
                "reranked": summarize(after["results"]),
            }
        )
        top = after["results"][0]["title"] if after_ids else "<empty>"
        print(f"Passed: {query} ({seconds:.3f}s) -> {top[:160]}", flush=True)
    output = ROOT / "data/search/reranking_report.json"
    output.parent.mkdir(parents=True, exist_ok=True)
    report = {
        "passed": True,
        "cases": len(observations),
        "created_at": datetime.now(timezone.utc).isoformat(),
        "evaluation_type": "live candidate-identity/constraint checks and ranking observations; no human relevance qrels",
        "observations": observations,
    }
    output.write_text(json.dumps(report, indent=2))
    print(f"Passed {len(observations)} cases. Report: {output}")


def check_explanations():
    search = ProductSearch()
    observations = []
    cases = [
        (
            "moisturizer for dry skin and brightening",
            ["dry skin", "lightens my face", "kess chemincal"],
            {"domain": "beauty", "family": "skin_care", "max_price": "30.00"},
        ),
        (
            "cotton shirt with pockets",
            ["cotton", "pockets"],
            {"domain": "fashion", "family": "apparel", "max_price": "40.00"},
        ),
    ]
    for query, concerns, filters in cases:
        request = ProductSearchRequest(query=query, concerns=concerns, filters=filters, limit=3)
        response = search.search(request)
        assert response["results"] and response["reranking"]["applied"]
        task = ShoppingTask(
            id=1,
            query=query,
            filters=request.filters,
            needs=[Concern(value=value, evidence=value) for value in concerns],
        )
        products = explain_products(response["results"], task)
        with connect_database(
            os.getenv("CATALOG_DATABASE_URL", "postgresql:///conversational_commerce")
        ) as db:
            for row in products:
                stored = db.execute(
                    """SELECT p.document FROM commerce.catalog_products p
                    JOIN commerce.search_builds b ON p.import_id=b.import_id
                    WHERE b.build_id=%s AND p.product_id=%s""",
                    (response["build_id"], row["product_id"]),
                ).fetchone()[0]
                assert row["attributes"] == stored["attributes"]
                assert row["price"] == stored["price"]
                assert row["selected_observation"] == stored["selected_observation"]
                assert [item["concern"] for item in row["concern_evidence"]] == concerns
                source_fields = list(evidence_fields(stored))
                for item in row["concern_evidence"]:
                    for evidence in item["evidence"]:
                        assert any(
                            field == evidence["field"] and evidence["text"] in text
                            for field, text in source_fields
                        )
                    if item["concern"] == "kess chemincal":
                        assert item["status"] == "needs_clarification" and not item["evidence"]
                assert row["variant_metadata"]["purchasable_variants"] is None
        observations.append(
            {"query": query, "build_id": response["build_id"], "products": products}
        )
        print(f"Verified {len(products)} product cards for {query}", flush=True)
    output = ROOT / "data/search/listing_explanations_report.json"
    output.parent.mkdir(parents=True, exist_ok=True)
    output.write_text(
        json.dumps(
            {
                "passed": True,
                "created_at": datetime.now(timezone.utc).isoformat(),
                "evaluation_type": "Live retrieval, reranking and exact quote provenance; no human relevance judgments",
                "observations": observations,
            },
            indent=2,
        )
    )
    print(f"Report: {output}")


def main():
    checks = {
        "retrieval": check_retrieval,
        "reranking": check_reranking,
        "explanations": check_explanations,
    }
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--case", choices=[*checks, "all"], default="retrieval")
    args = parser.parse_args()
    load_dotenv(ROOT / ".env")
    for name, check in checks.items():
        if args.case in (name, "all"):
            check()


if __name__ == "__main__":
    main()
