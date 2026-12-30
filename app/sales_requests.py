"""Sales request types and explicit command parsing."""

import re
from dataclasses import dataclass
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field

from app.api_models import ChatRequest
from app.commerce_text import normalized
from app.portal_shop import PRODUCT_ID, SKU
from app.portal_shop_chat import MAX_TURN_ITEMS
from app.sales_decision import parse_sales_decision

ProductID = Annotated[str, Field(pattern=PRODUCT_ID)]
VariantSKU = Annotated[str, Field(pattern=SKU)]


class CartVariantSelection(BaseModel):
    model_config = ConfigDict(extra="forbid")
    turn_id: int = Field(strict=True, ge=1)
    choices: dict[ProductID, VariantSKU] = Field(min_length=1, max_length=MAX_TURN_ITEMS)


class ResultContext(BaseModel):
    model_config = ConfigDict(extra="forbid")
    turn_id: int = Field(strict=True, ge=1)
    marked: list[ProductID] = Field(default_factory=list, max_length=5)
    failed_images: list[ProductID] = Field(default_factory=list, max_length=100)
    viewed: ProductID | None = None


class SalesMessage(ChatRequest):
    result_context: ResultContext | None = Field(
        default=None, exclude_if=lambda value: value is None
    )
    # Preserve existing request hashes for retries created before variants were introduced.
    cart_variants: CartVariantSelection | None = Field(
        default=None, exclude_if=lambda value: value is None
    )
    sales_result_sort: Literal["price-asc", "price-desc", "rating-desc"] | None = Field(
        default=None, exclude_if=lambda value: value is None
    )


@dataclass(frozen=True)
class SalesAction:
    kind: Literal[
        "shortlist",
        "compare",
        "compare_marked",
        "add_batch",
        "add",
        "compare_and_add",
        "compare_and_save",
        "save_compared",
        "find_and_compare",
        "remove_priciest",
        "variant",
        "cancel",
        "sort_rating",
        "cheapest",
        "best_three",
        "ranked_option",
        "cart_total",
        "current_offer",
        "explain_filter",
        "accept_offer",
        "repeat_batch_operation",
        "acknowledge_unseen",
    ]
    subject: str = ""
    counts: tuple[tuple[str, int], ...] = ()
    criterion: str = "price"
    position: int = 0
    size: str = ""


NUMBERS = {
    word: value
    for value, word in enumerate(
        "zero one two three four five six seven eight nine ten eleven twelve thirteen fourteen "
        "fifteen sixteen seventeen eighteen nineteen twenty".split()
    )
}
NUMBERS.update({"a": 1, "an": 1, "couple": 2})
ORDINALS = {"first": 1, "second": 2, "third": 3, "fourth": 4, "fifth": 5}
NUMBER = "|".join([r"[0-9]{1,3}", *NUMBERS])
COUNTED = rf"(?P<count>{NUMBER})\s+(?:(?:(?:products?|options?|items?)\s+)?(?:from|of|for)\s+)?(?P<name>.+)"
PLURAL = {"them", "these", "those", "both", "all", "these options", "those products", "the two"}
CHEAPER = (
    r"(?:the )?(?:cheaper|less expensive|lower[- ]priced|lowest[- ]priced|cheapest)"
    r"(?: (?:one|option|item|pair))?|(?:whichever|whatever) (?:one )?(?:is|costs) (?:cheaper|less)"
)
SIZE = r"(?:xxs|xs|s|m|l|xl|[23]xl|xxl|xxxl|small|medium|large|extra (?:small|large)|(?:(?:us|uk|eu) )?\d{1,2}(?:\.5)?)"
ADD_CART = re.compile(
    r"^(?:add|put|place)\s+(.+?)\s+(?:to|in|into)\s+(?:(?:my|the|teh)\s+)?"
    r"(?:shopping\s+)?(?:cart|car|basket|bag)$"
)
LAST_BATCH = r"(?:the )?(?:last|latest|previous) (?:batch|set|list)(?: of (?:displayed |shown )?(?:products|items|options|results))?"


def sales_action(message, has_variant_selection):
    if has_variant_selection:
        return SalesAction("variant")
    text = normalized(message).strip(" .!?")
    if re.search(r"\bwhy\b.*\b(?:showing|shown|see|missing|disappeared)\b", text) and re.search(
        r"\b(?:earlier|previous|before|collection|you show(?:ed|n))\b", text
    ):
        return SalesAction("explain_filter")
    if re.fullmatch(r"yes(?:[, ]+please)?|sure|okay|ok|go ahead", text):
        return SalesAction("accept_offer")
    text = re.sub(r"^(?:(?:fine|okay|ok|sure|then)\b[\s,.!]+)+", "", text)
    text = re.sub(
        rf"^from {LAST_BATCH}\s*,\s*(?=(?:please |can |could |would )?(?:you )?(?:add|put|place)\b)",
        "",
        text,
    )
    text = re.sub(r"^(?:(?:please|can you|could you|would you)\s*[, ]\s*)+", "", text)
    text = re.sub(r"\s*,?\s+please$", "", text)
    text = re.sub(r"\b(\d+)\s+(st|nd|rd|th)\b", r"\1\2", text)
    if re.fullmatch(
        r"(?:compare|show (?:me )?the difference between) [^!?]*(?:marked|selected|checked|ticked|chosen|picked)\b.*|i (?:marked|selected|checked|ticked) .+",
        text,
    ):
        return SalesAction("compare_marked", text)
    if batch := re.fullmatch(
        rf"(?:add|put|place) all (?:the |these |those )?({NUMBER}) (?:products|items|options|results) (?:to|in|into) (?:my |the )?(?:shopping )?cart",
        text,
    ):
        return SalesAction(
            "add_batch", position=int(batch[1]) if batch[1].isdigit() else NUMBERS[batch[1]]
        )
    if re.fullmatch(
        r"(?:sort|order|rank)(?: (?:them|these|the (?:options|results|products)))? "
        r"(?:by|from) (?:highest |best |top )?(?:customer )?(?:ratings?|stars?)(?: (?:first|highest first|high to low))?",
        text,
    ):
        return SalesAction("sort_rating")
    if re.fullmatch(
        r"(?:(?:what(?:'s| is)|show(?: me)?|tell me|calculate) )?(?:(?:my|the) )?(?:shopping )?(?:basket|cart) (?:sub)?total(?: now)?"
        r"|(?:what(?:'s| is) )?(?:the )?(?:total|subtotal)(?: price| cost)? (?:of|for|in) (?:my|the) (?:cart|basket)"
        r"|how much (?:is|does) (?:my|the) (?:cart|basket)(?: cost)?",
        text,
    ):
        return SalesAction("cart_total")
    if ranked := re.fullmatch(
        r"(?:(?:which|what)(?: one| option| product| item| of these)? (?:is|has|has got|gets)|(?:show me|pick|find)(?: the one with)?) (?:the )?"
        r"(?:(?P<reviews>(?:most|highest number of) (?:customer )?(?:reviews|ratings))|(?:best|highest|top)[ -](?:star |customer )?(?:ratings?|rated|stars?))"
        r"(?: one| item| option| product)?(?: here| among these| of these)?",
        text,
    ):
        return SalesAction("ranked_option", criterion="count" if ranked["reviews"] else "average")
    if re.fullmatch(
        r"(?:which|what)(?: one| option| item| product)? (?:is|costs) (?:the )?(?:cheapest|least|lowest[- ]priced)"
        r"|(?:which|what)(?: one| option| item| product)? has the lowest price"
        r"|(?:show me|pick) (?:the )?cheapest (?:one|option|item|product)",
        text,
    ):
        return SalesAction("cheapest", subject="current", position=1)
    if re.fullmatch(
        r"(?:pick|show me|recommend|shortlist) (?:the )?(?:best|top) (?:three|3)(?: options| items| products)?(?: from (?:these|this list))?",
        text,
    ):
        return SalesAction("best_three", subject="current", position=3)
    if match := re.fullmatch(
        rf"(?:show(?: me)?|give me|pick) (?:the )?({NUMBER}) (?:cheapest|lowest[- ]priced) "
        r"(?:options?|choices?|products?|items?)(?: from (?:these|this list|the last batch))?",
        text,
    ):
        count = int(match[1]) if match[1].isdigit() else NUMBERS[match[1]]
        return SalesAction("cheapest", position=count)
    if re.fullmatch(rf"(?:from|use|show(?: me)?) {LAST_BATCH}", text):
        return SalesAction("repeat_batch_operation")
    if re.fullmatch(
        r"(?:do you understand|did you get) what i (?:am saying|asked|said|mean)", text
    ):
        return SalesAction("acknowledge_unseen")
    if (
        re.search(r"\b(?:today|right now|current(?:ly)?)\b", text)
        and re.search(
            r"\b(?:best|biggest|highest|top|current|any)\s+(?:offers?|deals?|discounts?)\b", text
        )
        and not re.search(
            r"\b(?:don't|do not|ignore)\s+(?:the )?(?:offers?|deals?|discounts?)\b", text
        )
    ):
        return SalesAction("current_offer")
    # A compiled conditional add is safe because the executor checks demo stock.
    conditional = re.search(r",? if (?:it(?:'s| is) )?(?:available|in stock)$", text)
    if conditional:
        text = text[: conditional.start()]
    size = ""
    if match := re.fullmatch(rf"(.+) (?:in|with) size ({SIZE})(.*)", text):
        before, candidate, after = match.groups()
        if not after or re.fullmatch(
            r" (?:to|in|into) (?:my |the )?(?:shopping )?(?:cart|basket|bag)", after
        ):
            size = candidate
            text = before + after
    decision = parse_sales_decision(text)
    if decision:
        if conditional and decision.operation != "add":
            return None
        if size and decision.operation != "add":
            return None
        kind = {
            "compare": "compare",
            "add": "compare_and_add",
            "save": "compare_and_save",
        }[decision.operation]
        return SalesAction(kind, decision.subject, criterion=decision.criterion, size=size)
    if conditional:
        return None
    if text in {"cancel", "cancel that", "cancel the cart request", "never mind", "nevermind"}:
        return SalesAction("cancel")
    if match := re.fullmatch(
        r"(?:show|find|give)(?: me)? (?:a |an )?cheaper (.{1,80}?),?\s+"
        r"(?:and )?compare (?:it|that) (?:with|to|against) (?:the )?"
        r"(?:option ([1-9][0-9]?)|(first|second|third|fourth|fifth)(?: one| option)?),?\s+"
        r"(?:and|then) (?:save|wishlist) whichever is (gentler|lighter|better)",
        text,
    ):
        return SalesAction(
            "find_and_compare",
            match[1],
            criterion=match[4],
            position=int(match[2]) if match[2] else ORDINALS[match[3]],
        )
    combined = re.fullmatch(
        r"compare\s+(.+?)(?:,?\s+(?:and|then))\s+(add|put|save|wishlist)\s+"
        rf"(?:({CHEAPER})"
        r"|whichever\s+is\s+(gentler|lighter|better))"
        r"(?:\s+(?:to|in)\s+(?:(?:my|the)\s+)?(?P<destination>cart|wishlist))?",
        text,
    )
    if combined:
        saving = combined[2] in {"save", "wishlist"}
        if combined["destination"] and combined["destination"] != (
            "wishlist" if saving else "cart"
        ):
            return None
        if size and saving:
            return None
        return SalesAction(
            "compare_and_save" if saving else "compare_and_add",
            combined[1],
            criterion=combined[4] or "price",
            size=size,
        )
    if re.fullmatch(
        r"(?:actually\s*,?\s+)?(?:remove|take out)\s+(?:the\s+)?"
        r"(?:most expensive|more expensive|expensive|priciest|highest[- ]priced)"
        r"\s+(?:one|option|item)\s+(?:from|of)\s+(?:(?:my|the)\s+)?(?:shopping\s+)?cart",
        text,
    ):
        return SalesAction("remove_priciest")
    if match := re.fullmatch(r"(?:save|wishlist) (.+?)(?: to (?:(?:my|the) )?wishlist)?", text):
        return SalesAction("save_compared", match[1])
    if not size and (
        match := re.fullmatch(
            r"(?:compare|show (?:me )?the difference between|what(?:'s| is) the difference between)"
            r"\s+(.+)",
            text,
        )
    ):
        return SalesAction("compare", re.sub(r"\s+(?:side[- ]by[- ]side|for me)$", "", match[1]))
    if match := re.fullmatch(r"how do (.+) compare", text):
        return SalesAction("compare", match[1])
    if match := ADD_CART.fullmatch(text):
        return SalesAction("add", match[1], size=size)
    if match := re.fullmatch(r"(?:add|put)\s+(.+)", text):
        if (
            size
            or re.fullmatch(CHEAPER, match[1])
            or re.fullmatch(
                r"(?:the )?(?:(?:option|item|product)\s*#?\s*[1-9]\d?|#[1-9]\d?|"
                r"(?:first|second|third|fourth|fifth|1st|2nd|3rd|4th|5th|last)(?: (?:one|option|item|pair))?)",
                match[1],
            )
        ):
            return SalesAction("add", match[1], size=size)
    if match := re.fullmatch(r"(?:add|put)\s+(them|both|these|those|all of them)", text):
        return SalesAction("add", "them" if match[1] == "all of them" else match[1])
    if match := re.fullmatch(
        rf"(?:add|put)\s+((?:all\s+)?(?:(?:{NUMBER})\s+)?(?:from\s+)?(?:my |the )?shortlist)",
        text,
    ):
        return SalesAction("add", match[1])
    if match := re.fullmatch(
        r"(show(?: me)?|give me|pick(?: out)?|shortlist|narrow (?:it|them) down to)\s+(.+)", text
    ):
        counted = []
        for clause in re.split(rf"(?:,\s*(?:and\s+)?|\s+and\s+)(?=(?:{NUMBER})\s)", match[2]):
            item = re.fullmatch(COUNTED, clause)
            if item is None:
                break
            count = int(item["count"]) if item["count"].isdigit() else NUMBERS[item["count"]]
            counted.append((item["name"], count))
        else:
            return SalesAction("shortlist", match[1], tuple(counted))
    if re.fullmatch(r"(?:(?:use|choose)\s+)?(?:size\s+)?[a-z0-9][a-z0-9 -]{0,24}", text):
        return SalesAction("variant", re.sub(r"^(?:(?:use|choose)\s+)?(?:size\s+)?", "", text))
    return None
