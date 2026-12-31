"""Apply per-turn exclusions and shopper defaults before calling catalog search."""

from collections.abc import Callable
from dataclasses import dataclass, field

from starlette.datastructures import State

from app.choice_memory import personalize, prepare_choices
from app.commerce_performance import StageTimer, accumulate_search_stages
from app.commerce_preparation import PreparedTurn
from app.search_models import MAX_EXCLUDED_PRODUCTS, ProductFilters, ProductSearchRequest
from app.shopper_profile import apply_defaults


@dataclass(kw_only=True)
class TurnSearch:
    """One search context per message. Include retries in the same timing totals."""

    runtime: State
    record: dict
    turn: PreparedTurn
    seen_ids: list[str]
    first_search: bool
    timings: StageTimer
    progress: Callable[[str], None] | None
    calls: int = field(default=0, init=False)
    stages: dict = field(default_factory=dict, init=False)

    def _run(self, request: ProductSearchRequest) -> dict:
        self.calls += 1
        with self.timings.measure("search_seconds"):
            result = self.runtime.product_search.search(request)
        accumulate_search_stages(self.stages, result)
        return result

    def search(self, request: ProductSearchRequest, *, guided: bool) -> dict:
        record = self.record
        message = self.turn.message
        state = self.turn.state
        if self.seen_ids or self.turn.unseen_stock:
            excluded = list(dict.fromkeys([*self.seen_ids, *request.filters.exclude_product_ids]))
            if len(excluded) > MAX_EXCLUDED_PRODUCTS:
                return {
                    "results": [],
                    "query": request.query,
                    "filters_applied": request.filters.model_dump(mode="json"),
                }
            fields = request.filters.model_dump()
            fields["exclude_product_ids"] = excluded
            if self.turn.unseen_stock:
                fields["demo_in_stock"] = True
            filters = ProductFilters.model_validate(fields)
            request = request.model_copy(update={"filters": filters})
        choices = None
        active_task = state.active()
        is_fresh_task = self.first_search or not (active_task and active_task.shown)
        if (
            not self.turn.restart
            and record.get("memory")
            and (record.get("anchor") or is_fresh_task)
            and not (active_task and active_task.recipient)
        ):
            choices = prepare_choices(
                record, request, message, self.runtime.product_search.database_url
            )
            if choices:
                excluded = list(
                    dict.fromkeys([*request.filters.exclude_product_ids, *sorted(choices[0])])
                )
                if len(excluded) <= MAX_EXCLUDED_PRODUCTS:
                    request = request.model_copy(
                        update={
                            "filters": request.filters.model_copy(
                                update={"exclude_product_ids": excluded}
                            )
                        }
                    )
        original_attributes = request.filters.attributes
        request = apply_defaults(
            request,
            {} if self.turn.restart else record.get("defaults", {}),
            message,
            state.active()
            if state.active() and state.active().query == request.product_goal
            else None,
        )
        if (
            "size" in request.filters.attributes
            and "size" not in original_attributes
            and request.filters.storefront_id
        ):
            request = request.model_copy(
                update={"filters": request.filters.model_copy(update={"demo_in_stock": True})}
            )
        if self.progress:
            self.progress("Finding products that match your preferences…")
        searched = self._run(request)
        applied = {
            k: v for k, v in request.filters.attributes.items() if k not in original_attributes
        }
        if (
            applied
            and not searched.get("results")
            and any(key in applied for key in ("material", "color"))
        ):
            # Saved style defaults are preferences. Keep explicit requirements and sizing.
            relaxed = {k: v for k, v in applied.items() if k in ("material", "color")}
            attrs = {k: v for k, v in request.filters.attributes.items() if k not in relaxed}
            request = request.model_copy(
                update={"filters": request.filters.model_copy(update={"attributes": attrs})}
            )
            searched = self._run(request)
            searched = {**searched, "unused_defaults": relaxed}
            applied = {k: v for k, v in applied.items() if k not in relaxed}
        if applied:
            searched = {**searched, "shopping_defaults": applied}
            if searched.get("available_relaxation") in applied:
                searched.pop("available_relaxation")
        result = personalize(searched, choices, anchor=record.get("anchor"))
        if guided:
            result = {**result, "guided_selection": True}
        return result
