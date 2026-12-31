"""Structured intent proposals and persisted shopping state, independent of transcript summaries."""

from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, StrictBool, model_validator

# Retain established imports while runtime consumers use the owning modules.
from app.commerce_prompts import PLANNER_PROMPT as PLANNER_PROMPT
from app.commerce_prompts import STOREFRONT_PROMPT as STOREFRONT_PROMPT
from app.commerce_prompts import planner_context as planner_context
from app.commerce_prompts import planner_examples as planner_examples
from app.commerce_taxonomy import FAMILIES as FAMILIES
from app.search_models import MAX_SEARCH_RESULTS, ProductFilters
from app.storefronts import StorefrontID

ACTIVE_TASK_LIMIT = 5
ARCHIVED_TASK_LIMIT = 20
TASK_LIMIT = ACTIVE_TASK_LIMIT + ARCHIVED_TASK_LIMIT
RECENT_PRODUCT_LIMIT = 2 * MAX_SEARCH_RESULTS

FieldName = Literal[
    "query",
    "need",
    "recipient",
    "require_listing",
    "remove_listing",
    "exclude_listing",
    "domain",
    "family",
    "brand",
    "min_price",
    "max_price",
    "demo_in_stock",
    "min_rating",
    "unsupported",
    "attribute.color",
    "attribute.size",
    "attribute.material",
    "attribute.department",
    "attribute.age_range",
    "attribute.skin_type",
    "attribute.hair_type",
    "attribute.ingredients",
    "attribute.active_ingredients",
    "attribute.benefits",
    "attribute.material_type_free",
    "attribute.scent",
    "attribute.item_form",
    "attribute.unit_count",
    "attribute.fragrance_free",
    "attribute.product_type",
    "attribute.volume",
    "attribute.style",
]


class Change(BaseModel):
    model_config = ConfigDict(extra="forbid")
    field: FieldName
    value: str | StrictBool | None
    evidence: str = Field(min_length=1, max_length=500)

    @model_validator(mode="before")
    @classmethod
    def single_listing_change(cls, raw):
        """Some providers mirror a stored filter instead of returning a scalar delta.
        Map only unambiguous singletons. Empty lists are never removal authority.
        """
        if not isinstance(raw, dict) or not isinstance(raw.get("field"), str):
            return raw
        names = {"listing_terms": "require_listing", "excluded_terms": "exclude_listing"}
        key = names.get(raw["field"], raw["field"])
        if key not in {"require_listing", "exclude_listing"}:
            return raw
        value = raw.get("value")
        if isinstance(value, list) and len(value) == 1 and isinstance(value[0], str):
            value = value[0]
        return {**raw, "field": key, "value": value}


class TaskRequest(BaseModel):
    """One product scope; shared concerns may join independently verified source spans."""

    model_config = ConfigDict(extra="forbid")
    evidence: str = Field(min_length=1, max_length=1000)
    changes: list[Change] = Field(default_factory=list, max_length=20)


class SearchInterpretation(BaseModel):
    """Retrieval hypotheses, never evidence of user constraints or product facts."""

    model_config = ConfigDict(extra="forbid")
    query: str = Field(min_length=1, max_length=500)
    evidence: str = Field(min_length=1, max_length=500)
    avoid_terms: list[str] = Field(default_factory=list, max_length=5)


class AssistantAction(BaseModel):
    """Structured parameters for unified sales, cart, advice, outfit, and memory intents."""

    model_config = ConfigDict(extra="forbid")
    kind: Literal[
        "add_cart",
        "save_wishlist",
        "remove_cart",
        "view_cart",
        "checkout",
        "profile_save",
        "profile_forget",
        "profile_read",
        "profile_clear",
        "memory_enable",
        "memory_disable",
        "memory_show",
        "memory_recall",
        "advice_pick",
        "advice_hesitation",
        "advice_fit",
        "advice_style",
        "advice_price",
        "advice_quality",
        "advice_value",
        "outfit_discover",
        "outfit_build",
        "consult_advice",
    ]
    positions: list[int] = Field(default_factory=list)
    size: str = ""
    criterion: str = ""
    memory_fields: dict[str, str] = Field(default_factory=dict)
    occasion: str = ""
    items: list[str] = Field(default_factory=list)
    total_budget: str = ""
    topic: str = ""

    @model_validator(mode="before")
    @classmethod
    def coerce_nulls(cls, raw):
        if not isinstance(raw, dict):
            return raw
        cleaned = dict(raw)
        for field in ("size", "criterion", "occasion", "total_budget", "topic"):
            if cleaned.get(field) is None:
                cleaned[field] = ""
        for field in ("positions", "items"):
            if cleaned.get(field) is None:
                cleaned[field] = []
        if isinstance(cleaned.get("memory_fields"), dict):
            cleaned["memory_fields"] = {
                str(k): "" if v is None else str(v) for k, v in cleaned["memory_fields"].items()
            }
        elif cleaned.get("memory_fields") is None:
            cleaned["memory_fields"] = {}
        return cleaned


class IntentPlan(BaseModel):
    model_config = ConfigDict(extra="forbid")
    scope: Literal["shopping", "smalltalk", "off_topic", "unclear"] | None = None
    # A quoted request inside a longer correction, never free-form retrieval text.
    shopping_clause: str | None = Field(
        default=None, min_length=1, max_length=500, exclude_if=lambda v: v is None
    )
    dialogue_act: (
        Literal[
            "social", "frustration", "appreciation", "photo_problem", "pause", "audience_question"
        ]
        | None
    ) = Field(default=None, exclude_if=lambda value: value is None)
    requested_storefront: StorefrontID | None = None
    intent: Literal[
        "search",
        "refine",
        "more",
        "cheaper",
        "different_brand",
        "details",
        "compare",
        "similar",
        "clarify",
        "new_task",
        "switch_task",
        "reset",
        "preferences",
        "smalltalk",
        "answer",
        "feedback",
        "consult",
        "cart_action",
        "profile_memory",
        "outfit_plan",
        "advice",
    ]
    evidence: str = Field(min_length=1, max_length=500)
    recommendation_requested: StrictBool | None = Field(
        default=None,
        description="True when the user wants product suggestions now, based on the latest message and saved conversation context; false for discussion, deferral, or refusal. Null is for legacy plans only.",
    )
    changes: list[Change] = Field(default_factory=list, max_length=20)
    requests: list[TaskRequest] = Field(default_factory=list, max_length=5)
    positions: list[int] = Field(default_factory=list, max_length=MAX_SEARCH_RESULTS)
    task_id: int | None = Field(default=None, ge=1, le=TASK_LIMIT)
    feedback: Literal["like", "dislike"] | None = None
    cheaper_than_reference: StrictBool = False
    interpretation: SearchInterpretation | None = None
    assistant_action: AssistantAction | None = Field(
        default=None, exclude_if=lambda value: value is None
    )
    question_kind: Literal[
        "product_type", "skin_profile", "recipient", "reference", "multiple", "general"
    ] = "product_type"


class Concern(BaseModel):
    model_config = ConfigDict(extra="forbid")
    value: str = Field(min_length=1, max_length=1000)
    evidence: str = Field(min_length=1, max_length=4000)


class ProductFeedback(BaseModel):
    model_config = ConfigDict(extra="forbid")
    sentiment: Literal["like", "dislike"]
    evidence: str = Field(min_length=1, max_length=4000)
    product_ids: list[str] = Field(min_length=1, max_length=MAX_SEARCH_RESULTS)


class ShoppingTask(BaseModel):
    model_config = ConfigDict(extra="forbid")
    id: int
    query: str = ""
    need: str = ""
    needs: list[Concern] = Field(default_factory=list, max_length=20)
    recipient: str = ""
    filters: ProductFilters = Field(default_factory=ProductFilters)
    unsupported: list[str] = Field(default_factory=list, max_length=10)
    sources: dict[str, dict] = Field(default_factory=dict)
    shown: list[dict] = Field(default_factory=list, max_length=MAX_SEARCH_RESULTS)
    recently_shown: list[dict] = Field(
        default_factory=list, max_length=RECENT_PRODUCT_LIMIT, exclude_if=lambda rows: not rows
    )
    seen_ids: list[str] = Field(default_factory=list, max_length=100)
    last_search: dict = Field(default_factory=dict)
    pending_question: str = ""
    pending_kind: str = ""
    focused_positions: list[int] = Field(default_factory=list, max_length=MAX_SEARCH_RESULTS)
    focused_product_ids: list[str] = Field(
        default_factory=list, max_length=MAX_SEARCH_RESULTS, exclude_if=lambda ids: not ids
    )
    comparison_ids: list[str] = Field(
        default_factory=list, max_length=2, exclude_if=lambda ids: not ids
    )
    feedback: list[ProductFeedback] = Field(default_factory=list, max_length=20)

    def requirements(self):
        """Snapshot the shopping brief without mutating saved filters or evidence."""
        return {
            "query": self.query,
            "need": self.need,
            "recipient": self.recipient,
            "filters": self.filters.model_dump(mode="json"),
        }


class PendingSearch(BaseModel):
    message: str = Field(max_length=4000)
    plan: IntentPlan


class SessionBrief(BaseModel):
    """Session-wide conversational context shared across tasks, never hard SQL filters."""

    model_config = ConfigDict(extra="forbid")
    occasion: str = Field(default="", max_length=160)
    style_vibe: list[str] = Field(default_factory=list, max_length=6)
    recipient_context: str = Field(default="", max_length=160)
    session_budget: str = Field(default="", max_length=80)
    soft_dislikes: list[str] = Field(default_factory=list, max_length=8)
    notes: list[str] = Field(default_factory=list, max_length=8)
    history_digest: list[str] = Field(default_factory=list, max_length=12)

    def is_empty(self) -> bool:
        return not (
            self.occasion
            or self.style_vibe
            or self.recipient_context
            or self.session_budget
            or self.soft_dislikes
            or self.notes
            or self.history_digest
        )


class ShoppingState(BaseModel):
    model_config = ConfigDict(extra="forbid")
    version: Literal[1] = 1
    browsing_paused: bool = Field(default=False, exclude_if=lambda value: not value)
    last_dialogue_act: str = Field(default="", exclude_if=lambda value: not value)
    storefront_id: StorefrontID | None = None
    tasks: list[ShoppingTask] = Field(default_factory=list, max_length=ACTIVE_TASK_LIMIT)
    archived_tasks: list[ShoppingTask] = Field(
        default_factory=list, max_length=ARCHIVED_TASK_LIMIT, exclude_if=lambda tasks: not tasks
    )
    pending_request: PendingSearch | None = Field(
        default=None, exclude_if=lambda pending: pending is None
    )
    pending_shared_refinement: PendingSearch | None = Field(
        default=None, exclude_if=lambda pending: pending is None
    )
    session_brief: SessionBrief = Field(
        default_factory=SessionBrief, exclude_if=lambda brief: brief.is_empty()
    )
    disclaimer_shown: bool = Field(default=False, exclude_if=lambda value: not value)
    active_task_id: int | None = None
    pending_question: str = ""
    pending_kind: str = ""
    turns: int = 0
    displayed_task_ids: list[int] = Field(default_factory=list, max_length=5)

    def active(self):
        return next((task for task in self.tasks if task.id == self.active_task_id), None)

    def add_task(self):
        last_id = max((task.id for task in [*self.tasks, *self.archived_tasks]), default=0)
        task = ShoppingTask(id=last_id + 1)
        self.tasks.append(task)
        return task


def preference_view(state):
    value = state.model_dump(
        mode="json",
        exclude={"tasks", "archived_tasks", "pending_request", "pending_shared_refinement"},
    )
    if state.archived_tasks:
        value["archived_tasks"] = [
            {"id": task.id, "query": task.query} for task in state.archived_tasks
        ]
    value["tasks"] = [
        dict(
            task.model_dump(
                mode="json",
                exclude={
                    "shown",
                    "recently_shown",
                    "focused_product_ids",
                    "comparison_ids",
                    "last_search",
                    "seen_ids",
                },
            ),
            seen_count=len(task.seen_ids),
        )
        for task in state.tasks
    ]
    return value


def shopping_state_for(record: dict) -> ShoppingState:
    """Restore state with the immutable conversation scope as the authority."""
    state = ShoppingState.model_validate(record["shopping_state"])
    state.storefront_id = record.get("storefront_id")
    return state
