"""Native Gemini calls for the optional judgment and backup-writing stages."""

import asyncio
import json

import httpx
from fastapi import HTTPException

from app.provider_safety import async_json, circuit
from app.providers import credential
from app.request_runtime import remaining_timeout
from app.usage_budget import finish_call, reserve_call

DECISION_MODEL = "gemini-decision-1"
FLASH_LITE_MODEL = "gemini-3.5-flash-lite"


def google_client_options():
    return {
        "base_url": "https://generativelanguage.googleapis.com/v1beta/",
        "headers": {"x-goog-api-key": credential("google")},
    }


async def google_request(chat, model, path, body, usage_keys):
    breaker = circuit()
    if breaker:
        breaker.enter("google")
    ticket, successful = None, None
    try:
        ticket = await asyncio.to_thread(
            reserve_call,
            "google",
            model,
            "llm",
            provider_limit=chat.settings.commerce_google_daily_calls,
        )
        result = await async_json(
            chat.state.commerce_google,
            "POST",
            path,
            json=body,
            timeout=remaining_timeout(chat.settings.timeout),
        )
        usage = result.get(usage_keys[0], {}) if isinstance(result, dict) else None
        if not isinstance(usage, dict):
            raise ValueError("Invalid Gemini usage")
        counts = {
            "prompt_eval_count": usage.get(usage_keys[1]),
            "eval_count": usage.get(usage_keys[2]),
        }
        await asyncio.to_thread(finish_call, ticket, counts)
        successful = True
        return result, counts
    except httpx.HTTPStatusError as exc:
        status = exc.response.status_code
        if status == 429:
            if breaker:
                retry = exc.response.headers.get("Retry-After", "")
                seconds = (
                    int(retry) if len(retry) <= 4 and retry.isascii() and retry.isdecimal() else 60
                )
                breaker.rate_limited("google", max(60, min(seconds, 3600)))
            raise HTTPException(429, "Gemini quota reached") from None
        successful = False
        raise HTTPException(503 if status >= 500 else 502, "Gemini request failed") from None
    except httpx.TimeoutException:
        successful = False
        raise HTTPException(504, "Gemini request timed out") from None
    except httpx.RequestError:
        successful = False
        raise HTTPException(503, "Cannot reach Gemini") from None
    except (ValueError, TypeError):
        successful = False
        raise HTTPException(502, "Invalid Gemini response") from None
    finally:
        if breaker:
            # A caller deadline or locally exhausted budget is not a provider failure.
            breaker.finish("google", successful)


async def decisions(chat, context, questions):
    result, counts = await google_request(
        chat,
        DECISION_MODEL,
        "decisions",
        {
            "model": DECISION_MODEL,
            "input": json.dumps(context, ensure_ascii=False),
            "questions": questions,
        },
        ("usage", "total_input_tokens", "total_output_tokens"),
    )
    return result.get("answers"), counts


async def flash_lite_answer(chat, prompt, context, tokens):
    # Keep the native schema small. The same full Pydantic and evidence validation
    # used for the primary writer applies after decoding.
    schema = {
        "type": "object",
        "properties": {
            "sentences": {
                "type": "array",
                "items": {
                    "type": "object",
                    "properties": {
                        "text": {"type": "string"},
                        "evidence_ids": {"type": "array", "items": {"type": "string"}},
                    },
                    "required": ["text", "evidence_ids"],
                    "additionalProperties": False,
                },
            },
        },
        "required": ["sentences"],
        "additionalProperties": False,
    }
    result, counts = await google_request(
        chat,
        FLASH_LITE_MODEL,
        f"models/{FLASH_LITE_MODEL}:generateContent",
        {
            "systemInstruction": {"parts": [{"text": prompt}]},
            "contents": [
                {"role": "user", "parts": [{"text": json.dumps(context, ensure_ascii=False)}]}
            ],
            "generationConfig": {
                "temperature": 0,
                "maxOutputTokens": tokens,
                "thinkingConfig": {"thinkingLevel": "MINIMAL", "includeThoughts": False},
                "responseMimeType": "application/json",
                "responseJsonSchema": schema,
            },
        },
        ("usageMetadata", "promptTokenCount", "candidatesTokenCount"),
    )
    candidate = result["candidates"][0]
    return {
        **counts,
        "message": {"content": "".join(part["text"] for part in candidate["content"]["parts"])},
        "done": candidate["finishReason"] == "STOP",
        "done_reason": candidate["finishReason"],
    }
