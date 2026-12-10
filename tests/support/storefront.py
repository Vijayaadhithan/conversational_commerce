"""Storefront search fixtures and turn helpers."""

from decimal import Decimal

from app.commerce import handle_turn
from app.commerce_models import IntentPlan
from app.commerce_storefront import handle_storefront_turn
from app.listing_explanations import concern_evidence
from app.listing_quality import listing_quality
from support.catalog import product


class SectionSearch:
    def __init__(
        self, section="clothing", family="apparel", title="Comfortable soft fleece jacket"
    ):
        self.calls = []
        self.section, self.family, self.title = section, family, title

    def search(self, request):
        self.calls.append(request.model_copy(deep=True))
        rows = []
        # Leave enough matching inventory for rejection recovery and later pages.
        for i in range(1, 61):
            row = product(f"B{i:09d}", "29.99")
            row["title"] = self.title + f" {i}"
            row["category"].update(
                domain="beauty" if self.section == "beauty" else "fashion", family=self.family
            )
            row["attributes"]["department"] = {"value": "mens", "field": "/title"}
            row["listing_evidence"] = [{"field": "/title", "text": row["title"]}]
            row["concern_evidence"] = concern_evidence(row, request.concerns)
            row["listing_quality"] = listing_quality(row, request, row["concern_evidence"])
            amount = Decimal(row["price"]["amount"])
            if request.filters.max_price is not None and amount > request.filters.max_price:
                continue
            if request.filters.min_price is not None and amount < request.filters.min_price:
                continue
            if row["product_id"] not in request.filters.exclude_product_ids:
                rows.append(row)
        return {
            "results": rows[: request.limit],
            "build_id": "fixture",
            "run_id": "fixture",
            "filters_applied": request.filters.model_dump(mode="json"),
        }


def scoped_turn(state, message, search, intent="refine", **kwargs):
    return handle_storefront_turn(
        state.model_dump(),
        IntentPlan(intent=intent, evidence=message, scope="shopping", **kwargs),
        message,
        search.search,
        handle_turn,
    )
