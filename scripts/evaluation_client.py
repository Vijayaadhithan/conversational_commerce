"""Authenticated in-process clients for scripts using temporary conversation databases."""

from contextlib import contextmanager
from dataclasses import replace
from time import perf_counter
from uuid import uuid4

from fastapi.testclient import TestClient

from app.conversation_store import Store
from app.main import create_app
from app.operations import OperationsSettings


class EvaluationClient(TestClient):
    def request(self, method, url, **kwargs):
        if method.upper() == "POST":
            kwargs["headers"] = {"Idempotency-Key": str(uuid4()), **(kwargs.get("headers") or {})}
        return super().request(method, url, **kwargs)

    def timed_turn(self, session, message):
        started = perf_counter()
        response = self.post(f"/conversations/{session}/messages", json={"message": message})
        return response, perf_counter() - started


def start_shopping(client, storefront_id):
    response = client.post(
        "/conversations", json={"mode": "commerce", "storefront_id": storefront_id}
    )
    response.raise_for_status()
    return response.json()["id"]


@contextmanager
def evaluation_client(settings, *, portal_sections=()):
    store = Store(settings.database)
    _, token = store.issue_token("isolated-evaluation", scopes="portal" if portal_sections else "*")
    limits = replace(
        OperationsSettings.from_env(),
        monitor_interval=0,
        requests_per_minute=10000,
        request_burst=10000,
        model_requests_per_minute=10000,
        model_burst=10000,
    )
    client = EvaluationClient(
        create_app(settings, operations=limits), headers={"Authorization": "Bearer " + token}
    )
    with client:
        if portal_sections:
            name = "evaluation-shopper"
            user = store.portal_create(
                "bootstrap", name, "admin", list(portal_sections), bootstrap=True
            )
            password = uuid4().hex
            store.portal_change_password(user["user"]["id"], user["temporary_password"], password)
            session = client.post("/portal/login", json={"username": name, "password": password})
            session.raise_for_status()
            client.headers["Authorization"] = "Bearer " + session.json()["token"]
        yield client
