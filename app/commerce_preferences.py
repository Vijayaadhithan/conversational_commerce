"""Preferences for validated shopping conversations."""

import re
from decimal import Decimal
from difflib import SequenceMatcher

from app.clothing_sizes import WAIST_BY_INSEAM, WAIST_SIZE, waist_size
from app.commerce_brief import KIN, SIZE, size_value
from app.commerce_errors import IntentError, PreferenceConflict
from app.commerce_goals import semantic_product_family, semantic_product_scope
from app.commerce_models import (
    Change,
    Concern,
)
from app.commerce_ratings import rating_requirements
from app.commerce_recipients import recipient_evidence
from app.commerce_refinements import check_coverage
from app.commerce_taxonomy import FAMILIES
from app.commerce_text import (
    FOREIGN_CURRENCY,
    MATERIAL_FREE_TERM,
    PURE_FABRIC,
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
from app.search_normalization import normalize_search


def explicit_size(value, evidence):
    """Match the same numeric size and system on either side of the word 'size'."""
    if waist := waist_size(value):
        for pattern in (WAIST_SIZE, WAIST_BY_INSEAM):
            for quoted in pattern.finditer(evidence):
                if waist_size(quoted[0]) == waist:
                    return quoted[0]
        raise IntentError("Waist or inseam was not stated in the evidence")
    number = r"\d{1,3}(?:\.\d{1,2})?"
    pattern = rf"(?<![\w.])(?:(US|UK|EU)\s+(?:size\s+)?({number})|(?:size\s+)?({number})\s+(US|UK|EU))(?!\w|[./-]\d)"
    proposed = re.fullmatch(pattern, value.strip(), re.I)
    if not proposed:
        return None

    def pair(match):
        return ((match[1] or match[4]).upper(), match[2] or match[3])

    for match in re.finditer(pattern, evidence, re.I):
        if pair(match) == pair(proposed):
            return match.group()
    raise IntentError("Size or sizing system was not stated in the evidence")


def _apply_text_preference(task, fields, change, message, scope, semantic_scope):
    key, value = change.field, change.value
    quote = normalized(change.evidence)
    if value is not None and not isinstance(value, str):
        raise IntentError("Text preference required")
    if value and not evidence_ok(value, change.evidence):
        raise IntentError("Text preference was not stated")
    if value and negated(value, message):
        raise IntentError("Negated preference cannot become a positive requirement")
    if key == "query" and value:
        proposed, supported = matching_families(value), matching_families(change.evidence)
        if (not proposed or not set(proposed) & set(supported)) and not semantic_scope:
            if not proposed and not supported:
                raise IntentError(
                    "Literal product needs a category classification: add a family change "
                    "using a supported context family as value and the product quote as "
                    "evidence. Keep the query literal; set requested_storefront. "
                    "A concern alone is not a product."
                )
            raise IntentError("Product goal was not stated by the user")
        if not task.query and len(supported) == 1:
            family = supported[0]
            fields.update(domain=FAMILIES[family][0], family=family)
            for category, mapped in (("domain", FAMILIES[family][0]), ("family", family)):
                task.sources[category] = {
                    "value": mapped,
                    "evidence": change.evidence,
                    "source": "product_type_mapping",
                }
        elif semantic_scope:
            for category, mapped in (
                ("domain", semantic_scope["domain"]),
                ("family", semantic_scope["family"]),
            ):
                task.sources[category] = {
                    "value": mapped,
                    "evidence": change.evidence,
                    "source": "semantic_product_classification"
                    if semantic_scope["family"]
                    else "scoped_semantic_browsing",
                    "storefront_id": scope,
                }
    if key == "need":
        if value is None:
            if len(task.needs) > 1 and re.search(r"\b(?:except|keep|but)\b", quote):
                raise PreferenceConflict(
                    "Please name the exact concern to remove so I can keep the others unchanged."
                )
            all_concerns = re.search(r"\ball\b|forget everything|start over", quote)
            targets = [item for item in task.needs if normalized(item.value) in quote]
            if len(task.needs) > 1 and not all_concerns and not targets:
                raise PreferenceConflict(
                    "Which saved concern should I remove? Quote that concern, or explicitly say 'clear all concerns'."
                )
            task.needs = (
                [item for item in task.needs if item not in targets]
                if targets and not all_concerns
                else []
            )
        else:
            if len(task.needs) >= 20:
                raise PreferenceConflict(
                    "There are 20 saved concerns. Which concerns should I remove before adding another?"
                )
            task.needs.append(Concern(value=value, evidence=change.evidence))
        task.need = "; ".join(item.value for item in task.needs)
    else:
        setattr(task, key, value or "")


def _apply_attribute_preference(fields, change, message, quote, size_evidence):
    key, value = change.field, change.value
    name = key.split(".", 1)[1]
    if value is None:
        fields["attributes"].pop(name, None)
    else:
        recipient = recipient_evidence(change.evidence) if name == "department" else None
        if name == "fragrance_free":
            if type(value) is not bool or (value and not re.search(r"fragrance[ -]free", quote)):
                raise IntentError("Fragrance-free cannot be inferred from unscented")
            if value and negated("fragrance free", message):
                raise IntentError(
                    "Negated fragrance-free claim cannot become a positive requirement"
                )
            if not value and not re.search(
                r"not fragrance[ -]free|contains fragrance|with fragrance", quote
            ):
                raise IntentError("Negative fragrance claim was not stated")
        elif not isinstance(value, str) or not (
            (recipient and normalized(value) == recipient[1])
            or size_evidence
            or evidence_ok(value, quote)
        ):
            raise IntentError("Attribute value was not stated")
        elif negated(value, message):
            raise IntentError("Excluded attribute cannot become a positive requirement")
        fields["attributes"][name] = value


def _apply_literal_filters(task, fields, plan, message, scope):
    # Deterministic numeric bounds override any LLM interpretation of the comparator.
    for key, value in budget_overrides(message).items():
        if plan.recommendation_requested is False and not any(
            change.field == key for change in plan.changes
        ):
            continue
        if re.search(FOREIGN_CURRENCY, message, re.I) or any(
            change.field == key and change.value is None for change in plan.changes
        ):
            continue
        fields[key] = value
        task.sources[key] = {
            "value": value,
            "evidence": message,
            "source": "user_numeric_comparator",
        }
    if plan.recommendation_requested is not False:
        rating_filters, _, _ = rating_requirements(message)
        for key, value in rating_filters.items():
            fields[key] = value
            task.sources[key] = {"value": str(value), "evidence": message, "source": "user"}
    if (
        scope == "clothing"
        and plan.recommendation_requested is not False
        and plan.intent in {"search", "refine", "new_task", "switch_task"}
        and not re.search(r"\b(?:lining|shell|trim|blend)\b", message, re.I)
    ):
        fabrics = [
            match.group()
            for match in re.finditer(PURE_FABRIC, message, re.I)
            if not negated(match.group(), message)
        ]
        if len(fabrics) == 1:
            value = re.sub(r"\s+", " ", fabrics[0].lower()).replace(" %", "%")
            fields["attributes"]["material"] = value
            task.needs = [
                item for item in task.needs if not re.search(PURE_FABRIC, item.value, re.I)
            ]
            task.need = "; ".join(item.value for item in task.needs)
            if not task.need:
                task.sources.pop("need", None)
            task.sources["attribute.material"] = {
                "value": value,
                "evidence": fabrics[0],
                "source": "explicit_composition",
            }
    free_from = re.findall(rf"\b{MATERIAL_FREE_TERM}\b", message, re.I)
    if (
        len(free_from) == 1
        and plan.recommendation_requested is not False
        and not negated(free_from[0], message)
        and not any(change.field == "attribute.material_type_free" for change in plan.changes)
    ):
        literal = free_from[0]
        fields["attributes"]["material_type_free"] = literal
        task.sources["attribute.material_type_free"] = {
            "value": literal,
            "evidence": literal,
            "source": "user",
        }
    if (
        plan.recommendation_requested is not False
        and re.search(r"fragrance[ -]free", normalized(message))
        and not any(
            change.field == "attribute.fragrance_free" and change.value is None
            for change in plan.changes
        )
        and not re.search(
            r"not fragrance[ -]free|don.t (?:need|require|want)|not required|remove|without (?:that|the) (?:requirement|filter)",
            normalized(message),
        )
    ):
        fields["attributes"]["fragrance_free"] = True
        task.sources["attribute.fragrance_free"] = {
            "value": True,
            "evidence": message,
            "source": "user_explicit_claim",
        }
    if (
        fields.get("family") in {"footwear", "apparel"}
        and plan.recommendation_requested is not False
    ):
        recipient = recipient_evidence(message)
        infant = re.search(
            r"\b(new[ -]?borns?|just born|infants?|bab(?:y|ies))\b(?! (?:blue|pink|shower|doll))",
            message,
            re.I,
        )
        if infant and not negated(infant[0], message) and not recipient:
            age = "newborn" if "born" in infant[0].lower() else "baby"
            fields["audience"] = age
            fields["attributes"].pop("department", None)
            task.sources.pop("attribute.department", None)
            task.recipient = age
            task.sources["recipient"] = {"value": age, "evidence": infant[0]}
        if recipient:
            if fields.get("audience") in {"newborn", "baby"} or recipient[1] in {"boys", "girls"}:
                fields.pop("audience", None)
            literal, department = recipient
            only = re.search(r"\b(?:only|just|exclusively)\b", message, re.I)
            task.recipient = literal
            task.sources["recipient"] = {"value": literal, "evidence": literal, "source": "user"}
            if department and not any(
                c.field == "attribute.department" and c.value is None for c in plan.changes
            ):
                fields["attributes"]["department"] = department
                if only:
                    fields["department_exclusive"] = True
                elif task.filters.attributes.get("department") != department:
                    fields["department_exclusive"] = None
                task.sources["attribute.department"] = {
                    "value": department,
                    "evidence": literal,
                    "source": "explicit_recipient_mapping",
                }
    if plan.recommendation_requested is not False and plan.intent in {
        "search",
        "refine",
        "new_task",
    }:
        if scope == "fashion" and not any(c.field == "recipient" for c in plan.changes):
            people = list(KIN.finditer(message))
            if (
                len(people) == 1
                and not re.search(
                    r"\b(?:not|except|instead of|no longer|remove|forget|rather than|isn't)\b",
                    message,
                    re.I,
                )
                and re.search(r"\b(?:for|gift|present)\b", message, re.I)
            ):
                task.recipient = people[0][0]
                task.sources["recipient"] = {
                    "value": task.recipient,
                    "evidence": task.recipient,
                    "source": "user",
                }
        if scope == "footwear" and not re.search(
            r"\b(?:remove|forget|clear|except|avoid|without|not|no longer|rather than|don't|do not|any size)\b",
            message,
            re.I,
        ):
            sizes = list(SIZE.finditer(message))
            if len(sizes) > 1 or (sizes and re.search(r"\d\s*(?:or|and|[-/])\s*\d", message, re.I)):
                raise PreferenceConflict(
                    "Which single shoe size and sizing system should I use first?"
                )
            if (
                sizes
                and not negated(sizes[0][0], message)
                and not re.search(r"\b(?:no|exclude)\s+(?:size\s+)?(?:us|uk|eu)\b", message, re.I)
            ):
                value = size_value(sizes[0])
                fields["attributes"]["size"] = value
                task.sources["attribute.size"] = {
                    "value": value,
                    "evidence": sizes[0][0],
                    "source": "user",
                }
    if "department" not in fields["attributes"]:
        fields["department_exclusive"] = None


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
            _apply_attribute_preference(fields, change, message, quote, size_evidence)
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


def concern_covered(value, existing):
    value, existing = normalized(value), normalized(existing)
    if value == existing or value in existing:
        return True
    fillers = {
        "i",
        "a",
        "an",
        "the",
        "need",
        "want",
        "product",
        "prduct",
        "something",
        "that",
        "is",
        "for",
        "please",
    }
    return existing in value and not (set(value.split()) - set(existing.split()) - fillers)


def vague_preference(message):
    """Detect an unclear preference, never translate it into a catalog claim."""
    words = re.findall(r"[a-z]+", normalized(message))
    chemical = any(
        SequenceMatcher(None, word, "chemical").ratio() >= 0.8 for word in words if len(word) >= 6
    )
    return chemical or bool(
        re.search(
            r"\b(?:gentler|less harsh|not too strong|more natural|clean beauty)\b",
            normalized(message),
        )
    )


def preserve_literal_preferences(plan, message, *, storefront_id=None):
    scope = plan.requested_storefront or storefront_id
    for change in plan.changes:
        if (
            change.field == "query"
            and isinstance(change.value, str)
            and evidence_ok(change.evidence, message)
            and not evidence_ok(change.value, change.evidence)
        ):
            candidates = [
                change.evidence,
                *(item[3] for item in product_mentions(change.evidence)),
                *(match.group() for match in re.finditer(r"\b[\w'-]+\b", change.evidence)),
            ]
            for literal in candidates:
                if normalized(normalize_search(change.value, storefront_id=scope)) == normalized(
                    normalize_search(literal, storefront_id=scope)
                ):
                    change.value = literal
                    break
        if change.field == "recipient" and isinstance(change.value, str):
            literal = recipient_evidence(change.evidence)
            proposed = recipient_evidence(change.value)
            if literal and proposed and literal[1] == proposed[1]:
                change.value = literal[0]
        if (
            evidence_ok(change.evidence, message)
            and vague_preference(change.evidence)
            and (change.field.startswith("attribute.") or change.field == "query")
            and change.value is not None
            and (
                not isinstance(change.value, str) or not evidence_ok(change.value, change.evidence)
            )
        ):
            change.field, change.value = "need", change.evidence
        if (
            change.field == "need"
            and isinstance(change.value, str)
            and evidence_ok(change.evidence, message)
            and not evidence_ok(change.value, change.evidence)
            and not matching_families(change.evidence)
        ):
            # Store what was actually said. A rewritten model value is never evidence.
            change.value = change.evidence
    if (
        plan.intent in {"search", "refine", "new_task"}
        and plan.recommendation_requested is not False
        and (
            set(matching_families(message)) & {"apparel", "footwear"}
            or semantic_product_family(plan, message, storefront_id=scope)
            in {"apparel", "footwear"}
        )
    ):
        for match in re.finditer(
            r"\b(?:winter|summer|spring|autumn|fall|monsoon)\b", message, re.I
        ):
            if not negated(match.group(), message) and not any(
                c.field == "need"
                and isinstance(c.value, str)
                and evidence_ok(match.group(), c.value)
                for c in plan.changes
            ):
                plan.changes.append(
                    Change(field="need", value=match.group(), evidence=match.group())
                )
    if (
        len(message) <= 500
        and vague_preference(message)
        and not any(change.field == "need" and change.value is None for change in plan.changes)
    ):
        if not any(
            change.field == "need"
            and isinstance(change.value, str)
            and vague_preference(change.value)
            for change in plan.changes
        ):
            plan.changes.append(Change(field="need", value=message, evidence=message))


def preserve_unextracted_concerns(state, plan, message):
    """Retain a short literal concern statement when extraction omitted a new issue."""
    if len(message) > 500 or len(message.encode("utf-8")) > 1000 or matching_families(message):
        return
    if re.search(
        r"\b(?:not|no|without|remove|forget|ignore|drop|clear|reset|compare|details)\b|don.t|do not",
        message,
        re.I,
    ):
        return
    if not re.search(
        r"\b(?:need|want|reduce|lighten\w*|brighten\w*|help|have|having|also)\b", message, re.I
    ):
        return
    active = state.active()
    covered = active.need if active else ""
    covered += " " + " ".join(
        change.value
        for change in plan.changes
        if change.field == "need"
        and isinstance(change.value, str)
        and evidence_ok(change.evidence, message)
        and evidence_ok(change.value, change.evidence)
    )
    mentions = list(re.finditer(SKIN_CONCERN, message, re.I))
    if mentions and any(normalized(match.group()) not in normalized(covered) for match in mentions):
        plan.changes.append(Change(field="need", value=message, evidence=message))
        plan.intent = "refine" if active else "clarify"


SKIN_CONCERN = (
    r"\b(?:face|facial|skin|complexion|pim(?:ple|ble)s?|acne|blemish(?:es)?|dark spots?)\b"
)


SKIN_PROFILE = r"\b(?:oily|dry|combination|sensitive|normal)\s+skin\b|\bskin\s+(?:is\s+)?(?:oily|dry|combination|sensitive|normal)\b"
