"""Build bound SQL predicates for product identity across both retrieval paths."""

import re

from app.commerce_goals import (
    CLOSED_FOOTWEAR,
    OFFICE_CONFLICTS,
    OFFICE_GARMENT,
    OFFICE_USE,
    PARTY_USE,
    snow_footwear,
)
from app.commerce_taxonomy import IDENTITIES
from app.commerce_text import bundle_request

DEPARTMENT_TITLE = {
    "men": r"\m(men|mens|men['’]s)\M",
    "women": r"\m(women|womens|women['’]s|ladies)\M",
    "boy": r"\m(boys?|boy['’]s)\M",
    "girl": r"\m(girls?|girl['’]s)\M",
}


BABY_TITLE = r"\m(bab(y|ies)|new[ -]?borns?|infants?|[0-9]+[ -]?(months?|mos?))\M"
IDENTITY = "concat_ws(' ', p.title, p.attributes #>> '{product_type,value}')"
LISTING_TEXT = "concat_ws(' ', p.title, p.document #>> '{content,features}', p.document #>> '{content,description}')"


def _identity_filters(goal, clauses, values, snow_use):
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
        (
            r"\bdress(?:es)?\b(?!\s+(?:shirts?|pants?|shoes?)\b)",
            r"\m(dress(es)?|sundress(es)?|gowns?)\M",
        ),
        (r"\btops\b", r"\m(tops?|shirts?|tshirts?|tees?|blouses?)\M"),
        (r"\bshirts?\b", r"\mshirts?\M"),
        (r"\bjeans\b", r"\mjeans\M"),
        (r"\b(?:pants|trousers)\b", r"\m(pants|trousers|jeans|chinos|slacks)\M"),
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
        (r"\bsunscreens?\b", r"\msunscreens?\M"),
        (r"\b(?:face|facial) masks?\b", r"\m(face|facial|skin|sheet|clay) (masks?|masques?)\M"),
        (r"\b(?:face|facial) scrubs?\b", r"\m(face|facial) scrubs?\M"),
        (r"\b(?:perfume|cologne)\b", r"\m(perfumes?|cologne|eau de parfum|eau de toilette)\M"),
    ]
    if re.search(r"\bformal (?:pants|trousers)\b", goal, re.I):
        clauses.extend(["p.title ~* %s", "p.title !~* %s"])
        values.extend(
            [
                r"\m(formal|dress|business|office|suit|tailored|slacks)\M",
                r"\m(yoga|sleep|pajama|workout|athletic|casual|sweatpants|jeans|toddler|baby)\M",
            ]
        )
    if re.fullmatch(r"shirts?", goal, re.I):
        clauses.append("p.title !~* %s")
        values.append(r"\m(hoodies?|sweatshirts?|tank tops?)\M")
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
            clauses.append(IDENTITY + " ~* %s")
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
        (
            r"\bblazers?\b",
            r"\m(costumes?|dolls?|patches?|lapel pins?|brooch(es)?|badges?|medals?|buttons? for blazers?)\M",
        ),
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


def _garment_and_shoe_types(goal, clauses, values):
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
                clauses.extend([IDENTITY + " ~* %s", IDENTITY + " !~* %s"])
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


def _apparel_and_occasion(goal, clauses, values, clothing_benefit, snow_use):
    if goal.strip().lower() == "clothing":
        clauses.append("p.title !~* %s")
        values.append(
            r"\m(clips?|clothespins?|extenders?|hangers?|sprayers?|canine|doggie|pet (clothes|outfits?|costumes?))\M"
        )
    if clothing_benefit:
        clauses.append(LISTING_TEXT + " ~* %s")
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
            clauses.append(LISTING_TEXT + " ~* %s")
            values.append(r"\mregular[ -]+fit\M")
    if re.search(r"\bdress(?:es)?\b", goal, re.I) and not re.search(
        r"\bdress shirts?\b", goal, re.I
    ):
        clauses.append("p.title !~* %s")
        values.append(
            r"\m(dress shirts?|dress pants?|dress shoes?|dress clips?|dress belts?|dress forms?|pleated skirts?|dressing gowns?|bathrobes?|night gowns?|hospital gowns?|graduation gowns?)\M"
        )
        if re.search(r"\b(?:kids?|children)\b", goal, re.I):
            clauses.extend(["p.title ~* %s", "p.title !~* %s"])
            values.extend(
                [
                    r"\m(girls?|boys?|child(ren)?|kids?|baby|infants?|toddlers?|youth)\M",
                    r"\m(men|mens|women|womens|ladies|adults?)\M",
                ]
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
        garment_pattern = (
            r"\m(shirts?|blouses?|blazers?|jackets?|suits?|pants|trousers|skirts?|dresses|tops?)\M"
        )
        garment = re.search(OFFICE_GARMENT, goal, re.I)
        if garment and not re.search(r"\b(?:shirts?|blouses?|tops?)\b", goal, re.I):
            kind = garment[0].lower()
            # Require a workwear cue for the garment, so "dress" in a
            # belt title cannot qualify it as a pair of dress pants.
            if kind in {"dress", "dresses"}:
                garment_pattern = r"\m(dress(es)?|sundress(es)?|gowns?)\M"
                style_pattern = r"\m(business|office|work|career|sheath|pencil|tailored|suit)\M"
            elif kind in {"pants", "trousers", "slacks", "chinos"}:
                garment_pattern = (
                    r"\mchinos?\M" if kind == "chinos" else r"\m(pants|trousers|slacks|chinos)\M"
                )
                style_pattern = (
                    r"\m(formal|business|office|tailored|slacks|chinos|khaki|trousers?|"
                    r"(dress|suit) (pants|trousers)|flat[ -]front|pleat(ed|[ -]front)|ponte)\M"
                )
            else:
                garment_pattern = rf"\m{kind.removesuffix('s')}s?\M"
                style_pattern = r"\m(formal|business|office|career|suits?|tailored|blazers?|pencil|work skirts?)\M"
            conflict_pattern = (
                rf"\m(t[ -]?shirts?|tees?|polos?|compression|jerseys?|merchandise|"
                rf"collar (stays?|supports?|extenders?)|shirt stays?|cufflinks?|"
                rf"yoga|sleep|pajamas?|workout|athletic|sweatpants|joggers?|leggings|"
                rf"hoodies?|sweatshirts?|renaissance|gothic|steampunk|medieval|flower girl|pageant|"
                rf"bab(y|ies)|kids?|boys?|girls?|toddlers?|infants?|child(ren)?|youth|"
                rf"ski(ing)?|cycling|hiking|cargo|industrial|painters?|utility|distressed|ripped|"
                rf"wedding|bridesmaids?|prom|evening|cocktail|party|club|tuxedos?|flapper|"
                rf"bags?|hangers?|epaulets?|dress belts?|pants belts?|belt accessories|"
                rf"swim(suits?)?|shell (pants|trousers)|(dress|suit)( [a-z]+)? vests?|"
                rf"visibility|fire retardant|{OFFICE_CONFLICTS})\M"
            )
        else:
            style_pattern = r"\m(dress shirts?|button[ -](down|up)|business casual|formal shirts?|office (shirts?|blouses?)|work blouses?)\M"
            conflict_pattern = rf"\m(t[ -]?shirts?|tees?|polos?|compression|jerseys?|merchandise|collar (stays?|supports?|extenders?)|shirt stays?|cufflinks?|{OFFICE_CONFLICTS})\M"
        clauses.extend(
            [
                "regexp_replace(p.title, '\\s+for\\s+.*$', '', 'i') ~* %s",
                "p.title ~* %s",
                "p.title !~* %s",
            ]
        )
        values.extend(
            [
                garment_pattern,
                style_pattern,
                conflict_pattern,
            ]
        )
    if snow_use:
        # Narrow eligibility before embeddings or reranking run.
        clauses.append(LISTING_TEXT + " ~* %s")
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


def _personal_care_filters(goal, clauses, values):
    if re.search(r"\bcharcoal\b.*\b(?:face|facial) masks?\b", goal, re.I):
        clauses.append(LISTING_TEXT + " ~* %s")
        values.append(r"\mcharcoal\M")
    if re.search(r"\bshampoos?\b", goal, re.I) and re.search(r"\bdandruff\b", goal, re.I):
        clauses.extend(
            [
                "(p.title ~* %s OR " + LISTING_TEXT + " ~* %s)",
                "p.title !~* %s",
                LISTING_TEXT + " !~* %s",
            ]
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
        clauses.append(LISTING_TEXT + " !~* %s")
        values.append(r"\m(scrapers?|scraping|paint|decals?|utility knife|box cutter)\M")
        clauses.append(LISTING_TEXT + " ~* %s")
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


def _footwear_and_accessories(goal, clauses, values):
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
    return crossbody


def _attribute_filters(goal, clauses, values, crossbody):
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
        clauses.append(LISTING_TEXT + " ~* %s AND " + LISTING_TEXT + " !~* %s")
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
        clauses.append(LISTING_TEXT + " ~* %s AND " + LISTING_TEXT + " !~* %s")
        values.extend([r"\mpockets?\M", r"\m(no|without|fake|faux) (chest |side )?pockets?\M"])
    if clauses and re.search(r"\bface|\bfacial", goal, re.I):
        clauses.append(LISTING_TEXT + " ~* %s")
        values.append(r"\m(face|facial)\M")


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
        conditions = ["p.title ~* %s", *[LISTING_TEXT + " ~* %s" for _ in bundle[2]]]
        values = [
            r"\m(sets?|kits?|bundles?)\M",
            *(r"\m" + component + r"(s|es)?\M" for component in bundle[2]),
        ]
        if re.search(r"\btravel[- ]size\b", bundle[0], re.I):
            conditions.append(LISTING_TEXT + " ~* %s")
            values.append(r"\mtravel[- ]siz(e|ed)\M")
        return " AND " + " AND ".join(conditions), values
    snow_use = snow_footwear(goal)
    clauses, values = [], []
    _identity_filters(goal, clauses, values, snow_use)
    _garment_and_shoe_types(goal, clauses, values)
    _apparel_and_occasion(goal, clauses, values, clothing_benefit, snow_use)
    _personal_care_filters(goal, clauses, values)
    crossbody = _footwear_and_accessories(goal, clauses, values)
    _attribute_filters(goal, clauses, values, crossbody)
    return (" AND " + " AND ".join(clauses)) if clauses else "", values
