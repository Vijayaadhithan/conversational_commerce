"""Assign source listings to catalog buckets and score retail quality."""

import re

from scripts.catalog_records import clean_str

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
