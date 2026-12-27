"""Normalize raw archive fields into schema-v1 catalog records."""

import re
from decimal import Decimal, InvalidOperation
from html import unescape

from app import catalog_enrichment
from app.catalog import SCHEMA_VERSION
from app.catalog_fields import clean_brand_name

ASIN_RE = re.compile(r"^[A-Z0-9]{10}$")
PRICE_RE = re.compile(r"^\$?\s*([0-9]+(?:\.[0-9]{1,2})?)$")


BUCKET_DOMAIN_FAMILY = {
    "clothing:shirts_tops": ("fashion", "apparel"),
    "clothing:dresses": ("fashion", "apparel"),
    "clothing:jackets_outerwear": ("fashion", "apparel"),
    "clothing:sweaters_knitwear": ("fashion", "apparel"),
    "clothing:bottoms_activewear": ("fashion", "apparel"),
    "beauty:skin_care": ("beauty", "skin_care"),
    "beauty:hair_care": ("beauty", "hair_care"),
    "beauty:makeup": ("beauty", "makeup"),
    "beauty:fragrance": ("beauty", "fragrance"),
    "beauty:personal_care": ("beauty", "personal_care"),
    "beauty:shaving": ("beauty", "shaving"),
    "beauty:beauty_tools": ("beauty", "beauty_tools"),
    "beauty:oral_care": ("beauty", "oral_care"),
    "footwear:running_shoes": ("fashion", "footwear"),
    "footwear:sneakers_trainers": ("fashion", "footwear"),
    "footwear:sandals": ("fashion", "footwear"),
    "footwear:boots": ("fashion", "footwear"),
    "footwear:loafers_heels_dress": ("fashion", "footwear"),
    "fashion:bags": ("fashion", "bags"),
    "fashion:jewelry": ("fashion", "jewelry"),
    "fashion:watches": ("fashion", "watches"),
    "fashion:accessories": ("fashion", "accessories"),
}


def clean_str(val):
    if not isinstance(val, str):
        return ""
    return " ".join(unescape(re.sub(r"<[^>]*>", " ", val)).split()).strip()


def parse_price(raw_price):
    if raw_price is None or isinstance(raw_price, bool):
        return None
    if isinstance(raw_price, (int, float)):
        val = Decimal(str(raw_price))
    elif isinstance(raw_price, str):
        m = PRICE_RE.match(raw_price.strip())
        if not m:
            return None
        try:
            val = Decimal(m.group(1))
        except InvalidOperation:
            return None
    else:
        return None
    if not val.is_finite() or val < Decimal("3.00") or val > Decimal("2500.00"):
        return None
    return f"{val.quantize(Decimal('0.01')):.2f}"


def extract_images(raw):
    urls = []
    seen = set()
    for img in raw.get("images") or ():
        if not isinstance(img, dict):
            continue
        url = img.get("hi_res") or img.get("large") or img.get("thumb")
        if isinstance(url, str) and url.startswith(("http://", "https://")) and url not in seen:
            seen.add(url)
            urls.append(url)
            if len(urls) >= 8:
                break
    return urls


def build_v1_record(raw, source_name, row_number, line_sha256, bucket, basis_info, score):
    parent_asin = raw["parent_asin"]
    title = clean_str(raw["title"])
    price_str = parse_price(raw.get("price"))
    images = extract_images(raw)
    cats = [
        clean_str(c) for c in (raw.get("categories") or []) if isinstance(c, str) and clean_str(c)
    ]
    descs_raw = raw.get("description") or []
    feats_raw = raw.get("features") or []

    desc_texts, desc_fields = [], []
    for idx, item in enumerate(descs_raw):
        cleaned = clean_str(item)
        if cleaned:
            desc_texts.append(cleaned)
            desc_fields.append(f"/description/{idx}")
            if len(desc_texts) >= 6:
                break

    feat_texts, feat_fields = [], []
    for idx, item in enumerate(feats_raw):
        cleaned = clean_str(item)
        if cleaned:
            feat_texts.append(cleaned)
            feat_fields.append(f"/features/{idx}")
            if len(feat_texts) >= 8:
                break

    details = raw.get("details") if isinstance(raw.get("details"), dict) else {}
    raw_brand = None
    brand_field = None
    for k, v in details.items():
        if k.strip().casefold() == "brand" and isinstance(v, str) and clean_str(v):
            raw_brand = clean_str(v)
            brand_field = "/details/" + k.replace("~", "~0").replace("/", "~1")
            break
    raw_store = clean_str(raw.get("store")) or None
    resolved_brand = clean_brand_name(raw_brand, raw_store)
    if resolved_brand:
        brand_claim = {
            "value": resolved_brand,
            "field": brand_field
            if raw_brand and clean_brand_name(raw_brand) == resolved_brand
            else "/store",
            "status": "listing_claim",
        }
    else:
        brand_claim = None

    domain, family = BUCKET_DOMAIN_FAMILY[bucket]
    basis, ev_field, ev_text = basis_info

    r_avg = raw.get("average_rating")
    r_cnt = raw.get("rating_number")
    rating = {
        "average": round(float(r_avg), 2)
        if isinstance(r_avg, (int, float)) and 0 <= float(r_avg) <= 5
        else None,
        "count": int(r_cnt) if isinstance(r_cnt, int) and r_cnt >= 0 else None,
    }

    obs = {"source": source_name, "row": row_number, "record_sha256": line_sha256}
    record = {
        "schema_version": SCHEMA_VERSION,
        "product_id": f"amazon:{parent_asin}",
        "parent_asin": parent_asin,
        "title": title,
        "category": {
            "domain": domain,
            "family": family,
            "basis": basis,
            "evidence": {"field": ev_field, "text": ev_text},
        },
        "brand": brand_claim,
        "store": raw_store,
        "price": {
            "amount": price_str,
            "currency": "USD",
            "status": "historical",
            "parse_status": "valid",
            "field": "/price",
            "observed_value": raw.get("price"),
        },
        "categories": cats,
        "attributes": {},
        "content": {"description": desc_texts, "features": feat_texts},
        "content_source_fields": {"description": desc_fields, "features": feat_fields},
        "image_urls": images,
        "rating": rating,
        "availability": None,
        "selected_observation": obs,
        "observations": [{**obs, "selected": True}],
        "quality": {
            "score": int(score),
            "warnings": [],
            "conflicting_fields": [],
            "eligible_for_subset": True,
        },
    }
    return catalog_enrichment.enrich_record(record, raw)
