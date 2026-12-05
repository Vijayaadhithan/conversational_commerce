from dataclasses import replace

from fastapi.testclient import TestClient

from app import routes_search
from app.catalog import CatalogError
from app.catalog_browse import CatalogChanged
from app.main import Settings, create_app


def test_catalog_summary_is_authenticated_and_returns_full_active_coverage(tmp_path, monkeypatch):
    monkeypatch.setenv("API_AUTH_REQUIRED", "1")
    monkeypatch.setattr(
        routes_search,
        "catalog_summary",
        lambda _: {"product_count": 50000, "indexed_product_count": 50000, "categories": []},
    )
    with TestClient(
        create_app(replace(Settings(), database=str(tmp_path / "chat.sqlite3")))
    ) as client:
        assert client.get("/catalog/summary").status_code == 401
        _, token = client.app.state.store.issue_token("demo")
        result = client.get("/catalog/summary", headers={"Authorization": "Bearer " + token})
        assert result.status_code == 200
        assert result.json()["product_count"] == result.json()["indexed_product_count"] == 50000


def test_catalog_summary_failure_hides_database_details(tmp_path, monkeypatch):
    def fail(_):
        raise CatalogError("private connection details")

    monkeypatch.setattr(routes_search, "catalog_summary", fail)
    with TestClient(
        create_app(replace(Settings(), database=str(tmp_path / "chat.sqlite3")))
    ) as client:
        response = client.get("/catalog/summary")
        assert response.status_code == 503
        assert response.json() == {"detail": "Catalog overview unavailable"}


def test_collection_pages_require_a_current_portal_grant(tmp_path, monkeypatch):
    monkeypatch.setenv("API_AUTH_REQUIRED", "1")
    calls = []

    def browse(database_url, storefront, collection, max_price, cursor, page_size, in_stock):
        calls.append((storefront, collection, max_price, cursor, page_size, in_stock))
        if cursor:
            raise CatalogChanged
        return {"products": [], "next_cursor": None}

    monkeypatch.setattr(routes_search, "catalog_browse", browse)
    with TestClient(
        create_app(replace(Settings(), database=str(tmp_path / "chat.sqlite3")))
    ) as client:
        store = client.app.state.store
        url = "/catalog/browse?storefront=beauty&collection=1&max_price=25"
        assert client.get(url).status_code == 401
        _, service_token = store.issue_token("service")
        assert (
            client.get(url, headers={"Authorization": "Bearer " + service_token}).status_code == 403
        )

        account = store.portal_create("bootstrap", "tester", "admin", ["beauty"], bootstrap=True)
        temporary = account["temporary_password"]
        restricted = store.portal_login("tester", temporary)["token"]
        assert client.get(url, headers={"Authorization": "Bearer " + restricted}).status_code == 403
        password = "Local-storefront-test-password"
        store.portal_change_password(account["user"]["id"], temporary, password)
        token = store.portal_login("tester", password)["token"]
        headers = {"Authorization": "Bearer " + token}
        assert client.get(url.replace("beauty", "fashion"), headers=headers).status_code == 403
        assert client.get(url + "&cursor=invalid", headers=headers).status_code == 422
        assert client.get(url, headers=headers).json() == {"products": [], "next_cursor": None}
        cursor = "a" * 64 + ".amazon:B000000001"
        assert (
            client.get(
                url + "&cursor=" + cursor + "&page_size=12&in_stock=true", headers=headers
            ).status_code
            == 409
        )
        assert client.get(url + "&page_size=13", headers=headers).status_code == 422
        assert calls == [("beauty", 1, 25, None, 5, False), ("beauty", 1, 25, cursor, 12, True)]
