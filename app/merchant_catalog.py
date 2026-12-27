"""Single-store variant feed. Never join a merchant SKU to the historical demo."""

import hashlib
import json
import os
import re
import sqlite3
import tempfile
from contextlib import closing, contextmanager
from decimal import Decimal
from pathlib import Path
from typing import Annotated, Literal

from fastapi import HTTPException
from pydantic import BaseModel, ConfigDict, Field, StringConstraints, ValidationError

from app.commerce_brief import COLOR, PRICE, SIZE, size_value
from app.commerce_text import budget_overrides

Code = Annotated[str, StringConstraints(pattern=r"^[A-Za-z0-9][A-Za-z0-9._:-]{0,95}$")]
Label = Annotated[
    str,
    StringConstraints(
        strip_whitespace=True, min_length=1, max_length=96, pattern=r"^[^\x00-\x1f]+$"
    ),
]
Money = Annotated[str, StringConstraints(pattern=r"^(?:0|[1-9][0-9]{0,7})\.[0-9]{2}$")]
APP_ID = 0x514D4631


class Contract(BaseModel):
    model_config = ConfigDict(extra="forbid")


class Variant(Contract):
    product_id: Code
    sku: Code
    title: str = Field(min_length=1, max_length=260, pattern=r"^[^\x00-\x1f]*\S[^\x00-\x1f]*$")
    category: Label
    price: Money
    currency: Literal["USD"]
    quantity: int = Field(strict=True, ge=0, le=10000000)
    size: Label | None = None
    color: Label | None = None
    material: Label | None = None
    brand: Label | None = None
    fragrance_free: bool | None = Field(default=None, strict=True)


class Criteria(Contract):
    query: str = Field(min_length=1, max_length=300)
    size: Label | None = None
    color: Label | None = None
    material: Label | None = None
    brand: Label | None = None
    fragrance_free: bool | None = Field(default=None, strict=True)
    max_price: Money | None = None


class Search(Contract):
    criteria: Criteria
    cheaper_than_sku: Code | None = None
    limit: int = Field(default=3, ge=1, le=20, strict=True)


def terms(value):
    # The index contains literal tokens only. Never pass search syntax through.
    return re.findall(r"[^\W_]+", value.casefold())


def import_feed(source: Path, dest: Path, merchant: str):
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]{0,63}", merchant):
        raise ValueError("Invalid merchant identifier")
    dest = dest.resolve()
    dest.parent.mkdir(parents=True, exist_ok=True)
    if dest.exists():
        with snapshot(dest, merchant):
            pass
    with tempfile.TemporaryDirectory(dir=dest.parent) as tmp:
        path = Path(tmp) / "catalog.sqlite3"
        digest = hashlib.sha256(merchant.encode())
        count = 0
        with closing(sqlite3.connect(path)) as db, db, source.open("rb") as feed:
            db.executescript(f"""
            PRAGMA application_id={APP_ID};
            CREATE TABLE snapshot(merchant TEXT,revision TEXT);
            CREATE TABLE variants(sku TEXT UNIQUE,product_id TEXT,cents INTEGER,quantity INTEGER,document TEXT);
            CREATE VIRTUAL TABLE lookup USING fts5(words,tokenize='unicode61');
            """)
            while line := feed.readline(8193):
                count += 1
                if count > 250000 or len(line) > 8192:
                    raise ValueError("Feed exceeds the supported row or byte limit")
                try:
                    variant = Variant.model_validate_json(line)
                    doc = variant.model_dump_json(exclude_none=True)
                    row = db.execute(
                        "INSERT INTO variants VALUES(?,?,?,?,?)",
                        (
                            variant.sku,
                            variant.product_id,
                            int(Decimal(variant.price) * 100),
                            variant.quantity,
                            doc,
                        ),
                    )
                except (ValidationError, sqlite3.IntegrityError):
                    raise ValueError(f"Invalid or duplicate variant on line {count}") from None
                words = " ".join(
                    terms(
                        " ".join(
                            filter(
                                None,
                                [variant.title, variant.category, variant.brand, variant.material],
                            )
                        )
                    )
                )
                db.execute("INSERT INTO lookup(rowid,words) VALUES (?,?)", (row.lastrowid, words))
                digest.update(doc.encode() + b"\n")
            if not count:
                raise ValueError("An empty feed cannot replace the current catalog")
            revision = digest.hexdigest()
            db.execute("INSERT INTO snapshot VALUES(?,?)", (merchant, revision))
        os.chmod(path, 0o600)
        os.replace(path, dest)
        return {"merchant": merchant, "revision": revision, "variants": count}


@contextmanager
def snapshot(path, merchant):
    try:
        with closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True)) as db:
            if db.execute("PRAGMA application_id").fetchone()[0] != APP_ID:
                raise ValueError("Not a merchant feed")
            row = db.execute("SELECT merchant,revision FROM snapshot").fetchone()
            if not row or row[0] != merchant:
                raise ValueError("Merchant mismatch")
            yield db, row[1]
    except (sqlite3.Error, ValueError, OSError):
        raise HTTPException(503, "Merchant catalog unavailable") from None


def criteria_for_query(criteria):
    criteria = criteria.model_copy()
    query = criteria.query
    for pattern, field in ((PRICE, "max_price"), (SIZE, "size"), (COLOR, "color")):
        found = list(pattern.finditer(query))
        if not found:
            continue
        if len(found) != 1 or re.search(
            r"\b(?:not|except|avoid|no|without|instead of|or)\b", query, re.I
        ):
            raise HTTPException(422, "Specify a single value for each required filter")
        match = found[0]
        if field == "max_price":
            limit = budget_overrides(match[0]).get("max_price")
            if not limit or Decimal(limit) < 0:
                raise HTTPException(422, "Invalid price limit")
            value = format(Decimal(limit), ".2f")
        else:
            value = size_value(match) if field == "size" else match[0]
        old = getattr(criteria, field)
        if old and old.casefold() != value.casefold():
            raise HTTPException(422, "Conflicting filters")
        setattr(criteria, field, value)
        query = query[: match.start()] + " " + query[match.end() :]
    words = [
        w
        for w in terms(query)
        if w
        not in {
            "please",
            "show",
            "find",
            "me",
            "a",
            "an",
            "the",
            "some",
            "in",
            "i",
            "need",
            "want",
            "only",
            "with",
            "size",
        }
    ]
    if not words or len(words) > 16 or re.search(r"[$€£₹]", query):
        raise HTTPException(422, "Provide product keywords and structured filters")
    criteria.query = " ".join(words)
    return criteria


def search_feed(path, merchant, body):
    criteria = criteria_for_query(body.criteria)
    clauses = ["lookup MATCH ?", "quantity>0"]
    expressions = []
    for word in terms(criteria.query):
        choices = [word]
        if len(word) > 3 and word.endswith("s") and not word.endswith("ss"):
            choices.append(word[:-1])
        else:
            choices.append(word + "s")
        expressions.append("(" + " OR ".join('"' + w + '"' for w in choices) + ")")
    args = [" AND ".join(expressions)]
    for field in ("size", "color", "material", "brand", "fragrance_free"):
        value = getattr(criteria, field)
        if value is not None:
            clauses.append("json_extract(document,?)=? COLLATE NOCASE")
            args.extend(["$." + field, value])
    with snapshot(path, merchant) as (db, revision):
        if body.cheaper_than_sku:
            ref = db.execute(
                "SELECT product_id,cents FROM variants WHERE sku=?", (body.cheaper_than_sku,)
            ).fetchone()
            if not ref:
                raise HTTPException(409, "Reference variant changed. Refresh the catalog.")
            clauses.extend(["product_id<>?", "cents<?"])
            args.extend(ref)
        if criteria.max_price is not None:
            clauses.append("cents<=?")
            args.append(int(Decimal(criteria.max_price) * 100))
        # Return distinct products with an exact, purchasable SKU for each match.
        sql = (
            """WITH matches AS (
          SELECT document,product_id,cents,sku,rank AS relevance FROM lookup
          JOIN variants v ON v.rowid=lookup.rowid WHERE """
            + " AND ".join(clauses)
            + """
        ), ordered AS (
          SELECT *,row_number() OVER(PARTITION BY product_id ORDER BY relevance,cents,sku) AS n FROM matches
        ) SELECT document FROM ordered WHERE n=1 ORDER BY relevance,cents,sku LIMIT ?"""
        )
        rows = [json.loads(row[0]) for row in db.execute(sql, [*args, body.limit])]
    return {
        "revision": revision,
        "criteria": criteria.model_dump(exclude_none=True),
        "products": rows,
    }
