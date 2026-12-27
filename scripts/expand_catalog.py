"""Add verified apparel basics to a separate snapshot without retiring existing SKUs."""

import argparse
import gzip
import hashlib
import json
import re
import sys
from collections import Counter
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from app.catalog_pdp import build_pdp_profile
from app.enrichment_pipeline import fingerprint
from scripts.catalog_attributes import extract_extended_attributes
from scripts.catalog_classification import GLOBAL_JUNK
from scripts.catalog_records import ASIN_RE, build_v1_record, extract_images, parse_price

QUOTAS = {"baby_socks": 50, "socks": 100, "handkerchiefs": 30}


def basic(title):
    if not 10 <= len(title) <= 260 or GLOBAL_JUNK.search(title):
        return None
    if re.search(r"\b(handkerchiefs?|hankies)\b", title, re.I):
        if not re.search(
            r"\b(ties?|shirts?|dress(?:es)?|skirts?|hem|suits?|blazers?|bandanas?|headbands?|scarves|cufflinks?|dance|towels?|props?|decor)\b",
            title,
            re.I,
        ):
            return "handkerchiefs"
    if re.search(r"\bsocks?\b", title, re.I) and not re.search(
        r"\b(shoes?|gloves?|masks?|insoles?|slippers?|booties|shoe|peel|moisturizing|yoda|hats?|dolls?|mittens?|sock aid|clips?|organizers?|holders?|garters?|baby (pink|blue)|shoelaces?|costumes?|cosplay|shirts?|skirts?|headbands?|necklaces?|shorts|sleeves?|compression|medical|brace|dryer|wash bags?)\b",
        title,
        re.I,
    ):
        return (
            "baby_socks"
            if re.search(r"\b(baby|babies|infants?|newborns?)\b", title, re.I)
            else "socks"
        )
    return None


def additions(archive, existing):
    found = Counter()
    titles = set()
    with gzip.open(archive, "rb") as stream:
        for number, line in enumerate(stream, 1):
            if b'"price": null' in line or not re.search(rb"sock|handkerchief|hankies", line, re.I):
                continue
            raw = json.loads(line)
            title = " ".join((raw.get("title") or "").split())
            kind = basic(title)
            asin = raw.get("parent_asin") or ""
            if (
                not kind
                or found[kind] >= QUOTAS[kind]
                or not ASIN_RE.fullmatch(asin)
                or "amazon:" + asin in existing
                or title.casefold() in titles
            ):
                continue
            if (
                not parse_price(raw.get("price"))
                or not extract_images(raw)
                or not (raw.get("description") or raw.get("features"))
            ):
                continue
            row = build_v1_record(
                raw,
                "Amazon_Fashion",
                number,
                hashlib.sha256(line).hexdigest(),
                "clothing:bottoms_activewear",
                ("title_rule", "/title", title[:120]),
                1,
            )
            info = {
                "product_id": row["product_id"],
                "bucket": "clothing:" + kind,
                "details": raw.get("details") or {},
                "raw_description": raw.get("description") or [],
                "raw_features": raw.get("features") or [],
            }
            row = extract_extended_attributes(row, info)
            if not row.get("brand") or not (
                row["content"]["description"] or row["content"]["features"]
            ):
                continue
            term = re.search(r"\b(handkerchiefs?|hankies|socks?)\b", title, re.I)
            row["attributes"]["product_type"] = {
                "value": term[0],
                "field": "/title",
                "status": "listing_claim",
            }
            pid = row["product_id"]
            profile = build_pdp_profile(row, subcategory=kind)
            existing.add(pid)
            titles.add(title.casefold())
            found[kind] += 1
            yield row, {"product_id": pid, "profile": profile}, info


def expand(source, archive, target):
    path = source / json.loads((source / "current.json").read_text())["manifest"]
    manifest = json.loads(path.read_text())
    origin = next(item for item in manifest["sources"] if item["name"] == "Amazon_Fashion")
    if fingerprint(archive)["sha256"] != origin["sha256"]:
        raise ValueError("Archive differs from the selected catalog source")
    files = ["subset.jsonl", "pdp_profiles.jsonl", "raw_selected.jsonl"]
    for name in files[:2]:
        if fingerprint(path.parent / name) != manifest["outputs"][name]:
            raise ValueError("Parent catalog checksum mismatch")
    with (path.parent / files[0]).open() as f:
        existing = {json.loads(line)["product_id"] for line in f}
    size = len(existing)
    rows = list(additions(archive, existing))
    counts = Counter(row[2]["bucket"] for row in rows)
    if not all(counts["clothing:" + k] for k in QUOTAS):
        raise ValueError(f"Insufficient new basics: {counts}")
    digest = hashlib.sha256(path.read_bytes())
    digest.update(json.dumps(rows, sort_keys=True).encode())
    run = digest.hexdigest()[:20]
    out = target / "runs" / run
    out.mkdir(parents=True, exist_ok=False)
    manifest.update(
        run_id=run,
        parent_run_id=manifest["run_id"],
        additions=dict(counts),
        counts={"subset_rows": len(existing)},
        subset_size=len(existing),
        outputs={},
    )
    for index, name in enumerate(files):
        with (path.parent / name).open("rb") as src, (out / name).open("wb") as dst:
            seen = set()
            for line in src:
                seen.add(json.loads(line)["product_id"])
                dst.write(line)
            if len(seen) != size or not seen <= existing:
                raise ValueError("Parent data mismatch")
            for row in rows:
                dst.write((json.dumps(row[index], ensure_ascii=False) + "\n").encode())
        manifest["outputs"][name] = fingerprint(out / name)
    (out / "manifest.json").write_text(json.dumps(manifest, indent=2) + "\n")
    with (target / "current.json").open("x") as f:
        json.dump({"run_id": run, "manifest": f"runs/{run}/manifest.json"}, f)
    print(run, len(existing), counts)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--source", type=Path, default=Path("data/ecommerce_full"))
    parser.add_argument(
        "--archive", type=Path, default=Path("data/public_sources/raw/meta_Amazon_Fashion.jsonl.gz")
    )
    parser.add_argument("--target", type=Path, required=True)
    args = parser.parse_args()
    expand(args.source, args.archive, args.target)
