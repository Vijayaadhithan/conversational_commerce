"""Replay the December 14 and 15 shopper journeys from input JSON against a disposable account.
Usage: python -m scripts.replay_shopper_workbooks --runs 3 < cases.json
cases.json contains "14" and "15" arrays of column A, starting at row 2 with blanks as null.
No testing credentials, transcripts or user data are imported into the deployed database.
"""

import argparse
import json
import re
import statistics
import sys
import tempfile
import time
from dataclasses import replace
from pathlib import Path

from app.config import Settings
from scripts.evaluation_client import evaluation_client


def replay(client, day, cases):
    def new(section):
        response = client.post(
            "/conversations", json={"mode": "commerce", "storefront_id": section}
        )
        response.raise_for_status()
        return response.json()["id"]

    cid = new("clothing")
    previous = []
    context = {}
    task = None
    marks = []
    issues = []
    times = []
    transfer = None
    for i, text in enumerate(cases, 2):
        if not text:
            continue
        if day == "14":
            if i == 12:
                if not previous:
                    issues.append("no reference")
                    continue
                ref = next((p for p in previous if "JOGAL" in p["title"]), previous[0])
                text = f"More like {ref['product_id']} in task {task}"
            if i == 13:
                marks = [p["product_id"] for p in previous[:2]]
                context["marked"] = marks
        if day == "15" and i == 19:
            # A copied assistant reply occupies the prompt cell. The tester clicked
            # the handoff and sent the original request in a fresh Beauty chat.
            text = transfer or cases[16]
            cid = new("beauty")
            context = {}
        start = time.perf_counter()
        res = client.post(
            f"/conversations/{cid}/messages",
            json={"message": text, **({"result_context": context} if context else {})},
        )
        elapsed = round(time.perf_counter() - start, 3)
        times.append(elapsed)
        if not res.is_success:
            issues.append([i, res.status_code])
            continue
        body = res.json()
        c = body["commerce"]
        p = c["products"]
        a = c["action"]
        titles = [r["title"] for r in p]

        def check(ok, why):
            if not ok:
                issues.append([i, why])

        def every(pattern):
            return bool(titles) and all(re.search(pattern, t, re.I) for t in titles)

        check(not c.get("validation_recovered"), "generic recovery")
        check(
            all(
                len(r.get("why_recommended", [])) == len(set(r.get("why_recommended", [])))
                for r in p
            ),
            "duplicate notes",
        )
        if day == "15":
            if i in {2, 3, 4, 5, 16, 17, 18, 20}:
                check(not p, "unexpected products")
            if i in {3, 4, 5, 20}:
                check(a == "clarify", "missing clarification")
            if i == 2:
                check(c.get("dialogue_act") == "check_in", "greeting")
            if i == 5:
                check("size" in body["reply"], "fit")
            if i == 6:
                check(bool(p), "girls collection")
            if i == 7:
                check(
                    p
                    and not any(
                        re.search(r"\b(girl|girls|kid|kids|toddler|baby|child)\b", t, re.I)
                        for t in titles
                    ),
                    "child conflicts",
                )
            if i in {8, 9, 10}:
                check(
                    every(r"\b(new[ -]?borns?|0[ -]?(to|-)?[ ]?[0-9]*[ -]?(months?|mos?|m))\b"),
                    "newborn",
                )
            if i in {9, 10, 11, 12, 13}:
                check(
                    not any(
                        re.search(
                            r"\b(mittens?|hats?|bibs?|bodysuits?|gloves?|headbands?|beanies?)\b",
                            t,
                            re.I,
                        )
                        for t in titles
                    ),
                    "mixed sock bundle",
                )
                check(
                    (bool(p) or i == 13) and all(re.search(r"\bsocks?\b", t, re.I) for t in titles),
                    "socks",
                )
            if i in {12, 13}:
                for r in p:
                    evidence = " ".join(
                        [
                            r["title"],
                            *[
                                str((r["attributes"].get(k) or {}).get("value", ""))
                                for k in ("style", "pattern")
                            ],
                        ]
                    )
                    check(
                        re.search(
                            "flower|floral|frill|ruffl" if i == 12 else "flower|floral",
                            evidence,
                            re.I,
                        ),
                        "design",
                    )
            if i in {14, 15}:
                check(
                    p
                    and not any(
                        re.search(r"\b(dress(es)?|gowns?|sundress(es)?)\b", t, re.I) for t in titles
                    ),
                    "exclusion",
                )
            if i in {16, 17, 18}:
                target = (c.get("handoff", {}).get("targets") or [{}])[0]
                check(target.get("storefront_id") == "beauty", "wrong destination")
                transfer = target.get("message")
            if i == 19:
                check(
                    not any(
                        re.search(
                            r"\b(lips?|soaps?|face wash|scrubs?|gift ?sets?|below the belt)\b",
                            t,
                            re.I,
                        )
                        for t in titles
                    ),
                    "unrelated skincare",
                )
                check(p and all(r["category"]["family"] == "skin_care" for r in p), "beauty")
            if i == 20:
                check("fragrance-free" in body["reply"], "fragrance")
        else:
            if i == 7:
                # The retail snapshot now has standalone handkerchiefs.
                check(
                    every(r"\b(handkerchiefs?|hankies)\b")
                    and not any(
                        re.search(r"\b(hem|dress|shirt|tie|blazer|suit)\b", t, re.I) for t in titles
                    ),
                    "handkerchiefs",
                )
            if i in {3, 4, 5, 8, 9, 10, 15, 16, 17, 18, 19, 20, 21, 23}:
                check(not p, "unexpected products")
            if i == 2:
                check(every(r"\bsocks?\b"), "socks")
            if i == 6:
                check(every(r"\b(long|full)[ -]?sleeve"), "sleeves")
            if i == 11:
                check(
                    every(
                        r"\b(party|evening|cocktail|formal|festive|tuxedo|prom|special occasion)\b"
                    ),
                    "occasion",
                )
            if i == 12:
                check(p and all(r["product_id"] != ref["product_id"] for r in p), "similarity")
            if i == 13:
                check(len(marks) == 2 and c.get("sales_compared") == marks, "comparison")
            if i == 14:
                check(a == "clarify" or c.get("sales_compared") == marks, "follow-up")
            if i == 16:
                check(c.get("shopping_reset"), "reset")
            if i == 21:
                check(not client.get("/portal/shop").json()["cart"], "cart")
            if i == 23:
                check(a == "handoff", "handoff")
        if a == "recommend":
            previous = p
            task = c["preferences"]["active_task_id"]
            context = {"turn_id": body["message_id"]}
            if day == "14" and i == 2:
                context["failed_images"] = [r["product_id"] for r in p]
        if c.get("shopping_reset"):
            context = {}
        print(
            json.dumps(
                dict(
                    day=day,
                    row=i,
                    action=a,
                    seconds=elapsed,
                    reply=body["reply"][:250],
                    titles=titles,
                ),
                ensure_ascii=False,
            ),
            flush=True,
        )
    print(
        json.dumps(
            dict(
                day=day,
                turns=len(times),
                median=statistics.median(times),
                maximum=max(times),
                issues=issues,
            )
        ),
        flush=True,
    )
    return issues


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--runs", type=int, choices=[1, 2, 3], default=1)
    args = parser.parse_args()
    cases = json.load(sys.stdin)
    failed = False
    for _ in range(args.runs):
        for day, items in cases.items():
            if day not in {"14", "15"} or len(items) != {"14": 22, "15": 19}[day]:
                raise ValueError("Unexpected case file")
            with tempfile.TemporaryDirectory() as d:
                settings = replace(Settings(), database=str(Path(d) / "isolated.sqlite3"))
                with evaluation_client(settings, portal_sections=["clothing", "beauty"]) as client:
                    if replay(client, day, items):
                        failed = True
    return int(failed)


if __name__ == "__main__":
    raise SystemExit(main())
