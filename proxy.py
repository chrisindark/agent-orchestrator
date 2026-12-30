"""Local queueing & retry proxy for TokenRouter OpenAI-compatible API.

Features:
- Loads TOKENROUTER_API_KEY from env or orchestrator/.env (no hardcoded secrets)
- Global asyncio lock serializes requests across Orchestrator / Coder / Reviewer
- Minimum inter-request spacing (MIN_INTERVAL_SEC) reduces 429 bursts
- Infinite (or capped) exponential backoff + jitter honoring Retry-After
- Fails fast on non-retryable client/auth errors (400, 401, 403, 404, 422)
- Optional ENFORCE_FREE_ONLY=1 guard refuses non-"-free" model IDs
- Exposes GET /health with live retry/queue metrics
"""

from __future__ import annotations

import asyncio
import json
import os
import pathlib
import random
import time
from typing import Any

import httpx
from dotenv import load_dotenv
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse, Response, StreamingResponse

ROOT_DIR = pathlib.Path(__file__).resolve().parent
load_dotenv(pathlib.Path(__file__).resolve().parent / ".env")

TOKENROUTER_UPSTREAM_BASE = os.getenv("TOKENROUTER_UPSTREAM_BASE", "https://api.tokenrouter.com/v1").rstrip("/")
API_KEY = os.environ.get("TOKENROUTER_API_KEY", "").strip()
MIN_INTERVAL_SEC = float(os.getenv("MIN_INTERVAL_SEC", "4.0"))
MAX_WAIT_SEC = float(os.getenv("MAX_WAIT_SEC", "120.0"))
MAX_ATTEMPTS = int(os.getenv("MAX_ATTEMPTS", "0"))  # 0 = keep retrying transient errors
ENFORCE_FREE_ONLY = os.getenv("ENFORCE_FREE_ONLY", "1").strip().lower() in {"1", "true", "yes"}
REQUEST_TIMEOUT_SEC = float(os.getenv("REQUEST_TIMEOUT_SEC", "300.0"))

if not API_KEY:
    raise RuntimeError(
        "TOKENROUTER_API_KEY is not set. Add it to .env"
    )

app = FastAPI(title="TokenRouter Queue Proxy")
lock = asyncio.Lock()
last_request_at = 0.0
started_at = time.monotonic()
client = httpx.AsyncClient(timeout=httpx.Timeout(REQUEST_TIMEOUT_SEC, connect=30.0))

RETRYABLE_STATUS = {408, 429, 500, 502, 503, 504}
STRIP_RESPONSE_HEADERS = {
    "content-length",
    "transfer-encoding",
    "content-encoding",
    "connection",
    "keep-alive",
}

stats: dict[str, Any] = {
    "total_requests": 0,
    "total_success": 0,
    "total_retries": 0,
    "consecutive_retries": 0,
    "last_status": None,
    "last_error": None,
    "last_model": None,
    "last_retry_wait_sec": 0.0,
    "in_flight": 0,
    "queued": 0,
}


def compute_wait(attempt: int, retry_after: str | None) -> float:
    if retry_after:
        try:
            return max(1.0, min(float(retry_after), MAX_WAIT_SEC))
        except ValueError:
            pass
    base = min(3.0 * (2 ** min(attempt, 6)), MAX_WAIT_SEC)
    return base + random.uniform(0.5, 3.5)


def parse_request_meta(body: bytes) -> tuple[bool, str | None]:
    if not body:
        return False, None
    try:
        payload = json.loads(body)
        if isinstance(payload, dict):
            return bool(payload.get("stream", False)), payload.get("model")
    except Exception:
        pass
    return False, None


def clean_headers(headers: httpx.Headers) -> dict[str, str]:
    return {k: v for k, v in headers.items() if k.lower() not in STRIP_RESPONSE_HEADERS}


@app.get("/health")
async def health():
    return JSONResponse(
        {
            "ok": True,
            "upstream": TOKENROUTER_UPSTREAM_BASE,
            "min_interval_sec": MIN_INTERVAL_SEC,
            "max_wait_sec": MAX_WAIT_SEC,
            "max_attempts": MAX_ATTEMPTS,
            "enforce_free_only": ENFORCE_FREE_ONLY,
            "uptime_sec": round(time.monotonic() - started_at, 1),
            **stats,
        }
    )


@app.api_route("/v1/{path:path}", methods=["GET", "POST", "PUT", "DELETE"])
async def forward(path: str, request: Request):
    global last_request_at
    body = await request.body()
    is_stream, model = parse_request_meta(body)

    # Guard against accidentally routing to paid models
    if ENFORCE_FREE_ONLY and model and not model.endswith("-free"):
        return JSONResponse(
            status_code=403,
            content={
                "error": {
                    "message": f"ENFORCE_FREE_ONLY=1 blocked non-free model '{model}'. Append '-free' or disable guard.",
                    "type": "free_only_guard",
                }
            },
        )

    headers = {
        "Authorization": f"Bearer {API_KEY}",
        "Content-Type": request.headers.get("content-type", "application/json"),
        "Accept": request.headers.get("accept", "*/*"),
    }
    url = f"{TOKENROUTER_UPSTREAM_BASE}/{path}"

    stats["total_requests"] += 1
    stats["last_model"] = model or stats["last_model"]
    attempt = 0

    while True:
        stats["queued"] += 1
        try:
            async with lock:
                stats["queued"] -= 1
                stats["in_flight"] += 1
                try:
                    elapsed = time.monotonic() - last_request_at
                    if elapsed < MIN_INTERVAL_SEC:
                        await asyncio.sleep(MIN_INTERVAL_SEC - elapsed)
                    last_request_at = time.monotonic()

                    if is_stream:
                        req = client.build_request(
                            request.method, url, headers=headers, content=body
                        )
                        resp = await client.send(req, stream=True)
                        stats["last_status"] = resp.status_code

                        if resp.status_code not in RETRYABLE_STATUS:
                            if 200 <= resp.status_code < 300:
                                stats["total_success"] += 1
                                stats["consecutive_retries"] = 0
                                stats["last_error"] = None
                            else:
                                err_body = await resp.aread()
                                stats["last_error"] = err_body[:300].decode("utf-8", errors="replace")
                                resp_headers = clean_headers(resp.headers)
                                media = resp.headers.get("content-type", "application/json")
                                status_code = resp.status_code
                                await resp.aclose()
                                return Response(content=err_body, status_code=status_code, headers=resp_headers, media_type=media)

                            resp_headers = clean_headers(resp.headers)
                            media = resp.headers.get("content-type", "text/event-stream")
                            status_code = resp.status_code

                            async def gen():
                                try:
                                    async for chunk in resp.aiter_raw():
                                        yield chunk
                                finally:
                                    await resp.aclose()

                            return StreamingResponse(
                                gen(),
                                status_code=status_code,
                                headers=resp_headers,
                                media_type=media,
                            )

                        err_preview = (await resp.aread())[:300].decode("utf-8", errors="replace")
                        wait = compute_wait(attempt, resp.headers.get("retry-after"))
                        status_note = f"HTTP {resp.status_code}: {err_preview}"
                        await resp.aclose()
                    else:
                        resp = await client.request(
                            request.method, url, headers=headers, content=body
                        )
                        stats["last_status"] = resp.status_code

                        if resp.status_code not in RETRYABLE_STATUS:
                            if 200 <= resp.status_code < 300:
                                stats["total_success"] += 1
                                stats["consecutive_retries"] = 0
                                stats["last_error"] = None
                            else:
                                stats["last_error"] = resp.content[:300].decode("utf-8", errors="replace")
                            return Response(
                                content=resp.content,
                                status_code=resp.status_code,
                                headers=clean_headers(resp.headers),
                                media_type=resp.headers.get("content-type"),
                            )

                        err_preview = resp.content[:300].decode("utf-8", errors="replace")
                        wait = compute_wait(attempt, resp.headers.get("retry-after"))
                        status_note = f"HTTP {resp.status_code}: {err_preview}"
                finally:
                    stats["in_flight"] -= 1
        except httpx.HTTPError as exc:
            if stats["queued"] > 0:
                stats["queued"] -= 1
            wait = compute_wait(attempt, None)
            status_note = f"{type(exc).__name__}: {exc}"

        attempt += 1
        stats["total_retries"] += 1
        stats["consecutive_retries"] += 1
        stats["last_error"] = status_note[:300]
        stats["last_retry_wait_sec"] = round(wait, 1)

        if MAX_ATTEMPTS and attempt >= MAX_ATTEMPTS:
            return JSONResponse(
                status_code=503,
                content={
                    "error": {
                        "message": f"Proxy gave up after {attempt} attempts: {status_note}",
                        "type": "proxy_max_attempts",
                    }
                },
            )

        print(
            f"[proxy] {model or '-'} {status_note[:180]} on /{path}; retry #{attempt} in {wait:.1f}s",
            flush=True,
        )
        await asyncio.sleep(wait)
