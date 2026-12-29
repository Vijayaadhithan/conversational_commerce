"""Translate validated goals and filters into a bounded product search request."""

import re
from dataclasses import dataclass

from app.commerce_browsing import retrieval_avoid_terms
from app.commerce_cards import task_concerns
from app.commerce_goals import (
    OFFICE_USE,
    PARTY_USE,
    snow_footwear,
)
from app.commerce_taxonomy import IDENTITIES
from app.commerce_text import (
    negated,
    requested_product_count,
)
from app.listing_quality import title_product_type
from app.search_models import (
    MAX_SEARCH_RESULTS,
    ProductFilters,
    ProductSearchRequest,
)
from app.search_normalization import normalize_search


@dataclass(frozen=True)
class RecommendationQuery:
    request: ProductSearchRequest
    requested: int | None
    page_size: int
    limit: int
    snow_use: bool
    moisturizing_use: bool


def _product_goal(state, task, plan, query, keep_similarity):
    product_goal = task.query
    if state.storefront_id == "clothing":
        sleeve = re.search(r"\b(?:full|long|short)[ -]sleeves?d?\b", task.need, re.I)
        if (
            sleeve
            and not negated(sleeve[0], task.need)
            and not re.search(r"\bsleeve", product_goal, re.I)
        ):
            product_goal += " " + sleeve[0]
        if plan.intent == "similar" or keep_similarity:
            if re.search(r"\b(?:cloths|clothing|clothes|apparel|attire)\b", product_goal, re.I):
                kind = title_product_type(query, "apparel")
                if re.search(r"\b(?:pants|trousers|leggings)\b", query, re.I):
                    kind = "pants"
                if kind:
                    product_goal += " " + kind
    moisturizing_use = state.storefront_id == "clothing" and re.search(
        r"\bmoisturi[sz]ing\b", task.need, re.I
    )
    if moisturizing_use:
        product_goal += " with a moisturizing claim"
    if state.storefront_id == "clothing" and not re.search(
        r"\b(?:less formal|more casual|less dressy)\b", task.need, re.I
    ):
        office = re.search(OFFICE_USE, task.need, re.I)
        if office and not re.search(OFFICE_USE, product_goal, re.I):
            product_goal += f" for {office.group()}"
    if state.storefront_id == "clothing" and re.search(
        r"\b(?:dress(?:es)?|costumes?|outfits?)\b", product_goal, re.I
    ):
        party = re.search(PARTY_USE, task.need, re.I)
        if party and not re.search(PARTY_USE, product_goal, re.I):
            product_goal += f" for {party.group()}"
    snow_use = snow_footwear(product_goal, task.need)
    if snow_use and not snow_footwear(product_goal):
        product_goal += " for snow"
    bundle = task.sources.get("bundle_contents")
    if bundle:
        product_goal = f"{bundle['goal']} with {bundle['value']}"
        query = f"{product_goal} {task.need}".strip()
    if re.search(r"\bpockets?\b", task.need, re.I) and not negated("pockets", task.need):
        product_goal += " with pockets"
    need = normalize_search(task.need)
    if (
        re.search(r"\bshampoos?\b", product_goal, re.I)
        and not re.search(r"\bdandruff\b", product_goal, re.I)
        and re.search(r"\bdandruff\b", need, re.I)
        and not negated("dandruff", need)
    ):
        product_goal += " for dandruff"
    return query, product_goal, snow_use, bool(moisturizing_use)


def wants_shortlist(message):
    return bool(
        re.search(
            r"\b(?:recommend|suggest|pick|shortlist|help me choose|which (?:one|would)|best options?)\b",
            message,
            re.I,
        )
        and not re.search(r"\b(?:all|everything|entire|full list)\b", message, re.I)
    )


def _page_limits(state, task, plan, message):
    requested = requested_product_count(message)
    if state.storefront_id:
        default_limit = 3 if wants_shortlist(message) else 15
    else:
        default_limit = (task.last_search.get("page_size") if plan.intent == "more" else None) or 5
    page_size = min(requested or default_limit, MAX_SEARCH_RESULTS)
    limit = min(page_size, 100 - len(task.seen_ids)) if plan.intent == "more" else page_size
    return requested, page_size, limit


def _needs_reranking(
    storefront_id, task, plan, filters, product_goal, named_reference, keep_similarity, avoid_terms
):
    if (
        storefront_id == "beauty"
        and plan.intent in {"search", "refine", "new_task", "more"}
        and not (named_reference or keep_similarity or avoid_terms or plan.interpretation)
    ):
        # The category and literal listing constraints have already been applied.
        if filters.spf or (filters.brand and not task.need):
            return False
        if re.fullmatch(r"skin care|sunscreens?", task.query, re.I) and re.fullmatch(
            r"(?:skin (?:is )?(?:very )?(?:dry|oily|normal|combination|sensitive)|(?:dry|oily|normal|combination|sensitive) skin)",
            task.need,
            re.I,
        ):
            return False
        if re.fullmatch(r"shampoos? for dandruff", product_goal, re.I) and re.fullmatch(
            r"(?:anti[- ]?)?dandruff", task.need, re.I
        ):
            return False
    # Explicit identity, age and design gates run before retrieval. For these
    # narrow, verified requests RRF can rank without an external cross-encoder.
    exact_context = bool(
        (
            (
                filters.storefront_id == "clothing"
                and task.query == "clothing"
                and filters.attributes.get("department")
            )
            or filters.audience
            or filters.designs_any
            or filters.listing_terms
            or filters.exclude_types
            or filters.attributes.get("fragrance_free")
            or task.query == "moisturizers for men"
        )
        and not task.need
        and plan.intent in {"search", "new_task", "refine"}
    )
    plain_identity = bool(
        filters.storefront_id
        and plan.intent in {"search", "new_task", "refine", "more", "cheaper"}
        and not (
            task.need or plan.interpretation or named_reference or keep_similarity or avoid_terms
        )
        and re.fullmatch(
            "|".join(
                [
                    *IDENTITIES,
                    r"(?:(?:kids?|children)(?:['’]s?)? )?dress(?:es)?|shirts?|t[ -]?shirts?|handkerchiefs?|socks?|jeans|trousers|pants|shampoos?|conditioners?|necklaces?|sneakers?|boots?|lipsticks?|moisturi[sz]ers?",
                ]
            ),
            normalize_search(product_goal),
            re.I,
        )
    )
    # Both "office shirts" and "shirts for office wear" use the same
    # listing checks. Keep reranking for additional preferences.
    office_shirts = (
        storefront_id == "clothing"
        and not keep_similarity
        and re.fullmatch(r"shirts?", task.query, re.I)
        and re.fullmatch(OFFICE_USE, task.need, re.I)
        and re.search(OFFICE_USE, product_goal, re.I)
    )
    # Typed edits and identity-specific requests have already passed the SQL
    # gates. Keep hybrid ranking for these, including on an external outage.
    structured = bool(
        storefront_id
        and plan.intent in {"search", "new_task", "refine"}
        and not (plan.interpretation or named_reference or avoid_terms)
        and (
            office_shirts
            or not task.need
            and (
                re.fullmatch(r"(?:office shirts?|walking shoes?)", task.query, re.I)
                or filters.attributes.get("size")
                or filters.attributes.get("material")
                and re.search(r"100\s*%", str(filters.attributes["material"]))
            )
            or (
                task.filters.family == "watches"
                and task.recipient
                and re.fullmatch(
                    r"(?:nothing (?:too )?flashy|understated|subtle|minimalist)", task.need, re.I
                )
            )
        )
    )
    return not (exact_context or plain_identity or structured)


def build_query(state, task, plan, message, query, filters, *, named_reference, keep_similarity):
    query, product_goal, snow_use, moisturizing_use = _product_goal(
        state, task, plan, query, keep_similarity
    )
    requested, page_size, limit = _page_limits(state, task, plan, message)
    avoid_terms = retrieval_avoid_terms(task)
    if filters.audience in {"newborn", "baby"} and plan.intent != "similar":
        query = " ".join([filters.audience, query, *filters.designs_any])
    terms = " ".join(" or ".join(group) for group in filters.listing_terms)
    if terms and len((query + " " + terms).encode()) <= 1000:
        query += " " + terms
    request = ProductSearchRequest(
        rerank=_needs_reranking(
            state.storefront_id,
            task,
            plan,
            filters,
            product_goal,
            named_reference,
            keep_similarity,
            avoid_terms,
        ),
        query=query,
        product_goal=product_goal,
        concerns=task_concerns(task),
        avoid_terms=avoid_terms,
        filters=ProductFilters.model_validate(filters.model_dump()),
        limit=min(limit + bool(named_reference), MAX_SEARCH_RESULTS),
    )
    return RecommendationQuery(request, requested, page_size, limit, snow_use, moisturizing_use)
