"""Search filters."""

import re

from app.clothing_sizes import waist_size, waist_size_pattern
from app.commerce_goals import (
    CLOSED_FOOTWEAR,
    OFFICE_CONFLICTS,
    OFFICE_USE,
    PARTY_USE,
    snow_footwear,
)
from app.commerce_taxonomy import IDENTITIES
from app.commerce_text import CLOTHING_COLOR, PURE_FABRIC, bundle_request
from app.demo_inventory import normalize_demo_size
from app.storefronts import STOREFRONTS

DEPARTMENT_CONFLICTS = {
    "men": r"\m(women|womens|women['’]s|ladies|boys?|boy['’]s|girls?|girl['’]s)\M",
    "women": r"\m(men|mens|men['’]s|boys?|boy['’]s|girls?|girl['’]s)\M",
    "boy": r"\m(girls?|girl['’]s|men|mens|men['’]s|women|womens|women['’]s|ladies|adults?)\M",
    "girl": r"\m(boys?|boy['’]s|men|mens|men['’]s|women|womens|women['’]s|ladies|adults?)\M",
}
DEPARTMENT_TITLE = {
    "men": r"\m(men|mens|men['’]s)\M",
    "women": r"\m(women|womens|women['’]s|ladies)\M",
    "boy": r"\m(boys?|boy['’]s)\M",
    "girl": r"\m(girls?|girl['’]s)\M",
}


# Same mandatory gates feed both lexical and vector retrieval. Conflicting
# category labels can occur in the source, especially for cosmetic foot masks.
APPAREL_CONFLICT = r"\m(foot (masks?|peels?|creams?)|pedicure|beauty case|makeup bag|eyelash extensions?|power ?banks?|faucets?|sock masques?|heel cups?)\M"
BABY_TITLE = r"\m(bab(y|ies)|new[ -]?borns?|infants?|[0-9]+[ -]?(months?|mos?))\M"
CHILD_TITLE = (
    r"\m(kids?|children|child|toddlers?|youth|infants?|baby|babies|newborns?|little (girl|boy)s?)\M"
)
GARMENT = {
    "dresses": r"\m(dress(es)?|gowns?|sundress(es)?)\M",
    "shirts": r"\m(shirts?|tees?|t[ -]?shirts?)\M",
    "skirts": r"\mskirts?\M",
    "pants": r"\m(pants|trousers|leggings)\M",
    "jeans": r"\mjeans\M",
    "jackets": r"\mjackets?\M",
    "socks": r"\msocks?\M",
}
DESIGN = {"floral": r"\m(florals?|flower(s|y)?)\M", "frill": r"\m(frill(s|ed|y)?|ruffle[ds]?)\M"}


def _listing_pattern(phrase):
    """Only literal words enter a bound pattern. Allow spacing and simple plurals."""
    tokens = re.findall(r"[^\W_]+", phrase.lower())
    last = tokens[-1]
    if len(last) > 3 and last.endswith("s") and not last.endswith(("ss", "us", "is")):
        tokens[-1] = last[:-1] + "s?"
    elif len(last) > 2 and not last.endswith("s"):
        tokens[-1] = last + "s?"
    return r"\m" + r"[-[:space:]]+".join(tokens) + r"\M"


def listing_filters(filters, clauses, values):
    # Only check shopper-facing text and attribute values, never metadata keys,
    # URLs, recommendation text, or the user's own search query.
    text = """concat_ws(' | ',p.title,p.attributes #>> '{pattern,value}',
      p.attributes #>> '{style,value}',p.attributes #>> '{material,value}',
      p.attributes #>> '{benefits,value}',p.attributes #>> '{item_form,value}',
      p.attributes #>> '{color,value}',p.attributes #>> '{product_type,value}',
      p.document #>> '{content,features}')"""
    for group in filters.listing_terms:
        allowed = []
        for term in group:
            pattern = _listing_pattern(term)
            allowed.append(f"({text} ~* %s AND {text} !~* %s)")
            values.extend(
                (
                    pattern,
                    r"\m(no|not|without|non|free of)[ -]+((any|a|an|the) )?"
                    + pattern
                    + "|"
                    + pattern
                    + r"[ -]+free\M",
                )
            )
        clauses.append("(" + " OR ".join(allowed) + ")")
    for term in filters.excluded_terms:
        clauses.append(text + " !~* %s")
        values.append(_listing_pattern(term))


def contextual_filters(filters, clauses, values):
    listing_filters(filters, clauses, values)
    if filters.storefront_id == "clothing":
        clauses.append("p.title !~* %s")
        values.append(APPAREL_CONFLICT)
    if filters.audience in {"newborn", "baby"}:
        clauses.extend(["p.title ~* %s", "p.title !~* %s"])
        values.extend(
            [
                BABY_TITLE,
                r"\m(adults?|men|mens|women|womens|baby (blue|pink|dolls?)|dolls?|photography props?|maternity)\M",
            ]
        )
        # A toddler-only age range overrides generic "baby" marketing.
        clauses.append("p.title !~* %s")
        values.append(r"\m[1-9][0-9]*[ -]?(to|-)?[ ]?[0-9]*[ -]?(years?|yrs?)\M")
        if filters.audience == "newborn":
            clauses.append("p.title ~* %s")
            values.append(r"\m(new[ -]?borns?|0[ -]?(to|-)?[ ]?[0-9]*[ -]?(months?|mos?|m))\M")
    if filters.audience == "adult" or filters.attributes.get("department") in {"mens", "womens"}:
        clauses.append("p.title !~* %s")
        values.append(CHILD_TITLE)
    for category in filters.exclude_types:
        clauses.append("p.title !~* %s")
        values.append(GARMENT[category])
    if filters.designs_any:
        clauses.append(
            "concat_ws(' ',p.title,p.attributes #>> '{pattern,value}',p.attributes #>> '{style,value}') ~* %s"
        )
        values.append("|".join(DESIGN[k] for k in filters.designs_any))
        clauses.append("p.title !~* %s")
        values.append(r"\m(non[- ]?floral|no (flowers?|ruffles?|frills?)|plain only)\M")


def filter_sql(filters):
    clauses, values = [], []
    demo_variants = []
    contextual_filters(filters, clauses, values)
    if filters.storefront_id:
        section = STOREFRONTS[filters.storefront_id]
        clauses.extend(["p.family=ANY(%s)", "p.domain=%s"])
        values.extend([list(section["families"]), section["domain"]])
    for field in ("domain", "family", "brand"):
        value = getattr(filters, field)
        if value is not None:
            clauses.append("lower(p.brand)=lower(%s)" if field == "brand" else f"p.{field}=%s")
            values.append(value)
    for field, op in (("min_price", ">="), ("max_price", "<=")):
        value = getattr(filters, field)
        if value is not None:
            clauses.append(f"p.historical_price {op} %s")
            values.append(value)
    for field, metric in (("min_rating", "average"), ("min_rating_count", "count")):
        value = getattr(filters, field)
        if value is not None:
            # Missing or invalid source metrics cannot satisfy a required threshold.
            rating = f"p.document #> '{{rating,{metric}}}'"
            clauses.append(
                f"(CASE WHEN jsonb_typeof({rating}) = 'number' THEN ({rating})::numeric END) >= %s"
            )
            values.append(value)
    for key, value in sorted(filters.attributes.items()):
        if filters.storefront_id and key in {"size", "color", "volume"}:
            demo_variants.append((key, normalize_demo_size(value) if key == "size" else value))
            continue
        if key == "material":
            clauses.append("NOT coalesce((p.document #> '{quality,warnings}') ? %s, false)")
            values.append("conflicting_material_composition")
            if re.fullmatch(PURE_FABRIC, value, re.I):
                clauses.append(
                    "regexp_replace(lower(p.attributes #>> '{material,value}'), '[[:space:]]', '', 'g') = %s"
                )
                values.append(re.sub(r"\s+", "", value.lower()))
                continue
        if filters.storefront_id == "clothing" and key == "style" and value.casefold() == "floral":
            clauses.append(
                "concat_ws(' ', p.title, p.attributes #>> '{style,value}', "
                "p.attributes #>> '{pattern,value}') ~* %s"
            )
            values.append(r"\mfloral\M")
            clauses.append("p.title !~* %s")
            values.append(
                r"\m(non[- ]floral|polka[ -]dots?|striped|plaid|tie[- ]dye[d]?|colour? block)\M"
            )
            continue
        if isinstance(value, bool):
            clauses.append("p.attributes #> ARRAY[%s,'value'] = %s::jsonb")
            values.extend((key, "true" if value else "false"))
        elif key == "department" and re.sub(r"[^a-z]", "", str(value).lower()) in {
            "men",
            "mens",
            "women",
            "womens",
            "boys",
            "girls",
        }:
            canonical = re.sub(r"[^a-z]", "", str(value).lower()).removesuffix("s")
            clauses.append(
                "regexp_replace(lower(p.attributes #>> ARRAY[%s,'value']), '[^a-z]', '', 'g') = ANY(%s)"
            )
            values.extend((key, [canonical, canonical + "s"]))
            if filters.department_exclusive:
                clauses.append("p.title !~* %s")
                values.append(DEPARTMENT_CONFLICTS[canonical])
            elif filters.storefront_id in {"clothing", "footwear"}:
                # A title can explicitly contradict the listing's department tag.
                # Titles naming both audiences still support the requested one.
                clauses.append("(p.title !~* %s OR p.title ~* %s)")
                values.extend((DEPARTMENT_CONFLICTS[canonical], DEPARTMENT_TITLE[canonical]))
        elif key == "material_type_free" and (
            ingredient := re.fullmatch(r"(paraben|sul(?:ph|f)ate)s?[ -]free", value, re.I)
        ):
            # Catalog tags can use spaces, hyphens or comma-separated claims.
            token = "sul(ph|f)ate" if ingredient[1].lower() != "paraben" else "paraben"
            clauses.append("p.attributes #>> ARRAY[%s,'value'] ~* %s")
            values.extend(
                (key, r"(^|[,;|][[:space:]]*)" + token + r"s?[- ]+free([[:space:]]*[,;|]|$)")
            )
        else:
            clauses.append("lower(p.attributes #>> ARRAY[%s,'value'])=lower(%s)")
            values.extend((key, value))
    if filters.storefront_id and (demo_variants or filters.demo_in_stock):
        stock = " AND d.quantity > 0" if filters.demo_in_stock else ""
        if demo_variants:
            conditions = []
            for key, value in demo_variants:
                waist = (
                    waist_size(value)
                    if key == "size" and filters.storefront_id == "clothing"
                    else None
                )
                if waist:
                    conditions.append(
                        "coalesce(nullif(v.option #>> '{options,size}', ''), "
                        "CASE WHEN jsonb_array_length(d.variants) = 1 THEN p.title END) ~* %s"
                    )
                    values.append(waist_size_pattern(*waist))
                elif (
                    key == "color"
                    and filters.storefront_id == "clothing"
                    and re.fullmatch(
                        rf"(?:{CLOTHING_COLOR})(?:\s+or\s+(?:{CLOTHING_COLOR}))*", value, re.I
                    )
                ):
                    colors = re.split(r"\s+or\s+", value.lower())
                    shade = "(?:" + "|".join(colors) + ")"
                    # Only a specific variant or a selected color in the title qualifies.
                    # A color in a brand name or a multicolor print is not that evidence.
                    title = (
                        r"(^|[[:space:],(-])"
                        + shade
                        + r"(?:[[:space:]]+(?:size[[:space:]]+)?[0-9]+(?:[xX][0-9]+|[[:space:]]*(?:pr|pairs?|pk|packs?))?|"
                        r"[[:space:]]+(?:XS|S|M|L|XL|[2-5]XL))?[[:space:])]*$"
                    )
                    variant_color = "= lower(%s)" if len(colors) == 1 else "= ANY(%s)"
                    clauses_for_color = (
                        f"(lower(v.option #>> '{{options,color}}') {variant_color} "
                        "OR (nullif(v.option #>> '{options,color}', '') IS NULL "
                        "AND jsonb_array_length(d.variants) = 1 "
                        f"AND (lower(p.attributes #>> '{{color,value}}') {variant_color} "
                        "OR (nullif(p.attributes #>> '{color,value}', '') IS NULL "
                        "AND p.title ~* %s AND p.title !~* %s))))"
                    )
                    conditions.append(clauses_for_color)
                    chosen = colors[0] if len(colors) == 1 else colors
                    conflict = (
                        rf"\m({CLOTHING_COLOR})\M[[:space:]]*([/&+,-]|and|or)[[:space:]]*"
                        rf"\m({CLOTHING_COLOR})\M|\m(multicolou?r(ed)?|assorted|striped)\M"
                    )
                    values.extend((chosen, chosen, title, conflict))
                else:
                    conditions.append("lower(v.option #>> ARRAY['options', %s]) = lower(%s)")
                    values.extend((key, value))
            if filters.demo_in_stock:
                conditions.append("(v.option->>'quantity')::int > 0")
            stock += (
                " AND EXISTS (SELECT 1 FROM jsonb_array_elements(d.variants) AS v(option) WHERE "
                + " AND ".join(conditions)
                + ")"
            )
        clauses.append(
            "EXISTS (SELECT 1 FROM commerce.demo_inventory d "
            "WHERE d.import_id=p.import_id AND d.product_id=p.product_id" + stock + ")"
        )
    if filters.exclude_product_ids:
        clauses.append("NOT (p.product_id=ANY(%s))")
        values.append(filters.exclude_product_ids)
    if filters.exclude_brands:
        clauses.append("p.brand IS NOT NULL AND NOT (lower(p.brand)=ANY(%s))")
        values.append([brand.lower() for brand in filters.exclude_brands])
    return (" AND " + " AND ".join(clauses)) if clauses else "", values


def product_goal_sql(goal):
    """Conservative literal product identity gates; unknown types retain normal retrieval.

    Title/type wording is required, with description/features allowed for facial
    moisturizer aliases. This is textual listing support, not suitability inference.
    """
    clothing_benefit = goal.endswith(" with a moisturizing claim")
    if clothing_benefit:
        goal = goal.removesuffix(" with a moisturizing claim")
    bundle = bundle_request(goal)
    if bundle:
        full_text = "concat_ws(' ', p.title, p.document #>> '{content,features}', p.document #>> '{content,description}')"
        conditions = ["p.title ~* %s", *[full_text + " ~* %s" for _ in bundle[2]]]
        values = [
            r"\m(sets?|kits?|bundles?)\M",
            *(r"\m" + component + r"(s|es)?\M" for component in bundle[2]),
        ]
        if re.search(r"\btravel[- ]size\b", bundle[0], re.I):
            conditions.append(full_text + " ~* %s")
            values.append(r"\mtravel[- ]siz(e|ed)\M")
        return " AND " + " AND ".join(conditions), values
    snow_use = snow_footwear(goal)
    rules = [
        *((rf"\b(?:{kind})\b", rf"\m({kind})\M") for kind in IDENTITIES),
        (r"\bsocks?\b", r"\msocks?\M"),
        (r"\b(?:sarees?|saris?)\b", r"\m(sarees?|saris?)\M"),
        (r"\bhandkerchiefs?\b", r"\m(handkerchiefs?|hankies|hankys?)\M"),
        (r"\bblankets?\b", r"\mblankets?\M"),
        (r"\btowels?\b", r"\mtowels?\M"),
        (r"\brazor blades?\b", r"\m(blades?|cartridges?|refills?)\M"),
        (r"\blipsticks?\b", r"\mlipsticks?\M"),
        (
            r"\b(?:handbag|bag|cross[ -]?body|purse)s?\b",
            r"\m(handbags?|bags?|cross[ -]?body|purses?)\M",
        ),
        (r"\bshampoos?\b", r"\mshampoos?\M"),
        (r"\bconditioners?\b", r"\mconditioners?\M"),
        (r"\bsunglasses?\b", r"\m(sunglasses?|sun glasses|shades)\M"),
        (r"\bmoisturi\w*|\bface cream\b", r"\m(moisturi[sz][a-z]*|emulsions?|creams?)\M"),
        (r"\bcleanser\b", r"\mcleansers?\M"),
        (r"\btube[ -]?tops?\b", r"\m(tube[ -]?tops?|strapless (?:tops?|blouses?))\M"),
        (r"\bt[ -]?shirts?\b|\btees?\b", r"\m(t[ -]?shirts?|tees?)\M"),
        (r"\bdress(?:es)?\b(?!\s+(?:shirts?|pants?|shoes?)\b)", r"\m(dress(es)?|gowns?)\M"),
        (r"\bshirts?\b", r"\mshirts?\M"),
        (r"\bjeans\b", r"\mjeans\M"),
        (r"\b(?:pants|trousers)\b", r"\m(pants|trousers|jeans|chinos)\M"),
        (r"\bjackets?\b", r"\m(jackets?|coats?|outerwear)\M"),
        (r"\bboots?\b", r"\mboots?\M"),
        (r"\bsneakers?\b", r"\msneakers?\M"),
        (r"\btrainers?\b", r"\m(trainers?|sneakers?)\M"),
        (
            r"\b(?:shoes?|footwear)\b" if snow_use else r"\bshoes?\b",
            r"\m(shoes?|sneakers?|trainers?|boots?)\M" if snow_use else r"\m(shoes?|sneakers?)\M",
        ),
        (r"\bnecklaces?\b", r"\mnecklaces?\M"),
        (r"\bserum\b", r"\mserums?\M"),
        (r"\bsunscreen\b", r"\msunscreens?\M"),
        (r"\b(?:face|facial) masks?\b", r"\m(face|facial|skin|sheet|clay) (masks?|masques?)\M"),
        (r"\b(?:face|facial) scrubs?\b", r"\m(face|facial) scrubs?\M"),
        (r"\b(?:perfume|cologne)\b", r"\m(perfumes?|cologne|eau de parfum|eau de toilette)\M"),
    ]
    identity = "concat_ws(' ', p.title, p.attributes #>> '{product_type,value}')"
    clauses, values = [], []
    if re.fullmatch("clothing", goal, re.I):
        clauses.append("p.title ~* %s")
        values.append(
            r"\m(dress(es)?|gowns?|shirts?|blouses?|tees?|socks?|jeans|jackets?|leggings|tops?|skirts?|sweaters?|suits?|hoodies?|sweatshirts?|pants|shorts|trousers|rompers?|bodysuits?|outfits?|pajamas?|onesies?|booties?|cardigans?|coats?|vests?)\M"
        )
    if re.search(r"\bmoisturi\w+ for men\b", goal, re.I):
        clauses.append("p.title ~* %s")
        values.append(DEPARTMENT_TITLE["men"])
        clauses.extend(["p.title ~* %s", "p.title !~* %s"])
        values.extend(
            [
                r"\m(moisturi[sz]ers?|creams?|lotions?|emulsions?)\M",
                r"\m(lips?|soaps?|body bars?|face wash|scrubs?|cleansing|shave creams?|gift ?sets?|below the belt|intimate|hair styling|hand wash)\M",
            ]
        )
    for trigger, pattern in rules:
        if re.search(trigger, goal, re.I):
            clauses.append(identity + " ~* %s")
            values.append(pattern)
            break
    for trigger, conflict in (
        (
            r"\bearrings?\b",
            r"\m(earring (backs?|holders?|stands?|organizers?|displays?|hooks?|cards?)|jewelry (boxes|box|organizers?))\M",
        ),
        (
            r"\bwatches?\b|\bwatch\b",
            r"\m(watch (bands?|straps?|winders?|cases?|boxes|parts?)|screen protectors?)\M",
        ),
        (
            r"\bshirts?\b",
            r"\m(cufflinks?|cuff links?|tie clips?|tie bars?|collar stays?|shirt (stays?|clips?|extenders?|hangers?))\M",
        ),
        (r"\bblazers?\b", r"\m(costumes?|dolls?|patches?|buttons? for blazers?)\M"),
        (
            r"\b(pants|trousers)\b",
            r"\m(belts?|suspenders?|clips?|hangers?) for (jeans|pants|trousers)\M",
        ),
    ):
        if re.search(trigger, goal, re.I):
            clauses.append("p.title !~* %s")
            values.append(conflict)
    # Exclude garments that merely include or reference a requested accessory.
    for item, unrelated in (
        (
            r"\bblankets?\b",
            r"\m(ponchos?|shawls?|scarves|scarfs?|hoodies?|coats?|cloaks?|pants?|wraps?|sweaters?|jackets?)\M",
        ),
        (
            r"\bhandkerchiefs?\b",
            r"\m(shirts?|ties?|suits?|blazers?|dress(es)?|skirts?|hanky[ -]hem|handkerchief[ -]hem)\M",
        ),
        (r"\btowels?\b", r"\m(shirts?|caps?|robes?|holders?|racks?|cabinets?)\M"),
    ):
        if re.search(item, goal, re.I):
            clauses.append("p.title !~* %s")
            values.append(unrelated)
    if re.search(r"\bsocks?\b", goal, re.I):
        if re.fullmatch(r"(?:(?:baby|newborn|infant) )?socks?", goal, re.I):
            clauses.append("p.title !~* %s")
            values.append(
                r"\m(mittens?|hats?|beanies|headbands?|bibs?|bodysuits?|onesies?|blankets?|gloves?|caps?|garters?|sock shoes?|shoe socks?)\M"
            )
        if re.search(r"\b(?:baby|newborn|infant)\b", goal, re.I):
            clauses.append("p.title ~* %s")
            values.append(BABY_TITLE)
        clauses.extend(["p.title ~* %s", "p.title !~* %s"])
        values.extend(
            [
                r"\msocks?\M",
                r"\m(heel cups?|insoles?|sock aids?|sock clips?|sock organizers?|sock holders?)\M",
            ]
        )
    if re.search(r"\b(?:sarees?|saris?)\b", goal, re.I):
        clauses.extend(["p.title ~* %s", "p.title !~* %s"])
        values.extend(
            [
                r"\m(sarees?|saris?)\M",
                r"\m(petticoats?|shapewear|covers?|pins?|skirts?|blouses? for (sarees?|saris?)|choli|ready[ -]made blouses?)\M",
            ]
        )
    if re.search(
        r"\b(?:shirts?|tops?|dresses|dress|blouses?|tees?|jackets?|sweaters?)\b", goal, re.I
    ):
        long = r"\m(long|full)[ -]?sleeve[sd]?\M"
        short = r"\m(short|half|cap)[ -]?sleeve[sd]?\M"
        for desired, conflict in ((long, short), (short, long)):
            if re.search(desired.replace(r"\m", r"\b").replace(r"\M", r"\b"), goal, re.I):
                clauses.extend([identity + " ~* %s", identity + " !~* %s"])
                values.extend([desired, conflict + r"|\m(sleeveless|tank tops?|3/4 sleeves?)\M"])
                break
    if re.search(r"\b(?:sandals?|slides?|flip[ -]?flops?)\b", goal, re.I):
        clauses.append("p.title !~* %s")
        values.append(
            r"\m(anklets?|toe rings?|foot jewell?ry|shoe charms?|sandal charms?|sandal inserts?|shoe clips?)\M"
        )
    open_footwear = r"(?:flip[ -]?flops?|thong sandals?|sandals?|slides?|slippers?)"
    if re.search(r"\b(?:shoes?|sneakers?)\b", goal, re.I) and not re.search(
        rf"\b{open_footwear}\b", goal, re.I
    ):
        clauses.append("p.title !~* %s")
        values.append(r"\m" + open_footwear + r"\M(?![- ]resistant)")
    full_text = "concat_ws(' ', p.title, p.document #>> '{content,features}', p.document #>> '{content,description}')"
    if goal.strip().lower() == "clothing":
        clauses.append("p.title !~* %s")
        values.append(
            r"\m(clips?|clothespins?|extenders?|hangers?|sprayers?|canine|doggie|pet (clothes|outfits?|costumes?))\M"
        )
    if clothing_benefit:
        clauses.append(full_text + " ~* %s")
        values.append(r"\mmoisturi[sz](ing|es|e)\M")
    if re.search(r"\btube[ -]?tops?\b", goal, re.I):
        clauses.extend(["p.title ~* %s", "p.title !~* %s"])
        values.extend(
            [
                r"\m(tube[ -]?tops?|strapless (tops?|blouses?))\M",
                r"\m(socks?|sprayers?|pants?|trousers?|dress(es)?|sundresses?|skirts?|sets?|jumpsuits?)\M",
            ]
        )
    if re.search(r"\b(?:t[ -]?shirts?|tees?)\b", goal, re.I) and not re.search(
        r"\b(?:polo|tank|compression)\b", goal, re.I
    ):
        clauses.append("p.title !~* %s")
        values.append(
            r"\m(polos?|tank tops?|compression|costumes?|cover[- ]ups?|bikinis?|tank tees?|clips?|extenders?|stays?|hangers?|decals?)\M"
        )
        clauses.append("p.title !~* %s")
        values.append(r"\m(blouses?|hoodies?|sweatshirts?|tank tops?)\M.*\m(t[ -]?shirts?|tees?)\M")
    if re.search(r"\bjeans\b", goal, re.I):
        clauses.append("p.title !~* %s")
        values.append(r"\m(belts?|stretchers?|leather jeans|extenders?|patches|repair kits?)\M")
        if re.search(r"\bregular[ -]fit\b", goal, re.I):
            clauses.append(full_text + " ~* %s")
            values.append(r"\mregular[ -]+fit\M")
    if re.search(r"\bdress(?:es)?\b", goal, re.I) and not re.search(
        r"\bdress shirts?\b", goal, re.I
    ):
        clauses.append("p.title !~* %s")
        values.append(
            r"\m(dress shirts?|dress pants?|dress shoes?|dress clips?|dress belts?|dress forms?|pleated skirts?)\M"
        )
    if re.search(PARTY_USE, goal, re.I) and re.search(
        r"\b(?:clothing|clothes|apparel|attire)\b", goal, re.I
    ):
        clauses.extend(["p.title ~* %s", "p.title ~* %s", "p.title !~* %s"])
        values.extend(
            [
                r"\m(dress(es)?|gowns?|suits?|shirts?|blazers?|jackets?|trousers|pants|tops?|skirts?|jumpsuits?|outfits?)\M",
                r"\m(party|evening|cocktail|formal|festive|tuxedo|prom|special occasion)\M",
                r"\m(sweatpants|swimsuits?|underwear|boxers?|costumes?|t[ -]?shirts?|tees?|decorations?|accessories|pajamas?)\M",
            ]
        )
        if not re.search(
            r"\b(?:kids?|girls?|boys?|child(?:ren)?|baby|infant|toddler)\b", goal, re.I
        ):
            clauses.append("p.title !~* %s")
            values.append(r"\m(girls?|boys?|child(ren)?|kids?|baby|infants?|toddlers?)\M")
    if re.search(PARTY_USE, goal, re.I) and re.search(
        r"\b(?:dress(?:es)?|costumes?|outfits?)\b", goal, re.I
    ):
        clauses.extend(["p.title ~* %s", "p.title ~* %s"])
        values.extend(
            [
                r"\m(dress(es)?|gowns?|costumes?|outfits?|suits?|rompers?|jumpsuits?)\M",
                r"\m(party|birthday|cocktail|prom|pageant|evening|formal|special occasion|flower girl)\M",
            ]
        )
        if re.search(r"\b(?:elegant|formal|rich|fancy)\b", goal, re.I):
            clauses.append("p.title !~* %s")
            values.append(r"\m(t[ -]?shirts?|birthday shirts?|tees?|sweatshirts?|hoodies?)\M")
    if re.search(OFFICE_USE, goal, re.I) or re.search(r"\boffice shirts?\b", goal, re.I):
        # "Collar support for dress shirts" describes the garment an accessory
        # fits. The item being sold must itself have a garment name.
        clauses.extend(
            [
                "regexp_replace(p.title, '\\s+for\\s+.*$', '', 'i') ~* %s",
                "p.title ~* %s",
                "p.title !~* %s",
            ]
        )
        values.extend(
            [
                r"\m(shirts?|blouses?|blazers?|jackets?|suits?|pants|trousers|skirts?|dresses|tops?)\M",
                r"\m(dress shirts?|button[ -](down|up)|business casual|formal shirts?|office (shirts?|blouses?)|work blouses?)\M",
                rf"\m(t[ -]?shirts?|tees?|polos?|compression|jerseys?|merchandise|collar (stays?|supports?|extenders?)|shirt stays?|cufflinks?|{OFFICE_CONFLICTS})\M",
            ]
        )
    if snow_use:
        # Narrow eligibility before embeddings or reranking run.
        clauses.append(full_text + " ~* %s")
        values.append(r"\m(snow|snowy|snowproof)\M")
    if re.search(r"\bmaternity\b", goal, re.I):
        clauses.append("p.title ~* %s")
        values.append(r"\m(maternity|pregnancy|pregnant)\M")
        if re.search(r"\bmaternity (?:clothing|clothes|garments?|outfits?|apparel)\b", goal, re.I):
            clauses.extend(["p.title ~* %s", "p.title !~* %s"])
            values.extend(
                [
                    r"\m(dress(es)?|gowns?|tops?|shirts?|blouses?|bras?|pants?|jeans|trousers?|shorts?|skirts?|leggings|jumpsuits?|dungarees|coats?|jackets?|sweaters?|cardigans?|nightgowns?)\M",
                    r"\m(extenders?|inserts?|adapters?|accessories)\M",
                ]
            )
    if re.search(r"\bcharcoal\b.*\b(?:face|facial) masks?\b", goal, re.I):
        clauses.append(full_text + " ~* %s")
        values.append(r"\mcharcoal\M")
    if re.search(r"\bshampoos?\b", goal, re.I) and re.search(r"\bdandruff\b", goal, re.I):
        clauses.extend(
            ["(p.title ~* %s OR " + full_text + " ~* %s)", "p.title !~* %s", full_text + " !~* %s"]
        )
        values.extend(
            [
                r"\mdandruff\M",
                r"\m(dandruff shampoos?|anti[- ]?dandruff|"
                r"(for|against|fights?|controls?|treats?|reduces?|relieves?|alleviates?|targets?|helps with) "
                r"((mild|severe|scalp|stubborn|visible) )?dandruff|"
                r"dandruff (relief|control|treatment|prevention))\M",
                r"\m(brush(es)?|massagers?|scrubbers?|applicators?|"
                r"hair (colou?ring|darkening|dye)|colou?r (depositing|restor(e|ing)))\M",
                r"\m(not (for|intended (for|to treat))|does not (treat|help with|control)) dandruff\M",
            ]
        )
    # Product names can describe a container/accessory or a different use entirely.
    if re.search(r"\blipsticks?\b", goal, re.I):
        clauses.append("(p.title) !~* %s")
        values.append(r"\m(empty|containers?|holders?|organizers?|brooch|lapel|keychain|keyring)\M")
    if re.search(r"\bsunglasses?\b", goal, re.I) and not re.search(
        r"\b(?:cases?|holders?|straps?|chains?)\b", goal, re.I
    ):
        clauses.append("p.title !~* %s")
        values.append(r"\m(sunglasses?|eyeglass(es)?) (cases?|holders?|straps?|chains?)\M")
    if re.search(r"\brazor blades?\b", goal, re.I):
        clauses.append(full_text + " !~* %s")
        values.append(r"\m(scrapers?|scraping|paint|decals?|utility knife|box cutter)\M")
        clauses.append(full_text + " ~* %s")
        values.append(r"\m(shav[a-z]*|beards?|barbers?|safety razors?)\M")
        clauses.append("((p.title) !~* %s OR (p.title) ~* %s)")
        values.extend([r"\m(disposable|shavers?)\M", r"\m(refills?|replacement|cartridges?)\M"])
    if re.search(r"\bmoisturi\w*|\bface cream\b", goal, re.I):
        clauses.append("(p.title) !~* %s")
        values.append(r"\m(masks?|peels?|cleansers?)\M")
    if re.search(r"\b(?:perfume|cologne)\b", goal, re.I) and not re.search(
        r"\b(?:fixatives?|empty|supplies|making)\b", goal, re.I
    ):
        clauses.append("(p.title) !~* %s")
        values.append(r"\m(fixatives?|empty perfume bottles?|perfume making supplies)\M")
    if re.search(CLOSED_FOOTWEAR, goal, re.I):
        clauses.append("(p.title) !~* %s")
        values.append(
            r"\m(charms?|keychain|key chain|zipper pull|cleaning|cleaner|stain remover|insoles?|laces?|socks?|shorts?|pants?|leggings?)\M"
        )
        clauses.append("p.title !~* %s")
        values.append(r"\m[0-9]+[- ]pair pack\M.*\([^)]*\mshoe( size)? [0-9]")
        if not re.search(r"\b(?:trees?|stretchers?|holders?)\b", goal, re.I):
            clauses.append("(p.title) !~* %s")
            values.append(r"\m(shoe trees?|shoe stretchers?|boot holders?)\M")
        if not re.search(
            r"\b(?:goo|adhesives?|glue|repair|clips?|polish|deodorizers?)\b", goal, re.I
        ):
            clauses.append("(p.title) !~* %s")
            values.append(
                r"\m(shoe|footwear) (goo|adhesives?|glue|repair|clips?|polish|deodorizers?)\M"
            )
        if not re.search(r"\b(?:shoelaces?|laces?)\b", goal, re.I):
            # A lace listing often names the shoes it fits after "for".
            clauses.append("p.title !~* %s")
            values.append(r"\mshoelaces?\M.*\mfor\M.*\m(shoes?|sneakers?|boots?)\M")
        if re.search(r"\brunning\b", goal, re.I):
            clauses.extend(["p.title ~* %s", "p.title !~* %s"])
            values.extend(
                [
                    r"\mrunning\M",
                    r"\m(slides?|sandals?)\M(?![- ]resistant)",
                ]
            )
    if re.search(r"\b(?:handbag|purse|cross[ -]?body)s?\b", goal, re.I) and not re.search(
        r"\b(?:cosmetic|makeup|toiletry)\b", goal, re.I
    ):
        clauses.append("(p.title) !~* %s")
        values.append(
            r"\m(organizers?|inserts?|liners?|cosmetic|makeup|toiletry|keychain|charms?)\M"
        )
        if not re.search(
            r"\b(?:holders?|hooks?|replacement)\b|\b(?:purse|handbag) straps?\b", goal, re.I
        ):
            clauses.append("(p.title) !~* %s")
            values.append(
                r"\m((handbag|purse|bag) (holders?|hooks?)|purse hooks?|strap replacement|replacement [a-z ]*straps?)\M"
            )
    crossbody = re.search(r"\bcross[ -]?body\b", goal, re.I)
    if crossbody:
        clauses.extend(["p.title ~* %s", "p.title ~* %s", "p.title !~* %s"])
        values.extend(
            [
                r"\mcross[ -]?body\M",
                r"\m(bags?|handbags?|purses?|satchels?|totes?)\M",
                r"\m(phone cases?|wallet cases?|cross[ -]?body (leather |shoulder |bag )*straps?|"
                r"straps? for (small |shoulder |cross[ -]?body )*(bags?|purses?|handbags?))\M",
            ]
        )
    if re.search(r"\bnecklaces?\b", goal, re.I) and not re.search(
        r"\b(?:holder|organizer|display|extender|clasp)\b", goal, re.I
    ):
        clauses.append("(p.title) !~* %s")
        values.append(r"\m(holders?|organizers?|display|extenders?|clasps?|jewelry box)\M")
    # A selected shade or title must support an explicitly named color. Generic
    # marketing about other shades elsewhere in a listing is not selected-variant evidence.
    colors = r"red|pink|blue|black|white|green|purple|orange|yellow|brown|silver|gold"
    requested_colors = set(re.findall(r"\b(?:" + colors + r")\b", goal.lower()))
    if clauses and len(requested_colors) == 1:
        color = requested_colors.pop()
        clauses.append(
            "concat_ws(' ', p.title, p.attributes #>> '{color,value}', p.attributes #>> '{material,value}') ~* %s"
        )
        values.append(r"\m" + color + r"\M")
        clauses.append(
            "(coalesce(p.attributes #>> '{color,value}', '') !~* %s OR (p.attributes #>> '{color,value}') ~* %s)"
        )
        values.extend([r"\m(" + colors + r")\M", r"\m" + color + r"\M"])
        if crossbody and not re.search(r"\b(?:clear|transparent)\b", goal, re.I):
            # A color in a transparent bag title usually names its trim.
            clauses.append("p.title !~* %s")
            values.append(
                r"\m(clear|transparent) ((pvc|vinyl|plastic|cross[ -]?body|lunch|stadium[ -]approved) )*"
                r"(bags?|beg|handbags?|purses?|totes?)\M"
            )
    if re.search(r"\bcotton\b", goal, re.I):
        clauses.append(full_text + " ~* %s AND " + full_text + " !~* %s")
        values.extend([r"\mcotton\M", r"\m(no|without|not) cotton\M"])
        if not re.search(r"\b(?:lining|lined)\b", goal, re.I):
            # A title mentioning cotton cannot override an explicit, contrary
            # composition. Mixed cotton fabrics and unknown material remain eligible.
            clauses.extend(
                [
                    "NOT coalesce((p.document #> '{quality,warnings}') ? %s, false)",
                    "coalesce(p.attributes #>> '{material,value}', '') !~* %s",
                ]
            )
            values.extend(
                (
                    "conflicting_material_composition",
                    r"\m100[[:space:]]*%[[:space:]]*(polyester|spandex|nylon|acrylic|"
                    r"wool|silk|linen|viscose|rayon|elastane)\M",
                )
            )
    if re.search(r"\bpockets?\b", goal, re.I):
        clauses.append(full_text + " ~* %s AND " + full_text + " !~* %s")
        values.extend([r"\mpockets?\M", r"\m(no|without|fake|faux) (chest |side )?pockets?\M"])
    if clauses and re.search(r"\bface|\bfacial", goal, re.I):
        clauses.append(
            "concat_ws(' ', p.title, p.document #>> '{content,features}', p.document #>> '{content,description}') ~* %s"
        )
        values.append(r"\m(face|facial)\M")
    return (" AND " + " AND ".join(clauses)) if clauses else "", values
