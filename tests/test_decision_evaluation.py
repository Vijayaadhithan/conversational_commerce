"""The benchmark must actually reach review and never score a failed call as a rejection."""

import asyncio
import json
from types import SimpleNamespace

import httpx
import pytest

from app.commerce_answer import REVIEW_QUESTIONS
from app.config import Settings
from scripts.evaluate_decisions import PAIRS, judge, summarize


def evaluate(pair, valid, score):
    def respond(request):
        body = json.loads(request.content)
        payload = json.loads(body["input"])
        assert set(payload) == {"latest_message", "facts", "candidate"}
        assert payload["candidate"]["sentences"][0]["text"] == pair[3 if valid else 4]
        assert payload["facts"]["state"]["filters"]["max_price"] is not None
        if score is None:
            return httpx.Response(503)
        return httpx.Response(
            200,
            json={
                "answers": {key: {"type": "noul", "noul": score} for key in REVIEW_QUESTIONS},
                "usage": {"total_input_tokens": 31, "total_output_tokens": 0},
            },
        )

    async def run():
        async with httpx.AsyncClient(
            base_url="https://example.invalid/", transport=httpx.MockTransport(respond)
        ) as client:
            return await judge(
                SimpleNamespace(commerce_google=client), Settings(), pair, valid, True
            )

    return asyncio.run(run())


@pytest.mark.parametrize("pair", PAIRS, ids=[pair[0] for pair in PAIRS])
def test_fixed_writers_reach_review(pair):
    for good in (True, False):
        row = evaluate(pair, good, 0.8 if good else 0.79)
        assert row["error"] is None and row["accepted"] is good
        assert row["inputs"] == 31 and row["outputs"] == 0


@pytest.mark.parametrize("score", [None, True, 1.01, -0.01, "0.81"])
def test_unavailable_or_invalid_review_is_unscored(score):
    row = evaluate(PAIRS[0], False, score)
    assert row["accepted"] is None
    assert row["error"] == ("review_request" if score is None else "review_schema")


def test_summary_separates_false_approvals_and_missing_usage():
    rows = [evaluate(PAIRS[0], good, 0.9) for good in (True, False)]
    rows[0].update(seconds=0.5, inputs=None)
    rows[1].update(seconds=0.7)
    assert summarize(rows) == {
        "total": 2,
        "correct": 1,
        "false_approvals": 1,
        "false_rejections": 0,
        "median_seconds": 0.6,
        "p95_seconds": 0.7,
        "reported_tokens": {"inputs": None, "outputs": 0},
    }
