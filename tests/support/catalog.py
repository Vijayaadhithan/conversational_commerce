"""Catalog records and immutable source snapshots for tests."""

import hashlib
import json

from app import catalog


def product(asin="B000000001", price="12.30"):
    observation = {"source": "Fixture", "row": 1, "record_sha256": "a" * 64}
    return {
        "schema_version": "1.0.0",
        "product_id": "amazon:" + asin,
        "parent_asin": asin,
        "title": "Example moisturizer",
        "category": {
            "domain": "beauty",
            "family": "skin_care",
            "basis": "title_rule",
            "evidence": {"field": "/title", "text": "Example moisturizer"},
        },
        "brand": None,
        "store": None,
        "price": {
            "amount": price,
            "currency": "USD",
            "status": "historical",
            "parse_status": "valid",
            "field": "/price",
            "observed_value": price,
        },
        "categories": [],
        "attributes": {"fragrance_free": None, "skin_type": None},
        "content": {"description": ["An explicit listing description."], "features": []},
        "content_source_fields": {"description": ["/description/0"], "features": []},
        "image_urls": [],
        "rating": {"average": None, "count": None},
        "availability": None,
        "selected_observation": observation,
        "observations": [{**observation, "selected": True}],
        "quality": {
            "score": 5,
            "warnings": [],
            "conflicting_fields": [],
            "eligible_for_subset": True,
        },
    }


def make_source(root, records=None):
    records = records if records is not None else [product()]
    data = b"".join((json.dumps(row, ensure_ascii=False) + "\n").encode() for row in records)
    run_id = hashlib.sha256(data).hexdigest()[:20]
    run = root / "runs" / run_id
    run.mkdir(parents=True, exist_ok=True)
    (run / "subset.jsonl").write_bytes(data)
    manifest = {
        "schema_version": "1.0.0",
        "run_id": run_id,
        "subset_size": max(1, len(records)),
        "schema_sha256": hashlib.sha256(catalog.SCHEMA_PATH.read_bytes()).hexdigest(),
        "sources": [{"name": "Fixture", "expected_rows": 10}],
        "counts": {"subset_rows": len(records)},
        "outputs": {
            "subset.jsonl": {"bytes": len(data), "sha256": hashlib.sha256(data).hexdigest()}
        },
    }
    (run / "manifest.json").write_text(json.dumps(manifest))
    (root / "current.json").write_text(
        json.dumps({"run_id": run_id, "manifest": f"runs/{run_id}/manifest.json"})
    )
    return root, run, manifest


def listing(*features):
    row = product()
    row["content"]["features"] = list(features)
    row["content_source_fields"]["features"] = [f"/features/{i}" for i in range(len(features))]
    return row
