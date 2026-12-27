"""Curate a balanced, retail-grade 4-storefront catalog from raw Amazon 2023 archives.

Streams gzipped metadata archives with bounded per-subfamily min-heaps so even the
4 GB Clothing_Shoes_and_Jewelry archive runs with modest RAM, filters out non-retail
junk/misclassifications, and emits a schema-v1 validated snapshot ready for full
PDP enrichment and PostgreSQL import.
"""

import argparse
import gzip
import hashlib
import heapq
import json
import re
import sys
import time
from collections import Counter
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from app.catalog import ROOT, SCHEMA_PATH, SCHEMA_VERSION
from app.catalog_fields import clean_brand_name
from app.catalog_pdp import build_pdp_profile
from app.enrichment_pipeline import fingerprint
from app.storefronts import FAMILY_STOREFRONT
from scripts.catalog_classification import classify_record, score_candidate
from scripts.catalog_records import ASIN_RE, build_v1_record, clean_str, extract_images, parse_price

# Sub-bucket quotas (default 20,000 = 5,000 per storefront)
QUOTAS_20K = {
    # Clothing (5,000) -> domain="fashion", family="apparel"
    "clothing:shirts_tops": 1200,
    "clothing:dresses": 1000,
    "clothing:jackets_outerwear": 900,
    "clothing:sweaters_knitwear": 900,
    "clothing:bottoms_activewear": 1000,
    # Beauty (5,000) -> domain="beauty"
    "beauty:skin_care": 1300,
    "beauty:hair_care": 1100,
    "beauty:makeup": 1100,
    "beauty:fragrance": 700,
    "beauty:personal_care": 350,
    "beauty:shaving": 200,
    "beauty:beauty_tools": 150,
    "beauty:oral_care": 100,
    # Footwear (5,000) -> domain="fashion", family="footwear"
    "footwear:running_shoes": 1100,
    "footwear:sneakers_trainers": 1300,
    "footwear:sandals": 900,
    "footwear:boots": 1000,
    "footwear:loafers_heels_dress": 700,
    # Fashion (5,000) -> domain="fashion"
    "fashion:bags": 1400,
    "fashion:jewelry": 1400,
    "fashion:watches": 900,
    "fashion:accessories": 1300,
}

QUOTAS_10K_LOCAL = {
    "clothing:shirts_tops": 700,
    "clothing:dresses": 500,
    "clothing:jackets_outerwear": 450,
    "clothing:sweaters_knitwear": 450,
    "clothing:bottoms_activewear": 400,
    "beauty:skin_care": 900,
    "beauty:hair_care": 800,
    "beauty:makeup": 750,
    "beauty:fragrance": 500,
    "beauty:personal_care": 250,
    "beauty:shaving": 120,
    "beauty:beauty_tools": 100,
    "beauty:oral_care": 80,
    "footwear:running_shoes": 300,
    "footwear:sneakers_trainers": 450,
    "footwear:sandals": 300,
    "footwear:boots": 300,
    "footwear:loafers_heels_dress": 150,
    "fashion:bags": 600,
    "fashion:jewelry": 900,
    "fashion:watches": 300,
    "fashion:accessories": 700,
}


ARCHIVE_SPECS = [
    {
        "name": "Clothing_Shoes_and_Jewelry",
        "filename": "meta_Clothing_Shoes_and_Jewelry.jsonl.gz",
        "url": "https://mcauleylab.ucsd.edu/public_datasets/data/amazon_2023/raw/meta_categories/meta_Clothing_Shoes_and_Jewelry.jsonl.gz",
        "domain_group": "fashion",
    },
    {
        "name": "Amazon_Fashion",
        "filename": "meta_Amazon_Fashion.jsonl.gz",
        "url": "https://mcauleylab.ucsd.edu/public_datasets/data/amazon_2023/raw/meta_categories/meta_Amazon_Fashion.jsonl.gz",
        "domain_group": "fashion",
    },
    {
        "name": "Beauty_and_Personal_Care",
        "filename": "meta_Beauty_and_Personal_Care.jsonl.gz",
        "url": "https://mcauleylab.ucsd.edu/public_datasets/data/amazon_2023/raw/meta_categories/meta_Beauty_and_Personal_Care.jsonl.gz",
        "domain_group": "beauty",
    },
    {
        "name": "All_Beauty",
        "filename": "meta_All_Beauty.jsonl.gz",
        "url": "https://mcauleylab.ucsd.edu/public_datasets/data/amazon_2023/raw/meta_categories/meta_All_Beauty.jsonl.gz",
        "domain_group": "beauty",
    },
]


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--raw-dir", default="data/public_sources/raw")
    parser.add_argument("--output-dir", default="data/ecommerce_full")
    parser.add_argument(
        "--local-only",
        action="store_true",
        help="Use 10,000-product quotas without Clothing_Shoes_and_Jewelry",
    )
    parser.add_argument(
        "--max-rows-per-archive",
        type=int,
        default=0,
        help="Optional row cap per archive for testing",
    )
    args = parser.parse_args()

    started = time.perf_counter()
    raw_dir = (ROOT / args.raw_dir).resolve()
    output_dir = (ROOT / args.output_dir).resolve()
    quotas = QUOTAS_10K_LOCAL if args.local_only else QUOTAS_20K

    # Bound each min-heap to 2x quota for title deduplication headroom
    heaps = {bucket: [] for bucket in quotas}
    heap_caps = {bucket: max(q * 2, q + 250) for bucket, q in quotas.items()}
    seen_asins = set()
    source_meta = []
    tie_breaker = 0

    for spec in ARCHIVE_SPECS:
        if args.local_only and spec["name"] == "Clothing_Shoes_and_Jewelry":
            continue
        archive_path = raw_dir / spec["filename"]
        if not archive_path.is_file():
            print(f"Skipping missing archive: {archive_path}", flush=True)
            continue

        print(
            f"Scanning {spec['name']} ({archive_path.stat().st_size / (1024**2):.1f} MB)...",
            flush=True,
        )
        row_count = 0
        matched_count = 0
        file_hasher = hashlib.sha256()

        with archive_path.open("rb") as raw_file:
            # Compute archive SHA-256 while streaming through gzip!
            class HashingReader:
                def read(self, n=-1):
                    chunk = raw_file.read(n)
                    if chunk:
                        file_hasher.update(chunk)
                    return chunk

            with gzip.GzipFile(fileobj=HashingReader(), mode="rb") as stream:
                for row_number, line in enumerate(stream, 1):
                    row_count = row_number
                    if args.max_rows_per_archive and row_number > args.max_rows_per_archive:
                        break
                    if row_number % 250_000 == 0:
                        filled = sum(min(len(heaps[b]), quotas[b]) for b in quotas)
                        print(
                            f"  {spec['name']}: {row_number:,} rows scanned | filled={filled:,}/{sum(quotas.values()):,}",
                            flush=True,
                        )
                    # Fast skip: ~85-90% of Amazon 2023 metadata rows have null price.
                    if (
                        b'"price": null,' in line
                        or b'"price": null}' in line
                        or b'"price":null,' in line
                        or b'"price":null}' in line
                    ):
                        continue
                    try:
                        raw = json.loads(line)
                    except ValueError:
                        continue
                    if not isinstance(raw, dict):
                        continue
                    asin = raw.get("parent_asin")
                    if not isinstance(asin, str) or not ASIN_RE.match(asin) or asin in seen_asins:
                        continue
                    price_str = parse_price(raw.get("price"))
                    if price_str is None:
                        continue
                    images = extract_images(raw)
                    if not images:
                        continue
                    bucket, basis_info = classify_record(raw, spec["domain_group"])
                    if bucket is None or bucket not in quotas:
                        continue
                    descs = [
                        clean_str(x)
                        for x in (raw.get("description") or [])
                        if isinstance(x, str) and clean_str(x)
                    ]
                    feats = [
                        clean_str(x)
                        for x in (raw.get("features") or [])
                        if isinstance(x, str) and clean_str(x)
                    ]
                    if not descs and not feats:
                        continue
                    details = raw.get("details") if isinstance(raw.get("details"), dict) else {}
                    raw_brand = next(
                        (
                            clean_str(v)
                            for k, v in details.items()
                            if k.strip().casefold() == "brand"
                            and isinstance(v, str)
                            and clean_str(v)
                        ),
                        None,
                    )
                    brand = clean_brand_name(raw_brand, raw.get("store"))
                    cats = [
                        clean_str(c)
                        for c in (raw.get("categories") or [])
                        if isinstance(c, str) and clean_str(c)
                    ]
                    score = score_candidate(raw, images, brand, cats, descs, feats)

                    h = heaps[bucket]
                    cap = heap_caps[bucket]
                    if len(h) >= cap and score <= h[0][0]:
                        continue

                    seen_asins.add(asin)
                    line_sha = hashlib.sha256(line).hexdigest()
                    tie_breaker += 1
                    entry = (
                        score,
                        tie_breaker,
                        spec["name"],
                        row_number,
                        line_sha,
                        basis_info,
                        raw,
                    )
                    if len(h) < cap:
                        heapq.heappush(h, entry)
                    else:
                        heapq.heapreplace(h, entry)
                    matched_count += 1

        # If we stopped early (--max-rows-per-archive), finish hashing file cleanly
        if args.max_rows_per_archive:
            fp = fingerprint(archive_path)
            archive_sha = fp["sha256"]
        else:
            archive_sha = file_hasher.hexdigest()

        source_meta.append(
            {
                "name": spec["name"],
                "filename": spec["filename"],
                "expected_rows": row_count,
                "sha256": archive_sha,
                "url": spec["url"],
                "bytes": archive_path.stat().st_size,
            }
        )
        print(
            f"Finished {spec['name']}: {row_count:,} rows, {matched_count:,} qualified candidates.",
            flush=True,
        )

    # Select top quota per bucket with normalized title deduplication
    selected_items = []
    seen_titles = set()
    seen_final_asins = set()
    bucket_counts = Counter()

    for bucket, quota in quotas.items():
        candidates = sorted(heaps[bucket], key=lambda x: (-x[0], x[1]))
        subcategory = bucket.split(":", 1)[1]
        for score, _, src_name, row_num, line_sha, basis_info, raw in candidates:
            if bucket_counts[bucket] >= quota:
                break
            asin = raw["parent_asin"]
            if asin in seen_final_asins:
                continue
            norm_title = re.sub(
                r"[^a-z0-9]+", " ", clean_str(raw.get("title", "")).lower()
            ).strip()[:90]
            if norm_title in seen_titles:
                continue
            seen_titles.add(norm_title)
            seen_final_asins.add(asin)
            record = build_v1_record(raw, src_name, row_num, line_sha, bucket, basis_info, score)
            # Ensure every record has a non-empty grounded description right inside document.content
            profile = build_pdp_profile(record, subcategory=subcategory)
            if not record["content"]["description"] and profile["full_description"]:
                record["content"]["description"] = list(profile["full_description"])
                record["content_source_fields"]["description"] = [
                    f"/enriched/description/{i}" for i in range(len(profile["full_description"]))
                ]
            if not record["content"]["features"] and profile["highlights"]:
                record["content"]["features"] = list(profile["highlights"])
                record["content_source_fields"]["features"] = [
                    f"/enriched/features/{i}" for i in range(len(profile["highlights"]))
                ]
            if not record["categories"] and profile["category_path"]:
                record["categories"] = list(profile["category_path"])
            selected_items.append((record, profile, raw, bucket))
            bucket_counts[bucket] += 1

    if not selected_items:
        parser.error(
            "No eligible products found. Check --raw-dir or run scripts/download_catalogs.py. "
            "The current catalog was left unchanged."
        )

    # Deterministic order by product_id
    selected_items.sort(key=lambda item: item[0]["product_id"])

    run_seed = {
        "curation_version": "balanced-ecommerce-v1",
        "local_only": args.local_only,
        "sources": [{"name": s["name"], "sha256": s["sha256"]} for s in source_meta],
        "count": len(selected_items),
    }
    run_id = hashlib.sha256(json.dumps(run_seed, sort_keys=True).encode()).hexdigest()[:20]
    run_dir = output_dir / "runs" / run_id
    run_dir.mkdir(parents=True, exist_ok=True)

    subset_path = run_dir / "subset.jsonl"
    pdp_path = run_dir / "pdp_profiles.jsonl"
    raw_sel_path = run_dir / "raw_selected.jsonl"

    sf_counts = Counter()
    fam_counts = Counter()
    desc_raw_count = 0
    brand_count = 0

    with (
        subset_path.open("w", encoding="utf-8") as sub_out,
        pdp_path.open("w", encoding="utf-8") as pdp_out,
        raw_sel_path.open("w", encoding="utf-8") as raw_out,
    ):
        for record, profile, raw, bucket in selected_items:
            sub_out.write(json.dumps(record, ensure_ascii=False) + "\n")
            pdp_out.write(
                json.dumps(
                    {"product_id": record["product_id"], "profile": profile}, ensure_ascii=False
                )
                + "\n"
            )
            raw_out.write(
                json.dumps(
                    {
                        "product_id": record["product_id"],
                        "bucket": bucket,
                        "details": raw.get("details")
                        if isinstance(raw.get("details"), dict)
                        else {},
                        "raw_description": raw.get("description") or [],
                        "raw_features": raw.get("features") or [],
                    },
                    ensure_ascii=False,
                )
                + "\n"
            )
            fam = record["category"]["family"]
            fam_counts[fam] += 1
            sf_counts[FAMILY_STOREFRONT[fam]] += 1
            if profile["provenance"]["description"] == "raw_listing":
                desc_raw_count += 1
            if record["brand"]:
                brand_count += 1

    report = {
        "run_id": run_id,
        "total_products": len(selected_items),
        "target_products": sum(quotas.values()),
        "storefronts": dict(sf_counts),
        "families": dict(fam_counts),
        "buckets": dict(bucket_counts),
        "raw_description_coverage_pct": round(
            desc_raw_count * 100 / max(1, len(selected_items)), 2
        ),
        "brand_coverage_pct": round(brand_count * 100 / max(1, len(selected_items)), 2),
        "elapsed_seconds": round(time.perf_counter() - started, 2),
    }
    report_path = run_dir / "curation_report.json"
    report_path.write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")

    schema_sha = hashlib.sha256(SCHEMA_PATH.read_bytes()).hexdigest()
    manifest = {
        "schema_version": SCHEMA_VERSION,
        "schema_sha256": schema_sha,
        "run_id": run_id,
        "subset_size": sum(quotas.values()),
        "counts": {"subset_rows": len(selected_items)},
        "sources": source_meta,
        "curation": {"version": "balanced-ecommerce-v1", "local_only": args.local_only},
        "outputs": {
            "subset.jsonl": fingerprint(subset_path),
            "pdp_profiles.jsonl": fingerprint(pdp_path),
            "curation_report.json": fingerprint(report_path),
        },
    }
    manifest_path = run_dir / "manifest.json"
    manifest_path.write_text(json.dumps(manifest, indent=2) + "\n", encoding="utf-8")
    (output_dir / "current.json").write_text(
        json.dumps({"run_id": run_id, "manifest": f"runs/{run_id}/manifest.json"}, indent=2) + "\n",
        encoding="utf-8",
    )

    print(json.dumps(report, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
