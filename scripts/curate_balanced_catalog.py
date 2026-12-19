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
from decimal import Decimal, InvalidOperation
from html import unescape
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from app import catalog_enrichment
from app.catalog import ROOT, SCHEMA_PATH, SCHEMA_VERSION
from app.catalog_pdp import build_pdp_profile, clean_brand_name
from app.storefronts import FAMILY_STOREFRONT

ASIN_RE = re.compile(r"^[A-Z0-9]{10}$")
PRICE_RE = re.compile(r"^\$?\s*([0-9]+(?:\.[0-9]{1,2})?)$")

# Hard junk exclusions across retail storefronts
GLOBAL_JUNK = re.compile(
    r"\b(books?|paperback|hardcover|kindle edition|audiobook|manuals?|guidebook|"
    r"sketchbooks?|coloring book|auctions?|catalog(?:ue)?|sewing patterns?|"
    r"doll(?:s|'s)? (?:clothes|dress|shoes?|outfits?)|barbie|american girl doll|"
    r"action figures?|figma|fishing rods?|rod covers?|diy kits?|empty bottles?|"
    r"perfume making|costume (?:props?|wings?|glass slipper)|photography props?|"
    r"replacement (?:parts?|straps?|bands?|heels?|buckles?|clasps?|zippers?)|"
    r"organizers?|drawer inserts?|closet hangers?|mannequin|display stands?|"
    r"gift cards?|warranty plan|protection plan|faucets?|power ?banks?)\b",
    re.I,
)
FOOTWEAR_JUNK = re.compile(
    r"\b(charms?|cleaners?|insoles?|shoelaces?|shoe laces?|laces?|socks?|key[- ]?(?:chains?|rings?)|"
    r"shoe trees?|boot (?:trays?|holders?|shapers?|jacks?)|toe guards?|heel (?:cups?|pads?|grips?|sleeves?)|"
    r"cushions?|shoe polish|polish kit|deodorizers?|shoe horns?|shoe bags?|shoe racks?|"
    r"foot (?:masks?|peels?|creams?|files?|scrubs?)|pedicure|sock masques?|"
    r"[0-9]+[- ]pair pack.*shoe(?: size)? [0-9])\b",
    re.I,
)
WATCH_JUNK = re.compile(
    r"\b(watch (?:bands?|straps?|links?|winders?|cases?|boxes?|batteries?|tools?|repair|protectors?)|"
    r"compatible with apple watch|for apple watch|screen protectors?|charging docks?)\b",
    re.I,
)
BAG_JUNK = re.compile(
    r"\b(bag organizers?|purse inserts?|replacement straps?|dust bags?|manicure sets?|"
    r"trash bags?|garbage bags?|ziploc|vacuum bags?|gift bags?|paper bags?|ice bags?)\b",
    re.I,
)
CLOTHING_JUNK = re.compile(
    r"\b(foot (?:masks?|peels?|creams?)|pedicure|beauty case|makeup bag|eyelash extensions?|"
    r"heel sleeves?|moisturizing socks?|compression sleeves?|elbow brace|knee brace|"
    r"dress (?:socks?|shoes?|patterns?)|shirt stays?|collar stays?|lint rollers?|garment bags?)\b",
    re.I,
)
BEAUTY_JUNK = re.compile(
    r"\b(pumps? only|empty dispensers?|refillable bottles?|tattoo (?:designs?|machines?|needles?)|"
    r"salon chairs?|barber capes?|display racks?|acrylic organizers?)\b",
    re.I,
)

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

# Classification patterns
RE_RUNNING = re.compile(r"\brunning\b.*\b(shoes?|sneakers?|trainers?)\b|\btrail running\b", re.I)
RE_SNEAKERS = re.compile(
    r"\b(sneakers?|trainers?|tennis shoes?|athletic shoes?|walking shoes?|skate shoes?|basketball shoes?)\b",
    re.I,
)
RE_SANDALS = re.compile(
    r"\b(sandals?|flip[- ]flops?|slides?|espadrilles?|gladiator sandals?|sport sandals?)\b", re.I
)
RE_BOOTS = re.compile(
    r"\b(boots?|booties?|chelsea boots?|ankle boots?|hiking boots?|snow boots?|combat boots?|rain boots?|work boots?)\b",
    re.I,
)
RE_DRESS_SHOES = re.compile(
    r"\b(loafers?|oxfords?|heels?|pumps?|ballet flats?|mules?|clogs?|derby shoes?|brogues?|moccasins?|dress shoes?|slip[- ]on shoes?)\b",
    re.I,
)

RE_SHIRTS = re.compile(
    r"\b(t-?shirts?|tees?|shirts?|blouses?|polos?|polo shirts?|tank tops?|henleys?|button[- ]down|tunics?|camisoles?|crop tops?)\b",
    re.I,
)
RE_DRESSES = re.compile(
    r"\b(dresses?|sundresses?|maxi dress|midi dress|mini dress|gowns?|cocktail dress|wrap dress|shift dress|jumpsuits?|rompers?)\b",
    re.I,
)
RE_JACKETS = re.compile(
    r"\b(jackets?|coats?|windbreakers?|overshirts?|blazers?|parkas?|trench coats?|puffer|bomber jacket|denim jacket|rain jackets?|vests?)\b",
    re.I,
)
RE_SWEATERS = re.compile(
    r"\b(sweaters?|cardigans?|knitwear|pullovers?|hoodies?|sweatshirts?|fleece pullover|turtlenecks?|crewnecks?)\b",
    re.I,
)
RE_BOTTOMS = re.compile(
    r"\b(jeans|pants|trousers|chinos|shorts|skirts?|leggings?|joggers?|sweatpants?|capris?|cargo pants|yoga pants)\b",
    re.I,
)

RE_BAGS = re.compile(
    r"\b(handbags?|backpacks?|totes?|tote bags?|crossbody|purses?|clutches?|satchels?|duffel bags?|messenger bags?|shoulder bags?|sling bags?|wallets?|card holders?|briefcases?|fanny packs?|wristlets?)\b",
    re.I,
)
RE_WATCHES = re.compile(
    r"\b(wrist ?watch(?:es)?|analog watch|digital watch|chronograph watch|quartz watch|automatic watch|dress watch|dive watch|field watch|sport watch)\b|\bwatch\b(?!.*(?:band|strap|case|protector|charger))",
    re.I,
)
RE_JEWELRY = re.compile(
    r"\b(necklaces?|earrings?|bracelets?|rings?|pendants?|anklets?|brooches?|chokers?|bangles?|cufflinks?|stud earrings?|hoop earrings?|chains?)\b",
    re.I,
)
RE_ACCESSORIES = re.compile(
    r"\b(sunglasses|belts?|scarves?|scarf|hats?|caps?|beanies?|gloves?|ties?|neckties?|bow ties?|headbands?|fedoras?|sun hats?|baseball caps?|umbrellas?)\b",
    re.I,
)

RE_SKIN_CARE = re.compile(
    r"\b(moisturizers?|serums?|cleansers?|face wash|toners?|sunscreens?|spf|eye creams?|night creams?|day creams?|retinol|hyaluronic|exfoliators?|face masks?|sheet masks?|lip balms?|facial oils?|micellar|acne treatment|lotions?|body butter)\b",
    re.I,
)
RE_HAIR_CARE = re.compile(
    r"\b(shampoos?|conditioners?|hair oils?|hair masks?|hair serums?|hair sprays?|mousse|pomade|leave-in|dry shampoo|hair color|hair dye|scalp|detangler|styling cream|heat protectant)\b",
    re.I,
)
RE_MAKEUP = re.compile(
    r"\b(lipsticks?|lip gloss|mascaras?|foundations?|concealers?|eyeliners?|eyeshadows?|blush|bronzers?|highlighters?|primers?|setting powders?|setting sprays?|brow|eyebrow|bb cream|cc cream|nail polish)\b",
    re.I,
)
RE_FRAGRANCE = re.compile(
    r"\b(eau de parfum|eau de toilette|eau de cologne|perfumes?|colognes?|body mist|fragrance mist|edp|edt)\b",
    re.I,
)
RE_ORAL_CARE = re.compile(
    r"\b(toothpastes?|mouthwash|teeth whitening|dental floss|toothbrushes?|oral rinse|breath spray)\b",
    re.I,
)
RE_SHAVING = re.compile(
    r"\b(razors?|shaving creams?|shaving gels?|shaving soaps?|aftershave|beard oils?|beard balms?|shaving brushes?|trimmer)\b",
    re.I,
)
RE_BEAUTY_TOOLS = re.compile(
    r"\b(makeup brushes?|beauty sponges?|curling irons?|flat irons?|hair dryers?|eyelash curlers?|tweezers?|jade rollers?|gua sha|facial brushes?|derma rollers?|manicure|nail clippers?)\b",
    re.I,
)
RE_PERSONAL_CARE = re.compile(
    r"\b(body wash|shower gels?|deodorants?|antiperspirants?|hand soaps?|bar soaps?|bath bombs?|bath salts?|body scrubs?|hand creams?|foot creams?)\b",
    re.I,
)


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


def classify_record(raw, domain_group):
    title = clean_str(raw.get("title", ""))
    if len(title) < 10 or len(title) > 260:
        return None, None
    if GLOBAL_JUNK.search(title):
        return None, None
    cats = [
        clean_str(c) for c in (raw.get("categories") or []) if isinstance(c, str) and clean_str(c)
    ]
    cat_blob = " > ".join(cats)

    if domain_group == "beauty":
        if BEAUTY_JUNK.search(title):
            return None, None
        # Check category breadcrumb first, then title
        for bucket, pat in (
            ("beauty:fragrance", RE_FRAGRANCE),
            ("beauty:oral_care", RE_ORAL_CARE),
            ("beauty:shaving", RE_SHAVING),
            ("beauty:beauty_tools", RE_BEAUTY_TOOLS),
            ("beauty:hair_care", RE_HAIR_CARE),
            ("beauty:makeup", RE_MAKEUP),
            ("beauty:skin_care", RE_SKIN_CARE),
            ("beauty:personal_care", RE_PERSONAL_CARE),
        ):
            if pat.search(title):
                return bucket, ("title_rule", "/title", title[:120])
        if cat_blob:
            cl = cat_blob.lower()
            if "fragrance" in cl:
                return "beauty:fragrance", ("category_rule", "/categories", cat_blob[:120])
            if "hair care" in cl:
                return "beauty:hair_care", ("category_rule", "/categories", cat_blob[:120])
            if "makeup" in cl:
                return "beauty:makeup", ("category_rule", "/categories", cat_blob[:120])
            if "skin care" in cl:
                return "beauty:skin_care", ("category_rule", "/categories", cat_blob[:120])
            if "oral care" in cl:
                return "beauty:oral_care", ("category_rule", "/categories", cat_blob[:120])
            if "shave" in cl or "shaving" in cl:
                return "beauty:shaving", ("category_rule", "/categories", cat_blob[:120])
            if "tools & accessories" in cl:
                return "beauty:beauty_tools", ("category_rule", "/categories", cat_blob[:120])
            if "personal care" in cl or "bath" in cl:
                return "beauty:personal_care", ("category_rule", "/categories", cat_blob[:120])
        return None, None

    # Fashion / Clothing / Footwear
    cl = cat_blob.lower()
    # Footwear first (strictly reject shoe accessories)
    if (
        "shoes" in cl
        or RE_RUNNING.search(title)
        or RE_SNEAKERS.search(title)
        or RE_SANDALS.search(title)
        or RE_BOOTS.search(title)
        or RE_DRESS_SHOES.search(title)
    ):
        if FOOTWEAR_JUNK.search(title) or "shoe care" in cl or "insoles" in cl:
            return None, None
        if RE_RUNNING.search(title):
            return "footwear:running_shoes", ("title_rule", "/title", title[:120])
        if RE_SNEAKERS.search(title):
            return "footwear:sneakers_trainers", ("title_rule", "/title", title[:120])
        if RE_SANDALS.search(title):
            return "footwear:sandals", ("title_rule", "/title", title[:120])
        if RE_BOOTS.search(title):
            return "footwear:boots", ("title_rule", "/title", title[:120])
        if RE_DRESS_SHOES.search(title):
            return "footwear:loafers_heels_dress", ("title_rule", "/title", title[:120])

    # Watches
    if ("watches" in cl or RE_WATCHES.search(title)) and not WATCH_JUNK.search(title):
        if RE_WATCHES.search(title) and not re.search(
            r"\b(pocket watch chain|watch box|watch roll)\b", title, re.I
        ):
            return "fashion:watches", ("title_rule", "/title", title[:120])

    # Bags
    if (
        "handbags" in cl or "wallets" in cl or "luggage" in cl or RE_BAGS.search(title)
    ) and not BAG_JUNK.search(title):
        if RE_BAGS.search(title):
            return "fashion:bags", ("title_rule", "/title", title[:120])

    # Jewelry
    if "jewelry" in cl or RE_JEWELRY.search(title):
        if RE_JEWELRY.search(title) and not re.search(
            r"\b(jewelry box|ring holder|earring organizer|piercing kit)\b", title, re.I
        ):
            return "fashion:jewelry", ("title_rule", "/title", title[:120])

    # Clothing (strictly reject beauty/non-clothing leaks)
    if not CLOTHING_JUNK.search(title):
        if RE_DRESSES.search(title) and not re.search(
            r"\bdress (?:shirt|pants|shoe|belt|watch)\b", title, re.I
        ):
            return "clothing:dresses", ("title_rule", "/title", title[:120])
        if RE_JACKETS.search(title):
            return "clothing:jackets_outerwear", ("title_rule", "/title", title[:120])
        if RE_SWEATERS.search(title):
            return "clothing:sweaters_knitwear", ("title_rule", "/title", title[:120])
        if RE_BOTTOMS.search(title):
            return "clothing:bottoms_activewear", ("title_rule", "/title", title[:120])
        if RE_SHIRTS.search(title):
            return "clothing:shirts_tops", ("title_rule", "/title", title[:120])

    # Accessories
    if RE_ACCESSORIES.search(title) and not re.search(
        r"\b(car |seat belt|belt bag|hat rack)\b", title, re.I
    ):
        return "fashion:accessories", ("title_rule", "/title", title[:120])

    return None, None


def score_candidate(raw, images, brand, cats, descs, feats):
    score = 0
    desc_chars = sum(len(d) for d in descs)
    if desc_chars >= 180:
        score += 45
    elif desc_chars >= 80:
        score += 35
    elif desc_chars >= 30:
        score += 20

    if len(feats) >= 4:
        score += 30
    elif len(feats) >= 2:
        score += 20
    elif len(feats) == 1:
        score += 8

    if brand:
        score += 20
    if len(cats) >= 3:
        score += 18
    elif len(cats) >= 2:
        score += 12

    details = raw.get("details") if isinstance(raw.get("details"), dict) else {}
    if len(details) >= 5:
        score += 15
    elif len(details) >= 2:
        score += 8

    if len(images) >= 4:
        score += 15
    elif len(images) >= 2:
        score += 8

    r_avg = raw.get("average_rating")
    r_cnt = raw.get("rating_number") or 0
    if isinstance(r_cnt, int) and r_cnt >= 50 and isinstance(r_avg, (int, float)) and r_avg >= 4.2:
        score += 20
    elif (
        isinstance(r_cnt, int) and r_cnt >= 10 and isinstance(r_avg, (int, float)) and r_avg >= 4.0
    ):
        score += 14
    elif isinstance(r_cnt, int) and r_cnt >= 3:
        score += 6

    return score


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


def file_fingerprint(path):
    with path.open("rb") as stream:
        return {
            "sha256": hashlib.file_digest(stream, "sha256").hexdigest(),
            "bytes": path.stat().st_size,
        }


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
            fp = file_fingerprint(archive_path)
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
            "subset.jsonl": file_fingerprint(subset_path),
            "pdp_profiles.jsonl": file_fingerprint(pdp_path),
            "curation_report.json": file_fingerprint(report_path),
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
