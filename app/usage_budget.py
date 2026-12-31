"""Persistent paid-call admission; estimates are not provider billing records."""

import math
import os
import time
from datetime import datetime, timedelta, timezone
from uuid import uuid4
from zoneinfo import ZoneInfo

from fastapi import HTTPException

from app.request_runtime import check_deadline, usage_context
from app.text_budget import byte_size

DECISION_MODEL = "gemini-decision-1"
FLASH_LITE_MODEL = "gemini-3.5-flash-lite"
PACIFIC = ZoneInfo("America/Los_Angeles")


def google_day_bounds(now):
    """The two local midnights can be 23, 24 or 25 hours apart."""
    start = datetime.fromtimestamp(now, PACIFIC).replace(hour=0, minute=0, second=0, microsecond=0)
    return start.timestamp(), (start + timedelta(days=1)).timestamp()


class ModelQuotaExceeded(HTTPException):
    """An individual model is full. Other providers may still be used."""

    def __init__(self, window, retry_after):
        super().__init__(
            429,
            f"{window} model quota reached",
            headers={"Retry-After": str(max(1, math.ceil(retry_after)))},
        )


def quota(name, default):
    value = number(name, default)
    if not value.is_integer() or value <= 0:
        raise ValueError(f"{name} must be a positive integer")
    return int(value)


def number(name, default):
    value = float(os.getenv(name, str(default)))
    if not math.isfinite(value) or value < 0 or value > 1_000_000:
        raise ValueError(f"Invalid {name}")
    return value


def validate_budget_configuration():
    for name, default in (
        ("API_DAILY_PROVIDER_CALLS", 1000),
        ("API_USER_DAILY_PROVIDER_CALLS", 200),
    ):
        if not number(name, default).is_integer():
            raise ValueError(f"{name} must be an integer")
    global_usd = number("API_DAILY_ESTIMATED_USD", 0)
    user_usd = number("API_USER_DAILY_ESTIMATED_USD", 0)
    reserves = (number("LLM_CALL_RESERVE_USD", 0), number("RERANK_CALL_RESERVE_USD", 0))
    number("LLM_INPUT_USD_PER_MILLION", 0)
    number("LLM_OUTPUT_USD_PER_MILLION", 0)
    if (global_usd or user_usd) and not all(reserves):
        raise ValueError("Estimated spending limits require positive LLM and rerank call reserves")


class UsageBudget:
    def __init__(self, store):
        from app.provider_safety import CircuitBreaker

        validate_budget_configuration()
        self.circuit = CircuitBreaker()
        self.store = store
        separate = os.getenv("API_INDEPENDENT_MODEL_LIMITS", "0")
        if separate not in {"0", "1"}:
            raise ValueError("API_INDEPENDENT_MODEL_LIMITS must be 0 or 1")
        self.independent = separate == "1"
        self.google_limits = {
            DECISION_MODEL: (
                quota("COMMERCE_DECISION_RPM", 200),
                quota("COMMERCE_DECISION_RPD", 10000),
            ),
            FLASH_LITE_MODEL: (
                quota("COMMERCE_FLASH_LITE_RPM", 15),
                quota("COMMERCE_FLASH_LITE_RPD", 500),
            ),
        }
        self.google_tpm = {
            DECISION_MODEL: quota("COMMERCE_DECISION_TPM", 50000),
            FLASH_LITE_MODEL: quota("COMMERCE_FLASH_LITE_TPM", 250000),
        }
        self.nvidia_rpm = quota("NVIDIA_RPM", 40)
        self.global_calls = int(number("API_DAILY_PROVIDER_CALLS", 1000))
        self.user_calls = int(number("API_USER_DAILY_PROVIDER_CALLS", 200))
        self.global_usd = number("API_DAILY_ESTIMATED_USD", 0)
        self.user_usd = number("API_USER_DAILY_ESTIMATED_USD", 0)
        self.reserve_usd = {
            "llm": number("LLM_CALL_RESERVE_USD", 0),
            "rerank": number("RERANK_CALL_RESERVE_USD", 0),
        }
        self.input_rate = number("LLM_INPUT_USD_PER_MILLION", 0)
        self.output_rate = number("LLM_OUTPUT_USD_PER_MILLION", 0)
        if (self.global_usd or self.user_usd) and not all(self.reserve_usd.values()):
            raise ValueError(
                "Estimated spending limits require positive LLM and rerank call reserves"
            )
        with store.connect() as db:
            db.executescript("""
                CREATE TABLE IF NOT EXISTS provider_usage (
                    id TEXT PRIMARY KEY, owner TEXT NOT NULL, day TEXT NOT NULL,
                    provider TEXT NOT NULL, model TEXT NOT NULL, operation TEXT NOT NULL,
                    created_at REAL NOT NULL, status TEXT NOT NULL,
                    reserved_microusd INTEGER NOT NULL, charged_microusd INTEGER NOT NULL,
                    prompt_tokens INTEGER, completion_tokens INTEGER);
                CREATE INDEX IF NOT EXISTS usage_day_owner ON provider_usage(day,owner);
                CREATE INDEX IF NOT EXISTS usage_provider_time ON provider_usage(provider,created_at);
                CREATE INDEX IF NOT EXISTS usage_model_day ON provider_usage(provider,model,day);
                CREATE INDEX IF NOT EXISTS usage_model_time ON provider_usage(provider,model,created_at);
                CREATE TABLE IF NOT EXISTS input_token_reservations (
                    usage_id TEXT PRIMARY KEY REFERENCES provider_usage(id) ON DELETE CASCADE,
                    estimated_tokens INTEGER NOT NULL CHECK(estimated_tokens > 0));
            """)

    def _check_input_tokens(self, db, model, now, input_tokens):
        if type(input_tokens) is not int or input_tokens <= 0:
            raise ValueError("Google input token reservation required")
        limit = self.google_tpm[model]
        if input_tokens > limit:
            raise HTTPException(413, "Input exceeds the model's entire minute allowance")
        # Read newest first. The first row that exceeds the available budget
        # is the last reservation that must age out for this request to fit.
        remaining = limit - input_tokens
        for stamp, tokens in db.execute(
            "SELECT u.created_at, coalesce(u.prompt_tokens, r.estimated_tokens, 0) "
            "FROM provider_usage u LEFT JOIN input_token_reservations r ON u.id=r.usage_id "
            "WHERE u.provider='google' AND u.model=? AND u.created_at>? "
            "ORDER BY u.created_at DESC",
            (model, now - 60),
        ):
            remaining -= tokens
            if remaining < 0:
                raise ModelQuotaExceeded("Input tokens per minute", stamp + 60 - now)

    def _check_quota(self, db, provider, model, now, input_tokens):
        """Count actual dispatch reservations, including pending and failed calls."""
        if provider == "nvidia":
            # All NVIDIA planner and writer variants share the account limit.
            rpm, daily = self.nvidia_rpm, None
            where, args = "provider=?", (provider,)
        elif provider == "google" and model in self.google_limits:
            rpm, daily = self.google_limits[model]
            where, args = "provider=? AND model=?", (provider, model)
        else:
            return False
        if daily is not None:
            start, reset = google_day_bounds(now)
            used = db.execute(
                f"SELECT count(*) FROM provider_usage WHERE {where} AND created_at>=? AND created_at<?",
                (*args, start, reset),
            ).fetchone()[0]
            if used >= daily:
                raise ModelQuotaExceeded("Daily", reset - now)
            self._check_input_tokens(db, model, now, input_tokens)
        # The Nth newest reservation leaves the rolling window first, even
        # when an operator has just lowered the configured limit.
        full = db.execute(
            f"SELECT created_at FROM provider_usage WHERE {where} AND created_at>? "
            "ORDER BY created_at DESC LIMIT 1 OFFSET ?",
            (*args, now - 60, rpm - 1),
        ).fetchone()
        if full:
            raise ModelQuotaExceeded("Per-minute", full[0] + 60 - now)
        return True

    def reserve(self, owner, provider, model, operation, *, input_tokens=None):
        check_deadline()
        reserve = math.ceil(self.reserve_usd[operation] * 1_000_000)
        with self.store.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            check_deadline()
            now = time.time()
            day = datetime.fromtimestamp(now, timezone.utc).date().isoformat()
            metered = self._check_quota(db, provider, model, now, input_tokens)
            # In independent mode, keep the deployment cap on remaining services.
            # User and monetary limits still cover every call.
            if self.global_calls and not (self.independent and metered):
                sql = "SELECT count(*) FROM provider_usage WHERE day=?"
                args = (day,)
                if self.independent:
                    sql += " AND provider!='nvidia' AND NOT (provider='google' AND model IN (?,?))"
                    args += (DECISION_MODEL, FLASH_LITE_MODEL)
                if db.execute(sql, args).fetchone()[0] >= self.global_calls:
                    raise HTTPException(429, "Daily provider usage budget reached")
            if (
                self.user_calls
                and db.execute(
                    "SELECT count(*) FROM provider_usage WHERE day=? AND owner=?", (day, owner)
                ).fetchone()[0]
                >= self.user_calls
            ):
                raise HTTPException(429, "Daily provider usage budget reached")
            if self.global_usd or self.user_usd:
                total, personal = db.execute(
                    "SELECT coalesce(sum(charged_microusd),0),"
                    "coalesce(sum(CASE WHEN owner=? THEN charged_microusd ELSE 0 END),0) "
                    "FROM provider_usage WHERE day=?",
                    (owner, day),
                ).fetchone()
                if (self.global_usd and total + reserve > self.global_usd * 1_000_000) or (
                    self.user_usd and personal + reserve > self.user_usd * 1_000_000
                ):
                    raise HTTPException(429, "Daily provider usage budget reached")
            identity = str(uuid4())
            db.execute(
                "INSERT INTO provider_usage VALUES (?,?,?,?,?,?,?,?,?,?,NULL,NULL)",
                (
                    identity,
                    owner,
                    day,
                    provider,
                    model,
                    operation,
                    now,
                    "unknown",
                    reserve,
                    reserve,
                ),
            )
            if provider == "google" and metered:
                # Side table keeps the original ledger compatible with rollback images.
                db.execute(
                    "INSERT INTO input_token_reservations VALUES (?,?)", (identity, input_tokens)
                )
        return identity

    def finish(self, identity, usage=None):
        usage = usage or {}
        counts = [usage.get("prompt_eval_count"), usage.get("eval_count")]
        known = all(type(value) is int and value >= 0 for value in counts)
        with self.store.connect() as db:
            row = db.execute("SELECT * FROM provider_usage WHERE id=?", (identity,)).fetchone()
            if row["operation"] == "rerank":
                tokens = usage.get("rerank_tokens")
                known = type(tokens) is int and 0 <= tokens < 2**63
                counts = [tokens, None]
            # An input count can be reported without an output count. Keep it
            # for TPM accounting even when total cost remains unknown.
            if row["provider"] == "google" and (
                type(counts[0]) is not int or not 0 < counts[0] < 2**63
            ):
                counts[0] = None
                known = False
            charge = row["reserved_microusd"]
            if known and row["operation"] == "llm" and (self.input_rate or self.output_rate):
                charge = math.ceil(counts[0] * self.input_rate + counts[1] * self.output_rate)
            db.execute(
                "UPDATE provider_usage SET status=?,charged_microusd=?,prompt_tokens=?,completion_tokens=? WHERE id=?",
                (
                    "reported" if known else "unknown",
                    charge,
                    counts[0] if known or row["provider"] == "google" else None,
                    counts[1] if known else None,
                    identity,
                ),
            )

    def summary(self):
        day = datetime.now(timezone.utc).date().isoformat()
        with self.store.connect() as db:
            return {
                "day_utc": day,
                "billing": "estimates_only",
                "providers": [
                    dict(row)
                    for row in db.execute(
                        "SELECT provider,model,operation,count(*) AS calls,"
                        "sum(status='unknown') AS unknown_usage_calls,"
                        "sum(prompt_tokens) AS reported_input_tokens,"
                        "sum(completion_tokens) AS reported_output_tokens,"
                        "sum(charged_microusd)/1000000.0 AS estimated_or_reserved_usd "
                        "FROM provider_usage WHERE day=? GROUP BY provider,model,operation",
                        (day,),
                    )
                ],
            }


def reserve_call(provider, model, operation, body=None):
    check_deadline()
    context = usage_context.get()
    if context is None:
        return None
    budget, owner = context
    if provider == "google" and model in budget.google_tpm:
        if body is None:
            raise ValueError("Missing Google request body")
        # Bound the complete text request, including instructions, questions
        # and schemas. Reconcile against prompt_tokens once Google responds.
        return budget, budget.reserve(
            owner, provider, model, operation, input_tokens=byte_size(body)
        )
    return budget, budget.reserve(owner, provider, model, operation)


def finish_call(ticket, usage=None):
    if ticket:
        ticket[0].finish(ticket[1], usage)
