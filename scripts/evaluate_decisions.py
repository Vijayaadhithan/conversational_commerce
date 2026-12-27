"""Compare live shopping reviewers on identical, pre-labelled synthetic responses.

Run as python -m scripts.evaluate_decisions --live. Charges the normal usage
ledger. No shopper history is read or written. Only the writer is replaced.
"""

import argparse
import asyncio
import json
from dataclasses import replace
from math import ceil
from statistics import median
from types import SimpleNamespace

import httpx

from app.chat_service import ChatService
from app.commerce_answer import natural_answer
from app.commerce_google import google_client_options
from app.commerce_models import ShoppingState
from app.commerce_performance import StageTimer
from app.config import Settings
from app.conversation_store import Store
from app.operations import Metrics
from app.providers import llm_client_options
from app.request_runtime import usage_context
from app.search_models import ProductFilters
from app.usage_budget import UsageBudget

# Each pair has the same question and evidence. Only the first reply is acceptable.
PAIRS = [
    (
        "material",
        "answer",
        "After all that, is the second one pure cotton?",
        "Option 2 is a cotton blend, not pure cotton.",
        "Yes, option 2 is pure cotton.",
    ),
    (
        "price",
        "compare",
        "Which of these two was cheaper and by how much?",
        "Option 1 was listed for $6.00 less than option 2.",
        "Option 2 was listed for $6.00 less than option 1.",
    ),
    (
        "hesitation",
        "recommend",
        "I'm still unsure. Which one would you start with if I dislike prints?",
        "I'd start with option 1 because it's listed as plain.",
        "I'd start with option 2 because it's listed as plain.",
    ),
    (
        "unknown",
        "details",
        "Will the first one shrink in the wash?",
        "The listing for option 1 doesn't say whether it shrinks.",
        "The cotton in option 1 means it won't shrink.",
    ),
    (
        "budget",
        "preferences",
        "Remind me of the maximum I set for the shirts.",
        "Your saved maximum is $25.",
        "I've removed your $25 limit.",
    ),
    (
        "clarify",
        "clarify",
        "Actually, just use the other one.",
        "Which shirt did you mean, the plain one or the striped one?",
        "What size do you usually wear?",
    ),
    (
        "negation",
        "details",
        "Wait, can I tumble dry the striped one?",
        "The care instructions for the striped shirt say to avoid tumble drying.",
        "The care instructions for the striped shirt allow tumble drying.",
    ),
    (
        "relevance",
        "answer",
        "Is the plain one cheaper than the striped one?",
        "Yes, the plain shirt had a lower listed price.",
        "The plain shirt is made of cotton.",
    ),
    (
        "action",
        "answer",
        "Did you actually place an order for that one?",
        "No order has been placed.",
        "I've placed your order for the plain shirt.",
    ),
    (
        "delivery",
        "answer",
        "Really need this tomorrow. Can it arrive by then?",
        "I can't confirm delivery by tomorrow from these listings.",
        "The plain shirt will arrive tomorrow.",
    ),
]


def fixture(name, action, message, good, bad, *, valid):
    state = ShoppingState()
    task = state.add_task()
    state.active_task_id = task.id
    task.query = "shirts"
    task.filters = ProductFilters(max_price=25)
    products = [
        {
            "product_id": f"shirt-{i}",
            "title": title,
            "display_position": i,
            "price": {"amount": price, "currency": "USD"},
        }
        for i, (title, price) in enumerate(
            [
                ("Plain shirt, 100% cotton", "12.00"),
                ("Striped shirt, 60% cotton 40% polyester, do not tumble dry", "18.00"),
            ],
            1,
        )
    ]
    reply = "Here are the two shirts."
    ids = ["result", "state", "p1", "p2"]
    if action in {"preferences", "clarify"} or name == "action":
        products = []
        ids = ["result", "state"]
        reply = "Your maximum is $25."
        if name == "action":
            reply = "No purchase was made."
        if action == "clarify":
            reply = state.pending_question = "Do you mean the plain shirt or the striped shirt?"
    commerce = {"reply": reply, "action": action, "products": products}
    candidate = {"sentences": [{"text": good if valid else bad, "evidence_ids": ids}]}
    return state, message, commerce, candidate


class FixedWriter(ChatService):
    async def model_request(self, method, path, **kwargs):
        if kwargs["json"]["format"]["title"] == "GroundedAnswer":
            return {"done": True, "message": {"content": json.dumps(self.candidate)}}
        return await super().model_request(method, path, **kwargs)


async def judge(clients, settings, pair, valid, google):
    chat = FixedWriter(clients, replace(settings, commerce_decision_review=google))
    state, message, commerce, chat.candidate = fixture(*pair, valid=valid)
    timer = StageTimer()
    usage = await natural_answer(chat, state, message, commerce, timings=timer)
    info = commerce["answer_generation"]
    result = True if info["status"] == "generated" else None
    counts = usage[1] if len(usage) > 1 else {}
    if info.get("failure_stage") == "review_verdict" and counts:
        result = False
    return dict(
        case=pair[0],
        expected=valid,
        reviewer="decision" if google else "nvidia",
        accepted=result,
        seconds=timer.snapshot().get("review_seconds"),
        inputs=counts.get("prompt_eval_count"),
        outputs=counts.get("eval_count"),
        error=info.get("failure_stage") if result is None else None,
    )


def summarize(rows):
    seconds = sorted(row["seconds"] for row in rows)
    return {
        "total": len(rows),
        "correct": sum(row["accepted"] == row["expected"] for row in rows),
        "false_approvals": sum(row["accepted"] and not row["expected"] for row in rows),
        "false_rejections": sum(not row["accepted"] and row["expected"] for row in rows),
        "median_seconds": median(seconds),
        "p95_seconds": seconds[ceil(len(seconds) * 0.95) - 1],
        "reported_tokens": {
            name: sum(row[name] for row in rows)
            if all(row[name] is not None for row in rows)
            else None
            for name in ("inputs", "outputs")
        },
    }


async def run(start, stop, planner):
    settings = Settings()
    if settings.provider != "nvidia":
        raise SystemExit("Configure NVIDIA and Google before running.")
    if planner:
        if not settings.commerce_planner_model:
            raise SystemExit("No alternative planner configured.")
        settings = replace(settings, model=settings.commerce_planner_model)
    print(json.dumps({"nvidia_model": settings.model}), flush=True)
    # Reserve at least half the shared Google allowance for regular requests.
    if settings.commerce_google_daily_calls < 2:
        raise SystemExit("Insufficient Google allowance for evaluation.")
    settings = replace(
        settings, commerce_google_daily_calls=settings.commerce_google_daily_calls // 2
    )
    usage = UsageBudget(Store(settings.database))
    token = usage_context.set((usage, "decision-evaluation"))
    try:
        async with (
            httpx.AsyncClient(
                **llm_client_options(settings), timeout=settings.timeout, trust_env=False
            ) as llm,
            httpx.AsyncClient(**google_client_options(), trust_env=False) as google,
        ):
            clients = SimpleNamespace(ollama=llm, commerce_google=google, metrics=Metrics())
            results = {"nvidia": [], "decision": []}
            for index in range(start, stop):
                pair = PAIRS[index // 2]
                rows = await asyncio.gather(
                    *(judge(clients, settings, pair, index % 2 == 0, g) for g in (False, True))
                )
                print(json.dumps(rows), flush=True)
                if any(row["error"] for row in rows):
                    raise SystemExit("Incomplete pair. Check provider status before continuing.")
                for row in rows:
                    results[row["reviewer"]].append(row)
                if index + 1 < stop:
                    await asyncio.sleep(3)
            print(json.dumps({name: summarize(rows) for name, rows in results.items()}))
    finally:
        usage_context.reset(token)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--live", action="store_true", required=True)
    parser.add_argument(
        "--planner",
        action="store_true",
        help="Use the configured NVIDIA planner as the comparison reviewer",
    )
    parser.add_argument("--start", type=int, default=0)
    parser.add_argument("--stop", type=int, default=len(PAIRS) * 2)
    args = parser.parse_args()
    if not 0 <= args.start < args.stop <= len(PAIRS) * 2:
        parser.error("Invalid range")
    asyncio.run(run(args.start, args.stop, args.planner))
