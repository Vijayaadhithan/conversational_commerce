import json
from dataclasses import replace
from uuid import uuid4

import httpx
import pytest
from fastapi import HTTPException
from fastapi.testclient import TestClient

from app.main import Settings, Store, create_app
from app.merchant_catalog import import_feed, snapshot
from app.operations import OperationsSettings


@pytest.fixture
def feed(tmp_path):
    source = tmp_path / "merchant.jsonl"
    dest = tmp_path / "catalog.sqlite3"

    def publish(rows):
        source.write_text("".join(json.dumps(r) + "\n" for r in rows))
        return import_feed(source, dest, "shop")

    rows = [
        {
            "product_id": product,
            "sku": str(i),
            "title": "Oxford Shirt",
            "category": "clothing",
            "price": price,
            "quantity": qty,
            "size": size,
            "currency": "USD",
            "color": color,
        }
        for i, (product, price, qty, size, color) in enumerate(
            [
                ("a", "12.50", 2, "S", "Black"),
                ("a", "13.00", 3, "M", "White"),
                ("a", "12.50", 0, "M", "Black"),
                ("b", "15.00", 2, "M", "Black"),
                ("c", "20.00", 3, "M", "Black"),
            ]
        )
    ]
    publish(rows)
    return dest, rows, publish


def test_atomic_feed(feed):
    dest, rows, publish = feed
    for bad in [
        [],
        [rows[0], rows[0]],
        [dict(rows[0], price="nan")],
        [dict(rows[0], quantity=-1)],
        [dict(rows[0], currency="EUR")],
    ]:
        with pytest.raises(ValueError):
            publish(bad)
    with snapshot(dest, "shop") as (db, _):
        assert db.execute("SELECT count(*) FROM variants").fetchone()[0] == 5
    with pytest.raises(HTTPException), snapshot(dest, "other"):
        pass


@pytest.fixture
def bridge(monkeypatch, feed, tmp_path):
    db = tmp_path / "conversations.sqlite3"
    store = Store(db)
    token = store.issue_token("merchant", scopes="merchant")[1]
    blocked = store.issue_token("tester", scopes="shopping")[1]
    secret = tmp_path / "token"
    secret.write_text(uuid4().hex)
    for key, value in {
        "MERCHANT_ID": "shop",
        "MERCHANT_CATALOG_PATH": str(feed[0]),
        "MERCHANT_CART_TOKEN_FILE": str(secret),
        "MERCHANT_CART_URL": "https://shop.example/cart",
    }.items():
        monkeypatch.setenv(key, value)
    calls = []
    simulate = {}

    def upstream(request):
        assert request.headers["authorization"] == "Bearer " + secret.read_text()
        assert request.url == httpx.URL("https://shop.example/cart")
        calls.append(request.headers["idempotency-key"])
        payload = json.loads(request.content)
        if simulate.get("timeout"):
            raise httpx.ReadTimeout("timeout", request=request)
        if simulate.get("changed"):
            payload["lines"][0]["quantity"] += 1
        return httpx.Response(
            simulate.get("status", 201),
            json={
                "cart_id": "x",
                "checkout_url": simulate.get("url", "https://shop.example/checkout/x"),
                "accepted": payload,
            },
        )

    config = replace(Settings(), database=str(db))
    app = create_app(
        config, httpx.MockTransport(upstream), operations=OperationsSettings(monitor_interval=0)
    )
    with TestClient(app, headers={"Authorization": "Bearer " + token}) as c:
        yield c, calls, simulate, blocked


def quote(client):
    result = client.post(
        "/merchant/search",
        json={"criteria": {"query": "show me black shirts under $20", "size": "M"}},
    )
    assert result.status_code == 200, result.text
    match = result.json()
    assert [row["sku"] for row in match["products"]] == ["3"]
    return {
        "revision": match["revision"],
        "currency": "USD",
        "lines": [{"sku": "3", "quantity": 1, "unit_price": "15.00"}],
    }


def test_signed_search_and_cart_replay(bridge, feed):
    c, calls, _, blocked = bridge
    body = {"criteria": {"query": "shirts"}, "cheaper_than_sku": "3"}
    assert (
        c.post(
            "/merchant/search", json=body, headers={"Authorization": "Bearer " + blocked}
        ).status_code
        == 403
    )
    assert [row["sku"] for row in c.post("/merchant/search", json=body).json()["products"]] == ["0"]
    cart = quote(c)
    assert c.post("/merchant/cart", json=cart).status_code == 422
    headers = {"Idempotency-Key": str(uuid4())}
    first = c.post("/merchant/cart", headers=headers, json=cart)
    assert first.status_code == 200 and first.json()["cart_id"] == "x"
    _, rows, publish = feed
    publish(rows[:3])
    replay = c.post("/merchant/cart", headers=headers, json=cart)
    assert first.json() == replay.json() and replay.headers["Idempotency-Replayed"] == "true"
    assert (
        c.post("/merchant/cart", headers={"Idempotency-Key": str(uuid4())}, json=cart).status_code
        == 409
    )
    cart["lines"][0]["quantity"] = 2
    assert c.post("/merchant/cart", headers=headers, json=cart).status_code == 409
    assert len(calls) == 1


def test_refused_and_ambiguous_carts(bridge):
    c, calls, simulate, _ = bridge
    cart = quote(c)
    headers = {"Idempotency-Key": str(uuid4())}
    for patch in [{"sku": "none"}, {"unit_price": "1.00"}, {"quantity": 3}]:
        assert (
            c.post(
                "/merchant/cart",
                json={**cart, "lines": [{**cart["lines"][0], **patch}]},
                headers=headers,
            ).status_code
            == 409
        )
    assert not calls
    for case, code in [
        ({"status": 409}, 409),
        ({"timeout": True}, 502),
        ({"url": "https://other.example/path"}, 502),
        ({"changed": True}, 502),
        ({}, 200),
    ]:
        simulate.clear()
        simulate.update(case)
        assert c.post("/merchant/cart", json=cart, headers=headers).status_code == code
    assert len(set(calls)) == 1
