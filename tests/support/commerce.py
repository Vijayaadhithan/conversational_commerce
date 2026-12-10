"""Shopping API harness, planner stubs and streamed response helpers."""

import json
from dataclasses import replace
from decimal import Decimal
from types import SimpleNamespace

import httpx

from app.catalog import CatalogError
from app.commerce import handle_turn
from app.commerce_models import IntentPlan
from app.main import Settings, create_app
from support.catalog import product


def change(field, value, evidence):
    return dict(field=field, value=value, evidence=evidence)


def plan(intent, message, *changes, **extra):
    return dict(intent=intent, evidence=message[:500], changes=list(changes), **extra)


class Search:
    def __init__(self):
        self.calls = []
        self.fail = False
        self.empty = False

    def search(self, request):
        self.calls.append(request.model_copy(deep=True))
        if self.fail:
            raise CatalogError("Injected search failure")
        rows = []
        for i in range(1, 31):
            row = product(f"B{i:09d}", str(Decimal(4 + i)))
            row["title"] = f"Moisturizer for dry skin {i}"
            row["brand"] = {
                "value": "Acme" if i % 2 else "Other",
                "field": "/details/Brand",
                "status": "listing_claim",
            }
            row["listing_evidence"] = [
                {"field": "/title", "text": row["title"], "status": "listing_excerpt"}
            ]
            filters = request.filters
            if row["product_id"] in filters.exclude_product_ids:
                continue
            if row["brand"]["value"] in filters.exclude_brands:
                continue
            if filters.brand and filters.brand != row["brand"]["value"]:
                continue
            if (
                filters.max_price is not None
                and Decimal(row["price"]["amount"]) > filters.max_price
            ):
                continue
            if (
                filters.min_price is not None
                and Decimal(row["price"]["amount"]) < filters.min_price
            ):
                continue
            if filters.attributes or self.empty:
                continue
            rows.append(row)
        return dict(
            results=rows[: request.limit],
            build_id="fixture-build",
            run_id="fixture-run",
            filters_applied=request.filters.model_dump(mode="json"),
            price_context="historical USD",
        )


def harness(tmp_path, plans):
    calls = []

    def handler(request):
        body = json.loads(request.content)
        calls.append(body)
        assert body["format"]["title"] == "IntentPlan"
        assert body["options"]["temperature"] == 0
        context = json.loads(body["messages"][-1]["content"])
        answer = plans[context["latest_message"]]
        if isinstance(answer, list):
            answer = answer.pop(0)
        if isinstance(answer, Exception):
            raise answer
        content = answer if isinstance(answer, str) else json.dumps(answer)
        return httpx.Response(
            200, json={"done": True, "done_reason": "stop", "message": {"content": content}}
        )

    config = replace(Settings(), database=str(tmp_path / "commerce.sqlite3"))
    app = create_app(config, httpx.MockTransport(handler))
    return config, app, calls


def new(client):
    result = client.post("/conversations", json={"mode": "commerce"})
    assert result.status_code == 201
    return result.json()["id"]


def send(client, session, message):
    return client.post(f"/conversations/{session}/messages", json={"message": message})


def commerce(client, session, message):
    result = send(client, session, message)
    assert result.status_code == 200, result.text
    return result.json()["commerce"]


def seeded():
    search = Search()
    state, _ = handle_turn(
        {}, IntentPlan(intent="search", evidence="moisturizer"), "moisturizer", search.search
    )
    return state, search


APPROVED = {"supported": True, "answers_request": True, "preserves_action": True}


def sentence(text, *ids):
    return {"sentences": [{"text": text, "evidence_ids": list(ids)}]}


def fake_chat(responses, **settings):
    calls = []

    async def request(method, path, **kwargs):
        calls.append(kwargs["json"])
        value = responses[len(calls) - 1]
        if isinstance(value, Exception):
            raise value
        return {
            "done": True,
            "done_reason": "stop",
            "message": {"content": json.dumps(value)},
            "prompt_eval_count": 10,
            "eval_count": 5,
        }

    return SimpleNamespace(settings=replace(Settings(), **settings), model_request=request), calls


def frames(text):
    return [
        (part.splitlines()[0][7:], json.loads(part.splitlines()[1][6:]))
        for part in text.strip().split("\n\n")
        if part.startswith("event:")
    ]
