"""A shortlist is drawn only from the already eligible, personalized result set."""

import re
from decimal import Decimal

from app.commerce_brief import KIN, SUBTLE
from app.commerce_goals import OFFICE_CONFLICTS
from app.demo_inventory import available
from app.portal_shop import price_in_usd
from app.sales_decision import listing_rating

LOUD = re.compile(
    r"\b(?:iced|bling|hip[- ]hop|rhinestones?|glitter|oversized|flashy|large face|chunky)\b", re.I
)
SIMPLE = re.compile(
    r"\b(?:slim|minimal(?:ist)?|simple|classic|thin|small|petite|plain|understated)\b", re.I
)
OFFICE = re.compile(r"\b(?:office|interview|professional)\b", re.I)
OFFICE_CONFLICT = re.compile(rf"\b(?:{OFFICE_CONFLICTS})\b", re.I)


def rating_evidence(row):
    count = (row.get("rating") or {}).get("count") or 0
    rating = listing_rating(row)
    return rating if rating and count >= 10 else Decimal(0)


def eligible_for_advice(row):
    """Exclude unavailable items, warnings and conflicts from personal recommendations."""
    quality = row.get("listing_quality") or {}
    return available(row) and not any(
        quality.get(key) for key in ("cautions", "feedback_conflicts", "contradicted_concerns")
    )


def recommendable(row):
    return eligible_for_advice(row) and price_in_usd(row) is not None


def recipient_conflict(title, recipient):
    match = KIN.fullmatch(recipient)
    if not match:
        return False
    target = match[1].casefold()
    women = bool(re.search(r"\b(?:women(?:['’]?s)?|ladies|female)\b", title, re.I))
    men = bool(re.search(r"\b(?:men(?:['’]?s)?|male)\b", title, re.I))
    return (target in {"mom", "mother", "wife", "sister", "mum"} and men and not women) or (
        target in {"dad", "father", "husband", "brother"} and women and not men
    )


def matches_context(row, task):
    title = row["title"]
    return not (
        (
            re.fullmatch(r"\d+[ -]years?[ -]old", task.need, re.I)
            and re.search(r"\b(?:toddlers?|baby|infant|newborn)\b", title, re.I)
        )
        or (SUBTLE.search(task.need) and LOUD.search(title))
        or (
            re.search(r"\bmoisturi[sz]ers?\b", task.query, re.I)
            and not re.search(
                r"\b(?:lip|lips|beard|hair|hand|foot|feet)\b", task.query + " " + task.need, re.I
            )
            and re.search(
                r"\b(?:lip (?:balm|treatment|gloss|oil)|hair (?:cream|conditioner)|beard oil|foot mask)\b",
                title,
                re.I,
            )
        )
        or (OFFICE.search(task.query + " " + task.need) and OFFICE_CONFLICT.search(title))
        or (
            not task.filters.attributes.get("department")
            and recipient_conflict(title, task.recipient)
        )
    )


def shortlist(rows, task):
    subtle = bool(SUBTLE.search(task.need))
    office = bool(OFFICE.search(task.query + " " + task.need))
    eligible = [r for r in rows if recommendable(r) and matches_context(r, task)]

    def order(row):
        title = row["title"]
        quality = row.get("listing_quality") or {}
        return (
            -quality.get("supported_concerns", 0),
            subtle and not SIMPLE.search(title),
            office
            and not re.search(r"\b(?:dress shirt|tailored|button[- ]down|oxford)\b", title, re.I),
        )

    eligible.sort(key=order)
    if not eligible:
        return []
    first = eligible[0]
    cheapest = min(eligible, key=price_in_usd)
    # Keep the first two personalized matches in rank order. Reserve the
    # remaining slot for price diversity, then score value on the visible set.
    result = eligible[:2]
    if cheapest not in result:
        result.append(cheapest)
    else:
        result = eligible[:3]
    rated = [r for r in result if rating_evidence(r) >= 4]
    value = min(rated, key=price_in_usd) if rated else None
    output = []
    for row in result:
        roles = []
        reasons = []
        if row is first:
            roles.append("My pick")
            title = row["title"]
            detail = (
                SIMPLE.search(title)
                if subtle
                else re.search(
                    r"\b(?:non[- ]iron|button[- ]down|tailored|oxford|walking|cotton|short sleeves?)\b",
                    title,
                    re.I,
                )
            )
            if detail:
                reasons.append(f"listed as {detail[0].lower()}")
            elif task.filters.attributes.get("fragrance_free"):
                reasons.append("labelled fragrance-free")
            elif task.filters.attributes.get("size") and task.filters.demo_in_stock:
                reasons.append("matches your size in demo stock")
            else:
                reasons.append("top ranked for your request")
        if len(result) > 1 and row is value:
            roles.append("Best value")
            reasons.append(f"{rating_evidence(row)}/5 from {row['rating']['count']} ratings")
        if len(result) > 1 and row is cheapest:
            roles.append("Budget pick")
            saving = price_in_usd(first) - price_in_usd(row)
            reasons.append(
                f"saves ${saving:.2f} vs my pick" if saving else "lowest listed price here"
            )
        if not roles:
            roles.append("Alternative")
            reasons.append(
                f"{rating_evidence(row)}/5 from {row['rating']['count']} ratings"
                if rating_evidence(row)
                else "another match for your filters"
            )
        output.append({**row, "selection": {"roles": roles, "reasons": reasons}})
    return output


def summary(rows):
    lines = []
    for i, row in enumerate(rows, 1):
        selection = row["selection"]
        # Show one label per item. Keep all roles in the structured response.
        label = selection["roles"][0]
        reasons = ", ".join(selection["reasons"])
        lines.append(f"{label} #{i} (${price_in_usd(row):.2f}, {reasons}).")
    return "\n".join(lines)
