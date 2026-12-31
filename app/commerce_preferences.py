"""Preferences for validated shopping conversations."""

import re
from decimal import Decimal

from app.commerce_concerns import SKIN_CONCERN, concern_covered
from app.commerce_errors import IntentError, PreferenceConflict
from app.commerce_filter_edits import (
    _apply_attribute_preference,
    _apply_literal_filters,
    _apply_text_preference,
    explicit_size,
    strip_obsolete_query_modifier,
    strip_rating_modifier,
)
from app.commerce_goals import semantic_product_scope
from app.commerce_models import Concern
from app.commerce_ratings import rating_requirements
from app.commerce_refinements import check_coverage
from app.commerce_taxonomy import FAMILIES
from app.commerce_text import (
    FOREIGN_CURRENCY,
    amounts,
    budget_overrides,
    budget_text,
    can_clear,
    evidence_ok,
    matching_families,
    negated,
    normalized,
    product_mentions,
)
from app.listing_constraints import (
    OPERATORS,
    apply_features,
    planner_features,
    planner_removal,
    quoted_features,
)
from app.search_models import ProductFilters
from app.shopper_language import SPF


def apply_changes(task, plan, message, *, storefront_id=None):
    fields = task.filters.model_dump(mode="json")
    scope = plan.requested_storefront or storefront_id or task.filters.storefront_id
    features = planner_features(plan, message)
    removal = planner_removal(task.filters, plan, message)
    if (features or removal) and (
        not scope
        or plan.intent not in {"search", "new_task", "refine", "clarify"}
        or plan.recommendation_requested is False
    ):
        raise IntentError("Listing conditions require an explicit storefront request")
    plan.changes = [c for c in plan.changes if c.field not in OPERATORS]
    if (
        scope
        and plan.recommendation_requested is not False
        and plan.intent in {"search", "new_task", "refine", "clarify"}
    ):
        for feature in quoted_features(message):
            if not feature.excluded and " or " in feature.words:
                alternatives = feature.words.split(" or ")
                features = [f for f in features if f.excluded or f.words not in alternatives]
                if any(
                    c.field.startswith("attribute.")
                    and c.value
                    and normalized(str(c.value)) in alternatives
                    for c in plan.changes
                ):
                    raise PreferenceConflict("Should I accept either option, or is one required?")
            if not any(
                c.field.startswith("attribute.")
                and c.value
                and normalized(str(c.value)) == feature.words
                for c in plan.changes
            ):
                features.append(feature)
    # Keep a single representation for enforceable listing features. A duplicate
    # soft concern could otherwise survive a later explicit feature removal.
    words = {f.words for f in features}
    plan.changes = [
        c
        for c in plan.changes
        if not (c.field == "need" and isinstance(c.value, str) and normalized(c.value) in words)
    ]
    semantic_scope = semantic_product_scope(plan, message, storefront_id=scope)
    if semantic_scope:
        fields.update(domain=semantic_scope["domain"], family=semantic_scope["family"])
    changed = set()
    effective = []
    # Older sessions stored one concern string. Preserve it and its original evidence.
    if task.need and not task.needs:
        task.needs = [
            Concern(
                value=task.need, evidence=task.sources.get("need", {}).get("evidence", task.need)
            )
        ]
    for change in plan.changes:
        key, value = change.field, change.value
        if (
            key == "need"
            and not evidence_ok(change.evidence, message)
            and any(
                evidence_ok(change.evidence, item.evidence)
                or evidence_ok(change.evidence, item.value)
                for item in task.needs
            )
        ):
            # Old quoted concerns are already retained; they are not fresh changes.
            continue
        if (
            key in {"domain", "family"}
            and isinstance(value, str)
            and not task.query
            and not matching_families(message)
            and re.search(SKIN_CONCERN, task.need + " " + message, re.I)
            and normalized(value.replace("_", " ")) not in normalized(message)
        ):
            # Taxonomy inferred from a concern is owned by guided discovery below.
            continue
        current = (
            getattr(task, key)
            if key in {"query", "need", "recipient"}
            else fields["attributes"].get(key.split(".", 1)[1])
            if key.startswith("attribute.")
            else fields.get(key)
        )
        # A repair may emit null for a rejected, never-applied optional attribute.
        # Ignoring that no-op cannot remove any saved requirement.
        if key.startswith("attribute.") and value is None and current is None:
            # Older plans may only have the modifier embedded in the product query.
            if key not in {"attribute.color", "attribute.material"} or not can_clear(
                key, change.evidence
            ):
                continue
        # Restating an existing fact is not a new preference or new evidence.
        # Discard these no-ops rather than attributing old facts to the latest message.
        denied = (isinstance(value, str) and negated(value, message)) or (
            key == "attribute.fragrance_free"
            and value is True
            and negated("fragrance free", message)
        )
        if (
            key == "attribute.style"
            and isinstance(value, str)
            and normalized(value) in {"silver", "gold"}
        ):
            raise IntentError(
                "Silver/gold alone is not a style. Preserve the literal phrase in query/need; use color or material filters only when explicitly specified"
            )
        size_evidence = None
        if key == "attribute.size" and isinstance(value, str):
            size_evidence = explicit_size(value, change.evidence)
            if size_evidence and negated(size_evidence, message):
                raise IntentError("Excluded size cannot become a positive requirement")
            system = re.search(r"\b(US|UK|EU)\b", message)
            if system and system.group().casefold() not in normalized(value).split():
                raise IntentError("Required sizing system was omitted")
        same_concern = (
            key == "need"
            and isinstance(value, str)
            and any(concern_covered(value, item.value) for item in task.needs)
        )
        if value is not None and (current == value or same_concern) and not denied:
            continue
        if (key in changed and key not in {"need", "unsupported"}) or not evidence_ok(
            change.evidence, message
        ):
            raise IntentError("Preference change lacks unique current-message evidence")
        changed.add(key)
        if denied:
            raise IntentError("Negated preference cannot become a positive requirement")
        # A model may explicitly encode an unknown initial product type as null.
        # This is a no-op, never permission to clear an existing product goal.
        if key == "query" and value is None and not task.query:
            continue
        if value is None:
            if not can_clear(key, change.evidence):
                raise IntentError("Constraint removal was not explicit")
        elif isinstance(value, str) and len(value.encode()) > 1000:
            raise IntentError("Extracted preference exceeds supported size")
        if key in {"domain", "family"} and isinstance(value, str):
            mentions = product_mentions(message)
            families = list(dict.fromkeys(m[2] for m in mentions))
            if len(families) == 1:
                mapped = families[0] if key == "family" else FAMILIES[families[0]][0]
                # Taxonomy codes are application-owned mappings. Repair an invented
                # code, but do not erase a conflicting category the user stated.
                if value == mapped or normalized(value.replace("_", " ")) not in normalized(
                    message
                ):
                    value = change.value = mapped
                    change.evidence = mentions[0][3]
        quote = normalized(change.evidence)
        if (
            key == "query"
            and isinstance(value, str)
            and normalized(value)
            in {
                "product",
                "products",
                "item",
                "items",
                "something",
                "stuff",
                "thing",
                "things",
                "prduct",
                "prdct",
            }
        ):
            # These words do not select a product type. Keep the concern and clarify.
            continue
        # A colour or size edit can repeat the garment without restating the
        # recipient. Keep that part of the established goal unless replaced.
        if (
            key == "query"
            and plan.intent == "refine"
            and scope == "clothing"
            and re.fullmatch(r"(?:kids?|children)(?:['’]s?)? dress(?:es)?", task.query, re.I)
            and re.fullmatch(r"dress(?:es)?", str(value), re.I)
            and not re.search(
                r"\b(?:men|women|ladies|adults?|girls?|boys?|baby|toddler|instead|reset)\b",
                message,
                re.I,
            )
            and any(
                c.field in {"attribute.color", "attribute.size", "min_price", "max_price"}
                for c in plan.changes
            )
        ):
            continue
        if key in {"query", "need", "recipient"}:
            _apply_text_preference(task, fields, change, message, scope, semantic_scope)
        elif key == "unsupported":
            if value is None:
                task.unsupported = []
            elif isinstance(value, str) and evidence_ok(value, message):
                if value not in task.unsupported:
                    if len(task.unsupported) >= 10:
                        raise PreferenceConflict(
                            "There are ten unsupported requirements. Which should I remove before adding another?"
                        )
                    task.unsupported.append(value)
            else:
                raise IntentError("Unsupported requirement lacks evidence")
        elif key in {"min_price", "max_price"}:
            if re.search(FOREIGN_CURRENCY, message, re.I):
                continue
            if value is not None:
                amount = (
                    re.fullmatch(
                        r"(?:USD\s*|\$\s*)?([+-]?\d+(?:\.\d{1,2})?)\s*(?:USD|dollars?|\$)?",
                        value.strip(),
                        re.I,
                    )
                    if isinstance(value, str)
                    else None
                )
                computed = budget_overrides(change.evidence).get(key)
                if not amount or (
                    Decimal(amount.group(1)) not in amounts(budget_text(change.evidence))
                    and (computed is None or Decimal(amount.group(1)) != Decimal(computed))
                ):
                    raise IntentError("Budget must contain one explicitly stated USD amount")
                value = change.value = amount.group(1)
            fields[key] = value
        elif key == "domain":
            if value is not None and not isinstance(value, str):
                raise IntentError("Text domain required")
            if (
                value is not None
                and value not in {FAMILIES[name][0] for name in matching_families(change.evidence)}
                and value not in quote
            ):
                raise IntentError("Domain was not supported")
            fields[key] = value
        elif key == "family":
            if value is not None and not isinstance(value, str):
                raise IntentError("Text family required")
            if (
                value is not None
                and value not in matching_families(change.evidence)
                and value.replace("_", " ") not in quote
            ):
                raise IntentError("Category was not supported")
            fields[key] = value
        elif key == "brand":
            if value is not None and (not isinstance(value, str) or normalized(value) not in quote):
                raise IntentError("Brand was not stated")
            if value and negated(value, message):
                raise IntentError("Excluded brand cannot become a positive requirement")
            fields[key] = value
            if value is None:
                fields["exclude_brands"] = []
        elif key == "min_rating":
            if value is None:
                fields["min_rating"] = None
                strip_rating_modifier(task, message)
            else:
                # Free text is parsed separately by rating_requirements. A planner
                # cannot invent a rating or clear one using a generic change.
                minimum = rating_requirements(message)[0].get("min_rating")
                if (
                    minimum is None
                    or not isinstance(value, str)
                    or not re.fullmatch(r"[0-5](?:\.\d{1,2})?", value)
                    or Decimal(value) != minimum
                ):
                    raise IntentError("Use an explicit rating request or filter edit")
                fields[key] = minimum
        elif key == "demo_in_stock":
            if scope is None or value not in (True, None):
                raise IntentError("Availability filters require a demo storefront")
            if value is True and not re.search(r"\b(?:in|it) stock\b", quote):
                raise IntentError("In-stock requirement was not stated")
            fields[key] = value
        else:
            attr_name = key.split(".", 1)[1]
            previous = fields["attributes"].get(attr_name)
            _apply_attribute_preference(fields, change, message, quote, size_evidence)
            strip_obsolete_query_modifier(
                task, attr_name, previous, fields["attributes"].get(attr_name), message
            )
        task.sources[key] = (
            {
                "value": task.need,
                "source": "combined_user_concerns",
                "items": [item.model_dump() for item in task.needs],
            }
            if key == "need"
            else {"value": value, "evidence": change.evidence, "source": "user"}
        )
        effective.append(change)
    plan.changes = effective
    _apply_literal_filters(task, fields, plan, message, scope)
    if (
        scope == "beauty"
        and plan.intent in {"search", "new_task", "refine"}
        and plan.recommendation_requested is not False
    ):
        if re.fullmatch(r"(?:remove|drop|clear) (?:the )?spf(?: filter)?[.! ]*", message, re.I):
            fields.pop("spf", None)
            task.sources.pop("spf", None)
        elif spf := SPF.search(message):
            if len(SPF.findall(message)) != 1 or re.search(
                r"\b(?:no|not|without|except|avoid|over|under|above|below|between|at least|at most|minimum|maximum|or|instead of|more than|less than)\s+(?:an? )?spf|\bspf[ -]*[0-9]+\s*(?:or|and|to|[-/])\s*[0-9]",
                message,
                re.I,
            ):
                raise PreferenceConflict("Which single SPF value should I use?")
            fields["spf"] = int(spf[1])
            task.sources["spf"] = {"value": int(spf[1]), "evidence": spf[0], "source": "user"}
    apply_features(task, fields, features, message, removal)
    if scope:
        check_coverage(task, fields, plan, message)
    if fields.get("min_price") is not None and fields.get("max_price") is not None:
        low, high = Decimal(fields["min_price"]), Decimal(fields["max_price"])
        if low.is_finite() and high.is_finite() and low >= 0 and high >= 0 and low > high:
            raise PreferenceConflict(
                "Your new budget conflicts with the saved price range. Which minimum or maximum should I change or remove?"
            )
    task.filters = ProductFilters.model_validate(fields)
