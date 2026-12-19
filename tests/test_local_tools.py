import sys
from types import SimpleNamespace

import pytest
from dotenv import dotenv_values
from fastapi.testclient import TestClient
from support.commerce import Search, change, harness, plan

from app.conversation_store import Store
from scripts import (
    check_concern_flow,
    check_search,
    curate_balanced_catalog,
    setup_local_frontend,
    smoke_test,
)


def test_missing_archives_preserve_current_catalog(tmp_path, monkeypatch):
    pointer = tmp_path / "current.json"
    pointer.write_text('{"run_id":"previous"}')
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "curate_balanced_catalog.py",
            "--raw-dir",
            str(tmp_path / "missing"),
            "--output-dir",
            str(tmp_path),
        ],
    )
    with pytest.raises(SystemExit) as error:
        curate_balanced_catalog.main()
    assert error.value.code == 2
    assert pointer.read_text() == '{"run_id":"previous"}'
    assert not (tmp_path / "runs").exists()


def test_frontend_login_token_scope_and_existing_bindings(tmp_path, monkeypatch):
    frontend = tmp_path / "frontend"
    gateway = frontend / "src/features/commerce/gateway.server.ts"
    gateway.parent.mkdir(parents=True)
    gateway.touch()
    database = tmp_path / "test.sqlite3"
    monkeypatch.setattr(setup_local_frontend, "ROOT", tmp_path)
    monkeypatch.setattr(
        setup_local_frontend, "Settings", lambda: SimpleNamespace(database=database)
    )
    monkeypatch.setattr(sys, "argv", ["setup_local_frontend.py", "--frontend", str(frontend)])
    setup_local_frontend.main()
    bindings = frontend / ".dev.vars"
    original = bindings.read_bytes()
    token = dotenv_values(bindings)["COMMERCE_API_TOKEN"]
    identity = Store(database).authenticate(token)
    assert identity["role"] == "user" and identity["scopes"] == "portal"
    setup_local_frontend.main()
    assert bindings.read_bytes() == original


@pytest.mark.parametrize("fail", [False, True])
def test_commerce_smoke_cleans_up_conversation(tmp_path, monkeypatch, fail):
    message = "A moisturizer under $30"
    _, app, _ = harness(
        tmp_path,
        {
            message: plan(
                "search",
                message,
                change("query", "moisturizer", "moisturizer"),
                change("max_price", "30", "under $30"),
                scope="shopping",
            )
        },
    )
    monkeypatch.setattr(sys, "argv", ["smoke_test.py"])
    with TestClient(app) as client:
        app.state.product_search = Search()
        app.state.product_search.empty = fail

        def request(method, path, body=None):
            if path == "/health":
                return {"status": "ok"}
            response = client.request(method, path, json=body)
            response.raise_for_status()
            if response.status_code != 204:
                return response.json()

        monkeypatch.setattr(smoke_test, "request", request)
        if fail:
            with pytest.raises(AssertionError):
                smoke_test.main()
        else:
            smoke_test.main()
        assert client.get("/conversations").json()["conversations"] == []


def test_grouped_checks_preserve_individual_cases(monkeypatch):
    calls = []
    for name in ("retrieval", "reranking", "explanations"):
        monkeypatch.setattr(check_search, "check_" + name, lambda n=name: calls.append(n))
    monkeypatch.setattr(sys, "argv", ["check_search.py"])
    check_search.main()
    assert calls == ["retrieval"]
    calls.clear()
    monkeypatch.setattr(sys, "argv", ["check_search.py", "--case", "all"])
    check_search.main()
    assert calls == ["retrieval", "reranking", "explanations"]
    calls.clear()
    monkeypatch.setattr(check_concern_flow, "run_case", lambda scenario, *_: calls.append(scenario))
    check_concern_flow.main()
    assert calls == [check_concern_flow.check_concerns, check_concern_flow.check_intent]
