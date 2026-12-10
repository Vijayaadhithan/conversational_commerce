"""Authenticated portal test sessions and request helpers."""

from dataclasses import replace
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient

from app.main import Settings, Store, create_app
from app.operations import OperationsSettings

PASSWORD = "test-only-long-passphrase-123"


@pytest.fixture
def portal(tmp_path):
    settings = replace(Settings(), database=str(tmp_path / "portal.sqlite3"))
    store = Store(settings.database)
    _, service = store.issue_token("worker", scopes="portal")
    first = store.portal_create("bootstrap", "admin", "admin", ["beauty"], bootstrap=True)
    admin = first["user"]["id"]
    store.portal_change_password(admin, first["temporary_password"], PASSWORD)
    ops = replace(
        OperationsSettings(),
        monitor_interval=0,
        request_burst=1000,
        requests_per_minute=10000,
        model_burst=30,
    )
    with TestClient(create_app(settings, operations=ops)) as client:
        yield client, store, {"Authorization": "Bearer " + service}, admin


def sign_in(client, service, name="admin", password=PASSWORD):
    result = client.post(
        "/portal/login", headers=service, json={"username": name, "password": password}
    )
    assert result.status_code == 200, result.text
    return {"Authorization": "Bearer " + result.json()["token"]}


def make_tester(portal, name="alice", grants=None):
    client, store, service, admin = portal
    result = store.portal_create(admin, name, "user", ["beauty"] if grants is None else grants)
    uid = result["user"]["id"]
    store.portal_change_password(uid, result["temporary_password"], PASSWORD)
    return uid, sign_in(client, service, name)


def conversation(client, headers, storefront="beauty"):
    return client.post(
        "/conversations",
        headers=headers | {"Idempotency-Key": str(uuid4())},
        json={"mode": "commerce", "storefront_id": storefront},
    )


def send_portal_message(client, conversation_id, headers, message, *, key=None, **body):
    return client.post(
        f"/conversations/{conversation_id}/messages",
        headers=headers | {"Idempotency-Key": key or str(uuid4())},
        json={"message": message, **body},
    )
