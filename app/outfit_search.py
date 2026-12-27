"""Search for a consistent, affordable combination within the available storefronts."""

import re
from decimal import Decimal

from app.commerce_feedback import rejected_ids
from app.commerce_models import shopping_state_for
from app.commerce_text import product_keys
from app.outfit_selection import (
    STYLE,
    choose,
    department,
    matching_tasks,
    viable,
    work_detail,
    work_options,
)
from app.portal_shop import price_in_usd
from app.request_runtime import check_deadline
from app.search_models import MAX_EXCLUDED_PRODUCTS, ProductFilters, ProductSearchRequest
from app.storefronts import category_allowed


def build_outfit(
    search, record, spec, sections, families, previous, swap, finish, reload_selection
):
    names = spec["names"]
    cap = Decimal(spec["budget"]) - (Decimal("0.01") if spec["strict"] else Decimal(0))
    if cap <= 0:
        return finish("What positive total budget would you like me to use?")
    state = shopping_state_for(record)
    pinned = {}
    swap_index = None
    if swap:
        targets = [
            i for i, name in enumerate(names) if product_keys(name) & product_keys(swap["item"])
        ]
        if len(targets) != 1 or not previous.get("ids"):
            return finish(
                "Which item in the combination should I replace?", action="clarify", outfit=previous
            )
        swap_index = targets[0]
        keep = swap["keep"]
        if keep and keep not in {"the rest", "rest", "everything else", "everything else the same"}:
            parts = re.split(r",? and |, *", keep)
            unchanged = {name for i, name in enumerate(names) if i != swap_index}
            if any(p.removeprefix("the ") not in unchanged for p in parts):
                return finish(
                    "Which pieces should stay the same?", action="clarify", outfit=previous
                )
        spec["colors"] = {**spec.get("colors", {}), names[swap_index]: swap["color"]}
        fresh = reload_selection()
        for i, pid in enumerate(previous["ids"]):
            if i == swap_index:
                continue
            if (
                pid not in fresh
                or fresh[pid][0] != sections[i]
                or not viable(fresh[pid][1])
                or price_in_usd(fresh[pid][1]) != Decimal(previous["prices"][i])
            ):
                return finish(
                    "One of the pieces has changed. Shall we review the combination again?",
                    action="clarify",
                )
            pinned[i] = fresh[pid][1]
    workwear = spec["occasion"] in {"office", "interview", "work"}
    pools = []
    builds = set()
    for i, (name, family, scope) in enumerate(zip(names, families, sections, strict=True)):
        if i in pinned:
            pools.append([pinned[i]])
            continue
        matches = matching_tasks(state, name, scope)
        if len(matches) > 1 or matches and matches[0].unsupported:
            return finish(
                f"Which requirements should I use for the {name}? I don’t want to drop a saved preference.",
                action="clarify",
            )
        task = matches[0] if matches else None
        fields = task.filters.model_dump() if task else {}
        attrs = fields.get("attributes", {}).copy()
        if task:
            fields["exclude_product_ids"] = list(
                dict.fromkeys([*fields["exclude_product_ids"], *rejected_ids(task)])
            )
        if name in spec.get("colors", {}):
            attrs["color"] = spec["colors"][name]
        if swap_index == i:
            fields["exclude_product_ids"] = list(
                dict.fromkeys([*fields.get("exclude_product_ids", []), previous["ids"][i]])
            )
        if spec["department"] and attrs.get("department", spec["department"]) != spec["department"]:
            return finish(
                f"Your saved {name} search uses a different department. Which should I use?",
                action="clarify",
            )
        if scope in {"clothing", "footwear"} and spec["department"]:
            attrs["department"] = spec["department"]
        elif (
            scope in {"clothing", "footwear"}
            and not (task and task.recipient)
            and record["defaults"].get("department")
        ):
            attrs.setdefault("department", record["defaults"]["department"])
        if (
            not spec["department"]
            and not (task and task.recipient)
            and family == "apparel"
            and name.rstrip("s") == "shirt"
            and record["defaults"].get("size")
        ):
            attrs.setdefault("size", record["defaults"]["size"])
        style = spec.get("dress_code") or STYLE.get(spec["occasion"], "")
        if workwear:
            hints = {
                "trousers": "office chinos dress pants slacks",
                "pants": "office chinos dress pants slacks",
                "shoes": "office dress shoes leather loafers",
                "shirt": "office button-down dress shirt",
            }
            style = (style + " " + hints.get(name, "")).strip()
            # Narrow the replacement search using the department of the fixed pieces.
            labels = {department(row) for row in pinned.values()} - {None, "mixed"}
            if len(labels) == 1 and scope in {"clothing", "footwear"}:
                attrs.setdefault("department", next(iter(labels)))
        query = " ".join(
            x for x in [task.query if task else name, style, task.need if task else ""] if x
        )
        limit = min(cap, fields["max_price"]) if fields.get("max_price") is not None else cap
        if swap:
            limit = min(limit, cap - sum(price_in_usd(r) for r in pinned.values()))
        if (
            limit <= 0
            or (fields.get("min_price") or 0) > limit
            or len(query.encode()) > 1000
            or len(fields.get("exclude_product_ids", [])) > MAX_EXCLUDED_PRODUCTS
        ):
            return finish(
                f"I can’t fit the saved {name} requirements into that total. Which requirement should we change?",
                action="clarify",
                outfit=previous if swap else {"spec": spec},
            )
        if workwear and scope in {"clothing", "footwear"}:
            if fields.get("audience") in {"baby", "newborn"}:
                return finish(
                    f"Should I start a separate adult search for {name}?", action="clarify"
                )
            fields["audience"] = "adult"
        fields.update(
            storefront_id=scope,
            family=family,
            max_price=limit,
            demo_in_stock=True,
            attributes=attrs,
        )
        filters = ProductFilters.model_validate(fields)
        check_deadline()
        result = search.search(
            ProductSearchRequest(
                query=query,
                product_goal=task.query if task else name,
                filters=filters,
                limit=20 if workwear else 12,
                rerank=False,
                concerns=[n.value for n in task.needs] if task else [],
            )
        )
        builds.add(result["build_id"])
        if len(builds) > 1 or (
            swap and previous.get("build_id") and previous["build_id"] != str(result["build_id"])
        ):
            return finish("The catalog changed while I was checking those items. Please try again.")
        pool = [
            row
            for row in result["results"]
            if category_allowed(row["category"], scope)
            and viable(row)
            and price_in_usd(row) <= limit
            and row["product_id"] not in filters.exclude_product_ids
        ]
        if workwear and scope in {"clothing", "footwear"}:
            pool = work_options(pool)
            if spec.get("dress_code") in {
                "smart casual",
                "business casual",
                "casual",
            } and name not in {"shoes", "pants", "trousers"}:
                pool.sort(
                    key=lambda row: not re.search(
                        r"\b(casual|chinos?|khaki|button.down|loafers?)\b", row["title"], re.I
                    )
                )
        if not pool:
            if task and not swap:
                requirements = []
                if filters.attributes.get("fragrance_free"):
                    requirements.append("with a fragrance-free claim")
                requirements.append(f"up to ${limit:.2f}")
                return finish(
                    f"I couldn’t verify a {name} "
                    + " ".join(requirements)
                    + " with all your saved filters. Which requirement should we change?",
                    action="clarify",
                    outfit={"spec": spec},
                )
            if swap:
                return finish(
                    f"I couldn’t find replacement {name} in {swap['color']} with the other pieces and budget unchanged. Would another color work?",
                    outfit=previous,
                    action="clarify",
                )
            return finish(
                f"I couldn’t verify a suitable {name} option within that total. Should we try a different item or budget?",
                outfit={"spec": spec},
            )
        pools.append(pool)
    choice = choose(pools, cap)
    return _outfit_reply(
        spec, choice, pools, cap, next(iter(builds)), previous, swap, swap_index, finish
    )


def _outfit_reply(spec, choice, pools, cap, build_id, previous, swap, swap_index, finish):
    names = spec["names"]
    workwear = spec["occasion"] in {"office", "interview", "work"}
    if not choice:
        if not swap and sum(min(price_in_usd(r) for r in pool) for pool in pools) <= cap:
            return finish(
                "I couldn’t put together a consistent set from those listings. Which department should I look in?",
                action="clarify",
                outfit={"spec": spec},
            )
        if swap:
            return finish(
                "I couldn’t match that change to the rest of the outfit. I kept your original picks. Would you like another color?",
                outfit=previous,
                action="clarify",
            )
        return finish(
            "I couldn’t fit all those items into your budget from the options I checked. Would you like to change the total or drop an item?",
            outfit={"spec": spec},
        )
    _, total, rows = choice
    picked = {
        "build_id": str(build_id),
        "spec": spec,
        "ids": [r["product_id"] for r in rows],
        "prices": [str(price_in_usd(r)) for r in rows],
        "total": f"{total:.2f}",
    }
    lines = [
        f"{name.capitalize()} · {row['title'][:105]} · ${price_in_usd(row):.2f}"
        for name, row in zip(names, rows, strict=True)
    ]
    intro = (
        "For your " + spec["occasion"] + ", I’d start here."
        if spec["occasion"]
        else "Here’s a combination within your budget."
    )
    if spec.get("dress_code"):
        intro = f"For a {spec['dress_code']} first day, I’d start here."
    if workwear:
        details = list(dict.fromkeys(detail for row in rows if (detail := work_detail(row)[1])))
        if len(details) >= 2:
            intro += f" I’d pair {details[0]} with {details[1]} for a polished look."
    if swap:
        intro = (
            f"I changed only the {names[swap_index]} to {swap['color']} and kept the other pieces."
        )
    if (
        swap
        and re.search(r"\b(?:sneakers?|trainers?)\b", rows[swap_index]["title"], re.I)
        and workwear
    ):
        intro += " These are sneakers, so check that your office allows them."
    lines.append(
        f"Total ${total:.2f} · ${Decimal(spec['budget']) - total:.2f} left before demo shipping and discounts. Prices are historical USD and availability is simulated. Check sizes and colors before checkout. Say “save this combination” or give me a new total."
    )
    return finish(intro + "\n" + "\n".join(lines), outfit=picked)
