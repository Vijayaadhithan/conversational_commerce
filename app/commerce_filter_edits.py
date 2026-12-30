"""Apply evidenced edits to literal shopping filters."""

import re

from app.clothing_sizes import WAIST_BY_INSEAM, WAIST_SIZE, waist_size
from app.commerce_brief import KIN, SIZE, size_value
from app.commerce_errors import IntentError, PreferenceConflict
from app.commerce_models import Concern
from app.commerce_ratings import rating_requirements
from app.commerce_recipients import recipient_evidence
from app.commerce_taxonomy import FAMILIES
from app.commerce_text import (
    CLOTHING_COLOR,
    FOREIGN_CURRENCY,
    MATERIAL_FREE_TERM,
    PURE_FABRIC,
    budget_overrides,
    budget_text,
    evidence_ok,
    matching_families,
    negated,
    normalized,
    product_mentions,
)

_QUERY_MATERIAL = re.compile(
    rf"(?<!\w)(?:{PURE_FABRIC}|(?:cotton|linen|wool|silk|polyester|denim)(?:\s+made)?)(?!\w)",
    re.I,
)
_QUERY_COLOR = re.compile(rf"(?<!\w)(?:{CLOTHING_COLOR})(?!\w)", re.I)


def strip_obsolete_query_modifier(task, field, previous, new_value, message):
    """Remove an outdated color or fabric from task.query so SQL goal gates don't contradict filters."""
    if field not in {"color", "material"} or not task.query:
        return
    current = normalized(new_value) if isinstance(new_value, str) else None
    stripped = task.query
    if isinstance(previous, str) and normalized(previous) != current:
        stripped = re.sub(
            r"(?<!\w)" + re.escape(previous) + r"(?:\s+made)?(?!\w)", "", stripped, flags=re.I
        )
    pattern = _QUERY_COLOR if field == "color" else _QUERY_MATERIAL
    for match in list(pattern.finditer(stripped)):
        token = match.group()
        if current is None or (
            normalized(token) != current
            and (
                field != "material"
                or normalized(token).removeprefix("100% ") != current.removeprefix("100% ")
            )
        ):
            stripped = re.sub(
                r"(?<!\w)" + re.escape(token) + r"(?!\w)", "", stripped, count=1, flags=re.I
            )
    stripped = " ".join(stripped.split())
    if stripped != task.query and product_mentions(stripped):
        task.query = stripped
        task.sources["query"] = {
            "source": "preference_edit",
            "value": stripped,
            "evidence": message,
        }


def strip_rating_modifier(task, message):
    """A planner can include a rating in the product name as well as the filter."""
    if not task.query:
        return
    stripped = task.query
    ratings, quotes, _ = rating_requirements(stripped)
    if "min_rating" in ratings:
        # The minimum's evidence comes first. Keep counts and unrelated numbers.
        stripped = re.sub(
            r"\b(?:with\s+)?(?:at least\s+)?" + re.escape(quotes[0]), "", stripped, flags=re.I
        )
    stripped = re.sub(r"\b(?:top|highest|best)[ -]rated\b", "", stripped, flags=re.I)
    stripped = " ".join(stripped.split())
    if stripped != task.query and product_mentions(stripped):
        task.query = stripped
        task.sources["query"] = {
            "source": "preference_edit",
            "value": stripped,
            "evidence": message,
        }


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
    if (
        plan.recommendation_requested is not False
        and not re.search(FOREIGN_CURRENCY, message, re.I)
        and not any(change.field == "max_price" and change.value is None for change in plan.changes)
    ):
        clean_budget = budget_text(message)
        for zero_bound in re.finditer(
            r"\b(?:under|below|less than)\s*\$?\s*0(?:\.00?)?(?!\d|\.\d|,\d)", clean_budget
        ):
            if not re.search(
                r"\b(?:not|never|don['’]?t|do not|no longer)\s+$",
                clean_budget[: zero_bound.start()],
            ):
                raise PreferenceConflict("What positive price limit should I use?")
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
            previous = fields["attributes"].get("material")
            fields["attributes"]["material"] = value
            strip_obsolete_query_modifier(task, "material", previous, value, message)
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
            r"not fragrance[ -]free|don.t (?:need|require|want|care|mind)"
            r"|do not (?:need|require|want|care|mind)"
            r"|doesn.t (?:need|have|matter)|does not (?:need|have|matter)"
            r"|no need|not required|remove|without (?:that|the) (?:requirement|filter)"
            r"|fragrance[ -]free or (?:scented|not|with fragrance)"
            r"|either fragrance[ -]free|with or without fragrance",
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
            fields["attributes"].pop("age_range", None)
            task.sources.pop("attribute.age_range", None)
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
            ambiguous_size = bool(
                re.search(
                    r"\b(?:(?:us|uk|eu)\s+(?:size\s+)?\d{1,3}(?:\.\d{1,2})?\s*(?:or|and|[-/])\s*\d"
                    r"|\d{1,3}(?:\.\d{1,2})?\s*(?:or|and|[-/])\s*\d{1,3}(?:\.\d{1,2})?\s+(?:us|uk|eu)\b)",
                    message,
                    re.I,
                )
            )
            if len(sizes) > 1 or ambiguous_size:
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
