"""Model protocol and PostgreSQL search generation behavior without model weights."""

import json

import httpx
import pytest
from support.catalog import make_source, product
from support.search import FakeEmbedder

from app.catalog import CatalogError, connect_database, import_catalog, validated_source
from app.embedding_text import DOCUMENT_BYTES, document_text
from app.embeddings import EmbeddingSettings, OllamaEmbedder, validate_vectors
from app.product_search import (
    ProductSearchRequest,
    pin_search_build,
    reciprocal_rank_fusion,
    search_catalog,
)
from app.search_index import build_index, verify_build


def test_document_contract_bounds_unicode_and_preserves_original():
    record = product()
    record["content"]["description"] = ["💄" * 5000]
    result = document_text(record)
    assert len(result["input"].encode()) <= DOCUMENT_BYTES
    assert result["input"].startswith("title: Example moisturizer | text: ")
    assert result["clipped"] is True
    assert len(record["content"]["description"][0]) == 5000
    assert "fragrance free" not in result["input"]


@pytest.mark.parametrize(
    "vectors", [None, [], [[0.0] * 768], [[1.0] * 767], [[float("nan")] * 768], [[True] * 768]]
)
def test_invalid_vectors_rejected(vectors):
    with pytest.raises(CatalogError):
        validate_vectors(vectors, 1)


def test_embed_protocol_checks_digest_and_disables_silent_truncation():
    seen = []

    def handler(request):
        if request.url.path == "/api/tags":
            return httpx.Response(
                200, json={"models": [{"name": "embeddinggemma:latest", "digest": "a" * 64}]}
            )
        body = json.loads(request.content)
        seen.append(body)
        return httpx.Response(200, json={"embeddings": [[2.0] + [0.0] * 767]})

    with OllamaEmbedder(EmbeddingSettings(), httpx.MockTransport(handler)) as model:
        assert model.embed(["test"])[0][0] == 1.0
        with pytest.raises(CatalogError, match="digest changed"):
            model.verify_identity("b" * 64)
    assert seen[0]["truncate"] is False


def test_build_resumes_failed_batch_and_reuses_ready_generation(pg, scratch_database, tmp_path):
    make_source(tmp_path, [product(), product("B000000002")])
    with validated_source(tmp_path) as source:
        import_catalog(pg, source)
    pg.commit()

    def quiet(*args, **kwargs):
        pass

    with connect_database(scratch_database, autocommit=True) as db:
        with pytest.raises(CatalogError, match="Injected"):
            build_index(db, FakeEmbedder(fail_after=1), quiet)
        assert db.execute("SELECT count(*) FROM commerce.search_documents").fetchone() == (1,)
        assert db.execute("SELECT count(*) FROM commerce.search_active").fetchone() == (0,)
        model = FakeEmbedder()
        result = build_index(db, model, quiet)
        assert result["products"] == 2 and model.calls == 1
        model = FakeEmbedder(fail_after=0)
        assert build_index(db, model, quiet)["status"] == "reused"
        with db.transaction():
            assert verify_build(db, result["build_id"])["products"] == 2


def test_index_verification_detects_changed_catalog(pg, scratch_database, tmp_path):
    make_source(tmp_path)
    with validated_source(tmp_path) as source:
        import_catalog(pg, source)
    pg.commit()
    with connect_database(scratch_database, autocommit=True) as db:
        build = build_index(db, FakeEmbedder(), lambda *args, **kwargs: None)
        db.execute(
            "UPDATE commerce.catalog_products SET document=jsonb_set(document,'{title}','\"Changed title\"')"
        )
        with db.transaction(), pytest.raises(CatalogError, match="differs"):
            verify_build(db, build["build_id"])


def test_rank_fusion_combines_independent_ranks_deterministically():
    fused = reciprocal_rank_fusion([("b", 10), ("a", 5)], [("a", 0.1), ("c", 0.2)])
    assert [item[0] for item in fused] == ["a", "b", "c"]
    assert fused[0][1]["keyword_rank"] == 2 and fused[0][1]["vector_rank"] == 1


def test_staged_enrichment_keeps_serving_build_until_both_snapshots_are_ready(
    pg, scratch_database, tmp_path
):
    make_source(tmp_path, [product()])
    with validated_source(tmp_path) as source:
        original = import_catalog(pg, source)["import_id"]
    pg.commit()
    with connect_database(scratch_database, autocommit=True) as db:
        old = build_index(db, FakeEmbedder(), lambda *a, **kw: None)
    enriched = product()
    enriched["attributes"]["volume"] = {
        "value": "50 ml",
        "field": "/details/Item Volume",
        "status": "listing_claim",
    }
    enriched["content"]["features"] = ["Brightening lotion.", "For dry skin."]
    enriched["content_source_fields"]["features"] = ["/features/0", "/features/1"]
    make_source(tmp_path, [enriched])
    with validated_source(tmp_path) as source:
        staged = import_catalog(pg, source, activate=False)["import_id"]
    pg.commit()
    with connect_database(scratch_database, autocommit=True) as db:
        with pytest.raises(CatalogError, match="Injected"):
            build_index(
                db, FakeEmbedder(fail_after=0), lambda *a, **kw: None, catalog_import_id=staged
            )
        assert pin_search_build(db)["import_id"] == original
        assert pin_search_build(db)["build_id"] == old["build_id"]
        build_index(db, FakeEmbedder(), lambda *a, **kw: None, catalog_import_id=staged)
        assert pin_search_build(db)["import_id"] == staged
        response = search_catalog(
            db,
            ProductSearchRequest(
                query="moisturizer",
                concerns=["dry skin", "brighten my face"],
                filters={"attributes": {"volume": "50 ml"}},
            ),
            FakeEmbedder(),
        )
        row = response["results"][0]
        assert len(row["concern_evidence"]) == 2
        assert all(item["status"] == "listing_mention" for item in row["concern_evidence"])
        assert row["variant_metadata"]["selected"]["volume"]["value"] == "50 ml"
        assert row["variant_metadata"]["purchasable_variants"] is None


def test_catalog_switch_requires_a_matching_complete_search_build(pg, scratch_database, tmp_path):
    make_source(tmp_path)
    with validated_source(tmp_path) as source:
        import_catalog(pg, source)
    pg.commit()
    with connect_database(scratch_database, autocommit=True) as db:
        old = build_index(db, FakeEmbedder(), lambda *args, **kwargs: None)
    changed = product("B000000002")
    changed["title"] = "A completely different listing"
    make_source(tmp_path, [changed])
    with validated_source(tmp_path) as source:
        import_catalog(pg, source)
    pg.commit()
    with pytest.raises(CatalogError, match="No complete search"):
        pin_search_build(pg)
    pg.commit()
    with connect_database(scratch_database, autocommit=True) as db:
        with pytest.raises(CatalogError):
            build_index(db, FakeEmbedder(fail_after=0), lambda *args, **kwargs: None)
        assert db.execute("SELECT build_id FROM commerce.search_active").fetchone() == (
            old["build_id"],
        )
