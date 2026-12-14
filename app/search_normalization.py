"""Small reviewed search aliases. Never change saved user evidence or hard filters."""

import re

ALIASES = {
    "dandruf": "dandruff",
    "dandruff": "dandruff",
    "shampo": "shampoo",
    "shirst": "shirt",
    "shirsts": "shirts",
    "sarre": "saree",
    "sarres": "sarees",
    "hanky": "handkerchief",
    "hankys": "handkerchiefs",
    "hankies": "handkerchiefs",
    "moisturiser": "moisturizer",
    "sneekers": "sneakers",
    "jewellery": "jewelry",
    "clothes": "clothing",
    "garment": "clothing",
    "garments": "clothing",
    "comfy": "comfortable",
    "scruber": "scrub",
    "scrubber": "scrub",
    "incredients": "ingredients",
}


def normalize_search(text, *, storefront_id=None):
    # A measured regression: BM25 treated this misspelled preference as a match
    # for "Kessa" exfoliating gloves. Correct only the complete known phrase;
    # do not rewrite brand/product names containing "Kess" or infer ingredients.
    text = re.sub(r"\bkess\s+chemincal\b", "less chemical", text, flags=re.I)
    if storefront_id == "clothing" and not re.search(
        r"\b(?:cleaning|microfiber|dish|wipe|polish|wash)\w*\b", text, re.I
    ):
        text = re.sub(r"\bcloths\b", "clothing", text, flags=re.I)
    if storefront_id == "clothing":
        text = re.sub(r"\bt[ -]?shirt(s?)\b", r"t-shirt\1", text, flags=re.I)
        text = re.sub(r"\btube[ -]?top(s?)\b", r"tube top\1", text, flags=re.I)
    return re.sub(
        r"\b(?:" + "|".join(ALIASES) + r")\b",
        lambda match: ALIASES[match.group().lower()],
        text,
        flags=re.I,
    )


def display_goal(task):
    """Use readable category names in prose and keep the original quote in state."""
    if task.filters.storefront_id != "clothing":
        return task.query
    goal = normalize_search(task.query, storefront_id="clothing")
    if re.fullmatch(
        r"(?:attractive )?clothing for (?:a |an )?(?:big |formal |birthday )?party", goal, re.I
    ):
        return "party outfits"
    if re.fullmatch(r"(?:full|long)[ -]sleeves? (?:man|men|mens|men['’]s) shirts?", goal, re.I):
        return "long-sleeved shirts"
    goal = re.sub(r"\bcotton made\b", "cotton", goal, flags=re.I)
    goal = re.sub(r"\bgirls (?=saree)", "girls’ ", goal, flags=re.I)
    return goal
