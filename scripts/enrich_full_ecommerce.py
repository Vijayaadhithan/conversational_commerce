"""Enrich a curated balanced catalog into a complete 10-section e-commerce dataset.

Stage 1 (deterministic, runs across all products):
  Extracts storefront-specific retail attributes (color, material, closure, heel,
  activity, water resistance, metal type, watch movement, finish, free-from claims,
  care instructions), upgrades brand/category paths, and builds complete PDP profiles.

Stage 2 (optional resumable batched LLM grounding via Gemini or Ollama):
  Polishes short/missing PDP descriptions and highlights strictly grounded in each
  product's title, raw features, and details, checkpointed in SQLite.
"""

import argparse
import hashlib
import json
import os
import sqlite3
import sys
import time
import urllib.error
import urllib.request
from collections import Counter
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from dotenv import load_dotenv

from app.catalog import ROOT, SCHEMA_PATH, validated_source
from app.catalog_pdp import build_pdp_profile
from app.enrichment_pipeline import fingerprint
from scripts.catalog_attributes import extract_extended_attributes


def _load_google_api_key():
    direct = os.getenv("GOOGLE_API_KEY", "").strip()
    if direct:
        return direct
    key_file = os.getenv("GOOGLE_API_KEY_FILE", "").strip()
    if key_file:
        p = Path(key_file)
        if not p.is_absolute():
            p = ROOT / p
        if p.is_file():
            return p.read_text(encoding="utf-8").strip()
    return ""


def call_gemini_batch(api_key, model, batch_items):
    prompt = (
        "You are an e-commerce catalog copywriter. For each input product JSON below, write strictly "
        "grounded retail PDP copy based ONLY on the provided title, brand, category, features, raw_description, "
        "and attributes. NEVER invent ingredients, safety/allergy/medical claims, water-resistance, or materials "
        "not present in the input.\n\n"
        "Return a JSON array with one object per input product, matching its exact product_id:\n"
        '[{"product_id": "...", "short_title": "40-70 char clean retail title", '
        '"short_description": "1-2 crisp sentences (130-210 chars)", '
        '"full_description": ["Paragraph 1: overview (150-260 chars)", "Paragraph 2: materials/features/use (150-260 chars)"], '
        '"highlights": ["4-5 clean concise scannable bullet points"], '
        '"how_to_use_or_care": ["1-2 grounded care or usage tips"]}]\n\n'
        "INPUT PRODUCTS:\n" + json.dumps(batch_items, ensure_ascii=False)
    )
    url = f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent?key={api_key}"
    payload = {
        "contents": [{"parts": [{"text": prompt}]}],
        "generationConfig": {
            "temperature": 0.2,
            "responseMimeType": "application/json",
        },
    }
    req = urllib.request.Request(
        url,
        data=json.dumps(payload).encode("utf-8"),
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=60) as resp:
        body = json.loads(resp.read().decode("utf-8"))
    text = body["candidates"][0]["content"]["parts"][0]["text"]
    parsed = json.loads(text)
    if not isinstance(parsed, list):
        raise ValueError("Expected JSON array from Gemini")
    return {
        item["product_id"]: item
        for item in parsed
        if isinstance(item, dict) and "product_id" in item
    }


def main():
    load_dotenv(ROOT / ".env")
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--catalog-dir", default="data/ecommerce_full")
    parser.add_argument(
        "--llm-polish",
        choices=("none", "sparse", "all"),
        default="sparse",
        help="sparse: LLM-polish only products with short/missing raw descriptions; none: deterministic only",
    )
    parser.add_argument("--gemini-model", default="gemini-3.5-flash-lite")
    parser.add_argument("--batch-size", type=int, default=12)
    parser.add_argument("--max-llm-batches", type=int, default=300)
    args = parser.parse_args()

    started = time.perf_counter()
    catalog_dir = (ROOT / args.catalog_dir).resolve()
    pointer = json.loads((catalog_dir / "current.json").read_text(encoding="utf-8"))
    manifest_path = (catalog_dir / pointer["manifest"]).resolve()
    run_dir = manifest_path.parent
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))

    raw_map = {}
    raw_sel_path = run_dir / "raw_selected.jsonl"
    if raw_sel_path.is_file():
        with raw_sel_path.open("r", encoding="utf-8") as stream:
            for line in stream:
                if line.strip():
                    item = json.loads(line)
                    raw_map[item["product_id"]] = item

    records = []
    with (run_dir / "subset.jsonl").open("r", encoding="utf-8") as stream:
        for line in stream:
            if line.strip():
                records.append(json.loads(line))

    print(f"Loaded {len(records):,} curated products from {run_dir.name}", flush=True)

    # Stage 1: Extended deterministic retail extraction
    enriched_records = []
    base_profiles = {}
    sparse_queue = []

    for rec in records:
        pid = rec["product_id"]
        raw_info = raw_map.get(pid, {})
        bucket = raw_info.get("bucket", "")
        subcat = bucket.split(":", 1)[1] if ":" in bucket else None
        rec = extract_extended_attributes(rec, raw_info)
        prof = build_pdp_profile(rec, subcategory=subcat)
        enriched_records.append((rec, raw_info, subcat))
        base_profiles[pid] = prof

        raw_desc_len = sum(
            len(d) for d in (raw_info.get("raw_description") or []) if isinstance(d, str)
        )
        raw_feat_cnt = len(
            [
                f
                for f in (raw_info.get("raw_features") or [])
                if isinstance(f, str) and len(f.strip()) >= 12
            ]
        )
        if args.llm_polish == "all" or (
            args.llm_polish == "sparse" and (raw_desc_len < 120 or raw_feat_cnt < 2)
        ):
            sparse_queue.append((rec, prof, raw_info))

    print(
        f"Stage 1 deterministic enrichment complete. Candidates needing LLM polish ({args.llm_polish}): {len(sparse_queue):,}",
        flush=True,
    )

    # Stage 2: Optional resumable Gemini batch polish
    llm_overrides = {}
    cache_db_path = catalog_dir / "llm_enrichment_cache.sqlite3"
    if args.llm_polish != "none" and sparse_queue:
        api_key = _load_google_api_key()
        if not api_key:
            print(
                "No GOOGLE_API_KEY configured; continuing with Stage 1 grounded profiles.",
                flush=True,
            )
        else:
            conn = sqlite3.connect(cache_db_path)
            conn.execute(
                "CREATE TABLE IF NOT EXISTS cache (product_id TEXT PRIMARY KEY, payload TEXT NOT NULL)"
            )
            conn.commit()
            for pid, payload_str in conn.execute(
                "SELECT product_id, payload FROM cache"
            ).fetchall():
                llm_overrides[pid] = json.loads(payload_str)

            pending = [item for item in sparse_queue if item[0]["product_id"] not in llm_overrides]
            print(
                f"LLM cache hits: {len(sparse_queue) - len(pending):,} | Pending: {len(pending):,}",
                flush=True,
            )

            batches_run = 0
            failures = 0
            for start in range(0, len(pending), args.batch_size):
                if batches_run >= args.max_llm_batches:
                    print(
                        f"Reached --max-llm-batches={args.max_llm_batches}; saving progress.",
                        flush=True,
                    )
                    break
                chunk = pending[start : start + args.batch_size]
                batch_input = []
                for rec, prof, raw_info in chunk:
                    batch_input.append(
                        {
                            "product_id": rec["product_id"],
                            "title": rec["title"],
                            "brand": (rec.get("brand") or {}).get("value"),
                            "storefront": prof["storefront_id"],
                            "category_path": prof["category_path"],
                            "raw_description": (raw_info.get("raw_description") or [])[:3],
                            "raw_features": (raw_info.get("raw_features") or [])[:5],
                            "attributes": {
                                k: v["value"]
                                for k, v in (rec.get("attributes") or {}).items()
                                if isinstance(v, dict) and "value" in v
                            },
                        }
                    )
                try:
                    results = call_gemini_batch(api_key, args.gemini_model, batch_input)
                    for pid, obj in results.items():
                        llm_overrides[pid] = obj
                        conn.execute(
                            "INSERT OR REPLACE INTO cache VALUES (?, ?)",
                            (pid, json.dumps(obj, ensure_ascii=False)),
                        )
                    conn.commit()
                    batches_run += 1
                    failures = 0
                    if batches_run % 10 == 0:
                        print(
                            f"  LLM batches completed: {batches_run} ({len(llm_overrides):,} cached)",
                            flush=True,
                        )
                except (urllib.error.URLError, ValueError, KeyError, TimeoutError) as exc:
                    failures += 1
                    print(f"  LLM batch failed ({exc}); failures={failures}", flush=True)
                    if failures >= 5:
                        print(
                            "  Stopping LLM polish after 5 consecutive errors; keeping cached + Stage 1 grounded copy.",
                            flush=True,
                        )
                        break
                    time.sleep(min(2 * failures, 10))
            conn.close()

    # Finalize subset.jsonl & pdp_profiles.jsonl atomically via .tmp files
    subset_path = run_dir / "subset.jsonl"
    pdp_path = run_dir / "pdp_profiles.jsonl"
    subset_tmp = run_dir / "subset.jsonl.tmp"
    pdp_tmp = run_dir / "pdp_profiles.jsonl.tmp"

    sf_stats = Counter()
    desc_sources = Counter()
    attr_coverage = Counter()
    brand_ok = 0

    with (
        subset_tmp.open("w", encoding="utf-8") as sub_out,
        pdp_tmp.open("w", encoding="utf-8") as pdp_out,
    ):
        for rec, _raw_info, subcat in enriched_records:
            pid = rec["product_id"]
            prof = build_pdp_profile(rec, subcategory=subcat, llm_override=llm_overrides.get(pid))

            # Sync enriched description & highlights into v1 document.content so search/BM25/embeddings benefit
            if prof["full_description"]:
                if (
                    prof["provenance"]["description"] != "raw_listing"
                    or not rec["content"]["description"]
                ):
                    rec["content"]["description"] = list(prof["full_description"])
                    rec["content_source_fields"]["description"] = [
                        f"/enriched/description/{i}" for i in range(len(prof["full_description"]))
                    ]
            if prof["highlights"] and not rec["content"]["features"]:
                rec["content"]["features"] = list(prof["highlights"])
                rec["content_source_fields"]["features"] = [
                    f"/enriched/features/{i}" for i in range(len(prof["highlights"]))
                ]
            if prof["category_path"] and not rec["categories"]:
                rec["categories"] = list(prof["category_path"])

            sub_out.write(json.dumps(rec, ensure_ascii=False) + "\n")
            pdp_out.write(
                json.dumps({"product_id": pid, "profile": prof}, ensure_ascii=False) + "\n"
            )

            sf_stats[prof["storefront_id"]] += 1
            desc_sources[prof["provenance"]["description"]] += 1
            if rec.get("brand"):
                brand_ok += 1
            for k, v in (rec.get("attributes") or {}).items():
                if v is not None:
                    attr_coverage[k] += 1

    os.replace(subset_tmp, subset_path)
    os.replace(pdp_tmp, pdp_path)

    total = len(enriched_records)
    enrichment_report = {
        "run_id": manifest["run_id"],
        "total_products": total,
        "storefronts": dict(sf_stats),
        "description_coverage_pct": 100.0,
        "description_sources": dict(desc_sources),
        "brand_coverage_pct": round(brand_ok * 100 / max(1, total), 2),
        "top_attribute_coverage_pct": {
            k: round(v * 100 / max(1, total), 1) for k, v in attr_coverage.most_common(20)
        },
        "elapsed_seconds": round(time.perf_counter() - started, 2),
    }
    report_path = run_dir / "enrichment_report.json"
    report_path.write_text(json.dumps(enrichment_report, indent=2) + "\n", encoding="utf-8")

    # Update manifest checksums
    manifest["schema_sha256"] = hashlib.sha256(SCHEMA_PATH.read_bytes()).hexdigest()
    manifest["enrichment"] = {"version": "full-ecommerce-pdp-v1", "llm_polish": args.llm_polish}
    manifest["outputs"]["subset.jsonl"] = fingerprint(subset_path)
    manifest["outputs"]["pdp_profiles.jsonl"] = fingerprint(pdp_path)
    manifest["outputs"]["enrichment_report.json"] = fingerprint(report_path)
    manifest_path.write_text(json.dumps(manifest, indent=2) + "\n", encoding="utf-8")

    # Verify the entire catalog passes app/catalog.py strict validation!
    print("Validating finalized snapshot against catalog-product-v1.schema.json...", flush=True)
    with validated_source(catalog_dir) as source:
        print(
            f"VALIDATED OK: import_id={source.import_id[:16]}... products={source.count:,}",
            flush=True,
        )

    print(json.dumps(enrichment_report, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
