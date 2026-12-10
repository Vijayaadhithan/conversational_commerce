"""Deterministic search dependencies and catalog generation helpers."""

from app.catalog import CatalogError, import_catalog, validated_source
from app.embeddings import DIMENSIONS, EmbeddingSettings
from app.qdrant_client import QdrantClient, QdrantSettings
from app.search_maintenance import remove_builds
from support.catalog import make_source, product


class FakeEmbedder:
    def __init__(self, batch_size=1, fail_after=None):
        self.settings = EmbeddingSettings(batch_size=batch_size)
        self.digest = "a" * 64
        self.calls = 0
        self.fail_after = fail_after

    def verify_identity(self, expected=None):
        if expected and self.digest != expected:
            raise CatalogError("Digest changed")
        return self.digest

    def embed(self, texts):
        if self.fail_after is not None and self.calls >= self.fail_after:
            raise CatalogError("Injected model failure")
        self.calls += 1
        return [[1.0] + [0.0] * (DIMENSIONS - 1) for _ in texts]


class MemoryClient:
    def __init__(self):
        self.values = {}
        self.writes = 0

    def get(self, key):
        return self.values.get(key)

    def eval(self, script, count, index, key, now, payload, ttl, limit):
        self.writes += 1
        self.values[key] = payload

    def close(self):
        pass


def retire(db, **kwargs):
    with QdrantClient(QdrantSettings.from_env()) as client:
        return remove_builds(db, qdrant=client, **kwargs)


def QUIET(*args, **kwargs):
    pass


def records(count=3):
    rows = []
    for number in range(1, count + 1):
        row = product(f"B{number:09d}")
        row["title"] = f"Distinct listing {number} moisturizer"
        rows.append(row)
    return rows


def publish(pg, root, rows):
    make_source(root, rows)
    with validated_source(root) as source:
        result = import_catalog(pg, source)
    pg.commit()
    return result
