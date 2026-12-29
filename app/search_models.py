"""Search models."""

from decimal import Decimal
from typing import Annotated, Literal

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    StrictBool,
    StringConstraints,
    field_validator,
    model_validator,
)

from app.storefronts import StorefrontID

MAX_SEARCH_RESULTS = 20
SEARCH_PHASES = (
    "eligibility_seconds",
    "embedding_seconds",
    "branches_seconds",
    "hydration_seconds",
    "reranking_seconds",
    "postprocess_seconds",
)
MAX_EXCLUDED_BRANDS = 100
MAX_EXCLUDED_PRODUCTS = 5000

AttributeName = Literal[
    "color",
    "size",
    "material",
    "department",
    "age_range",
    "skin_type",
    "hair_type",
    "ingredients",
    "active_ingredients",
    "benefits",
    "material_type_free",
    "scent",
    "item_form",
    "unit_count",
    "fragrance_free",
    "product_type",
    "volume",
    "style",
]


AttributeValue = (
    StrictBool
    | Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=120)]
)


ProductID = Annotated[str, StringConstraints(pattern=r"^amazon:[A-Z0-9]{10}$")]


# Required groups are ANDed. Alternatives within one group are ORed.
ListingPhrase = Annotated[
    str,
    StringConstraints(
        strip_whitespace=True,
        min_length=2,
        max_length=70,
        pattern=r"^[\p{L}\p{N}]+(?:[ -][\p{L}\p{N}]+)*$",
    ),
]
ListingGroup = Annotated[list[ListingPhrase], Field(min_length=1, max_length=4)]


class ProductFilters(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    storefront_id: StorefrontID | None = None
    domain: Literal["beauty", "fashion"] | None = None
    family: str | None = Field(default=None, pattern=r"^[a-z][a-z_]{1,40}$")
    brand: str | None = Field(default=None, min_length=1, max_length=160)
    spf: int | None = Field(default=None, strict=True, ge=1, le=999, exclude_if=lambda v: v is None)
    min_price: Decimal | None = Field(default=None, ge=0, max_digits=20, decimal_places=2)
    max_price: Decimal | None = Field(default=None, ge=0, max_digits=20, decimal_places=2)
    min_rating: Decimal | None = Field(
        default=None,
        ge=0,
        le=5,
        max_digits=3,
        decimal_places=2,
        exclude_if=lambda value: value is None,
    )
    min_rating_count: int | None = Field(
        default=None, ge=0, le=999_999_999, strict=True, exclude_if=lambda value: value is None
    )
    audience: Literal["baby", "newborn", "adult"] | None = Field(
        default=None, exclude_if=lambda x: x is None
    )
    listing_terms: list[ListingGroup] = Field(
        default_factory=list, max_length=6, exclude_if=lambda v: not v
    )
    excluded_terms: list[ListingPhrase] = Field(
        default_factory=list, max_length=8, exclude_if=lambda v: not v
    )
    designs_any: list[Literal["floral", "frill"]] = Field(
        default_factory=list, max_length=2, exclude_if=lambda x: not x
    )
    exclude_types: list[
        Literal["dresses", "skirts", "shirts", "jackets", "pants", "jeans", "socks"]
    ] = Field(default_factory=list, max_length=7, exclude_if=lambda x: not x)
    department_exclusive: StrictBool | None = Field(
        default=None, exclude_if=lambda value: value is None
    )
    demo_in_stock: StrictBool | None = None
    attributes: dict[AttributeName, AttributeValue] = Field(default_factory=dict)
    exclude_product_ids: list[ProductID] = Field(
        default_factory=list, max_length=MAX_EXCLUDED_PRODUCTS
    )
    exclude_brands: list[
        Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=160)]
    ] = Field(default_factory=list, max_length=MAX_EXCLUDED_BRANDS)

    @field_validator("brand", "family")
    @classmethod
    def valid_text(cls, value):
        if value is not None:
            try:
                value.encode("utf-8")
            except UnicodeError as exc:
                raise ValueError("Filter text must be valid Unicode") from exc
            if "\x00" in value:
                raise ValueError("Filter text cannot contain NUL")
        return value

    @model_validator(mode="after")
    def check_constraints(self):
        for brand in self.exclude_brands:
            self.valid_text(brand)
        if (
            self.min_price is not None
            and self.max_price is not None
            and self.min_price > self.max_price
        ):
            raise ValueError("min_price must not exceed max_price")
        for key, value in self.attributes.items():
            if (key == "fragrance_free") != isinstance(value, bool):
                raise ValueError(
                    "fragrance_free requires a boolean; other attribute filters require text"
                )
            if isinstance(value, str):
                self.valid_text(value)
        return self


class ProductSearchRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    query: str = Field(
        min_length=1,
        max_length=1000,
        description="Relevance text; mandatory constraints must also be provided in filters. Maximum 1,000 UTF-8 bytes.",
    )
    filters: ProductFilters = Field(
        default_factory=ProductFilters,
        description="Mandatory constraints applied to both retrieval paths; never relaxed.",
    )
    limit: int = Field(default=5, ge=1, le=MAX_SEARCH_RESULTS)
    rerank: StrictBool = Field(
        default=True,
        description="Rerank eligible candidates with the installed local model. False explicitly returns the RRF baseline.",
    )
    product_goal: str = Field(
        default="",
        max_length=1200,
        description="Explicit product type from the user; source wording gates retrieval before ranking.",
    )
    concerns: list[
        Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=1000)]
    ] = Field(
        default_factory=list,
        max_length=20,
        description="Soft concerns for separate source-backed explanations; not mandatory filters.",
    )
    avoid_terms: list[
        Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=60)]
    ] = Field(
        default_factory=list,
        max_length=10,
        description="Soft retrieval hypotheses from task-scoped criticism; never eligibility filters or verified product facts.",
    )

    @field_validator("query")
    @classmethod
    def validate_query(cls, value):
        try:
            size = len(value.encode("utf-8"))
        except UnicodeError as exc:
            raise ValueError("Query must be valid Unicode") from exc
        if not value.strip() or size > 1000 or "\x00" in value:
            raise ValueError("Query must contain text and fit within 1,000 UTF-8 bytes without NUL")
        return value
