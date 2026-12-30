"""Search filters."""

import re

from app.clothing_sizes import waist_size, waist_size_pattern
from app.commerce_text import CLOTHING_COLOR, PURE_FABRIC
from app.demo_inventory import normalize_demo_size
from app.search_goals import BABY_TITLE, DEPARTMENT_TITLE
from app.search_goals import product_goal_sql as product_goal_sql
from app.storefronts import STOREFRONTS

DEPARTMENT_CONFLICTS = {
    "men": r"\m(women|womens|women['’]s|ladies|boys?|boy['’]s|girls?|girl['’]s)\M",
    "women": r"\m(men|mens|men['’]s|boys?|boy['’]s|girls?|girl['’]s)\M",
    "boy": r"\m(girls?|girl['’]s|men|mens|men['’]s|women|womens|women['’]s|ladies|adults?)\M",
    "girl": r"\m(boys?|boy['’]s|men|mens|men['’]s|women|womens|women['’]s|ladies|adults?)\M",
}


# Same mandatory gates feed both lexical and vector retrieval. Conflicting
# category labels can occur in the source, especially for cosmetic foot masks.
APPAREL_CONFLICT = r"\m(foot (masks?|peels?|creams?)|pedicure|beauty case|makeup bag|eyelash extensions?|power ?banks?|faucets?|sock masques?|heel cups?)\M"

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
    if filters.spf is not None:
        # Numeric token boundaries reject e.g. SPF 150, 15.5 and 15+.
        # A multi-strength pack does not qualify for a single exact strength.
        # The number after a separator may be a package size ("15-1.5 oz").
        # A second labelled strength is always checked independently.
        package = r"(?:[.][0-9]+)?[[:space:]]*(?:fl|oz|ounces?|ml|g|grams?|packs?|count|ct)\M"
        clauses.extend(["p.title ~* %s", "p.title !~* %s"])
        values.extend(
            [
                rf"\mspf[ -]*{filters.spf}\M(?![+]|[.][0-9])",
                rf"\mspf[ -]*(?!{filters.spf}\M(?![+]|[.][0-9]))[0-9]"
                rf"|\mspf[ -]*[0-9]+[ ]*(?:and|or|to|/|&|[-–—])[ ]*[0-9]+\M(?!{package})",
            ]
        )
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
