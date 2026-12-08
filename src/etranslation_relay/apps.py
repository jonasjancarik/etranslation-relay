"""The two HTTP apps: the private client API and the public callback receiver."""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import json
import time
from datetime import UTC, datetime
from typing import Annotated, Any, Literal
from urllib.parse import parse_qs

from fastapi import Depends, FastAPI, Header, HTTPException, Query, Request, Response
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field

from .config import Settings
from .etranslation import Client, token_matches
from .store import Job, Store
from .worker import Worker

MAX_WAIT = 120.0
MAX_TEXT = 5_000_000
DOMAINS_TTL = 3600.0


class Relay:
    """Everything the apps share."""

    def __init__(self, settings: Settings, store: Store, client: Client, worker: Worker):
        self.settings = settings
        self.store = store
        self.client = client
        self.worker = worker
        self._domains: tuple[float, Any] | None = None

    async def domains(self) -> Any:
        if self._domains and time.time() - self._domains[0] < DOMAINS_TTL:
            return self._domains[1]
        data = await self.client.get_domains()
        self._domains = (time.time(), data)
        return data

    async def wait_for(self, job_id: str, seconds: float) -> Job | None:
        deadline = time.monotonic() + min(max(seconds, 0.0), MAX_WAIT)
        job = self.store.get(job_id)
        while job is not None and not job.final and time.monotonic() < deadline:
            await asyncio.sleep(min(0.5, max(deadline - time.monotonic(), 0)))
            job = self.store.get(job_id)
        return job


def _time(value: float | None) -> str | None:
    return datetime.fromtimestamp(value, UTC).isoformat() if value else None


def job_json(job: Job) -> dict[str, Any]:
    error = None
    if job.error_message:
        error = {"code": job.error_code, "message": job.error_message}
    return {
        "id": job.id,
        "status": job.status,
        "source": job.source,
        "target": job.target,
        "domain": job.domain,
        "mode": job.mode,
        "translation": job.translation,
        "error": error,
        "attempts": job.attempts,
        "created_at": _time(job.created_at),
        "finished_at": _time(job.finished_at),
    }


def job_response(job: Job) -> JSONResponse:
    return JSONResponse(job_json(job), status_code=200 if job.final else 202)


class TranslationRequest(BaseModel):
    text: str = Field(min_length=1, max_length=MAX_TEXT)
    source: str = Field(pattern=r"^[A-Za-z]{2}$", description="Two-letter code, e.g. ZH")
    target: str = Field(pattern=r"^[A-Za-z]{2}$", description="Two-letter code, e.g. EN")
    domain: str = Field(default="GEN", pattern=r"^[A-Za-z0-9_]{1,32}$")
    mode: Literal["auto", "text", "document"] = "auto"
    wait: float = Field(default=0, ge=0, le=MAX_WAIT)


def cache_key(source: str, target: str, domain: str, mode: str, text: str) -> str:
    digest = hashlib.sha256()
    for part in (source, target, domain, mode, text):
        digest.update(part.encode("utf-8"))
        digest.update(b"\0")
    return digest.hexdigest()


def create_api(relay: Relay) -> FastAPI:
    app = FastAPI(title="eTranslation relay", version="0.1.0")

    def authorized(authorization: Annotated[str | None, Header()] = None) -> None:
        scheme, _, token = (authorization or "").partition(" ")
        valid = scheme.lower() == "bearer" and any(
            hmac.compare_digest(token.strip(), t) for t in relay.settings.api_tokens)
        if not valid:
            raise HTTPException(401, "Send a valid token as 'Authorization: Bearer <token>'.",
                                headers={"WWW-Authenticate": "Bearer"})

    auth = [Depends(authorized)]

    @app.get("/healthz")
    def health() -> dict[str, Any]:
        return {"status": "ok", "queued": relay.store.count("queued"),
                "submitted": relay.store.count("submitted")}

    @app.post("/v1/translations", dependencies=auth, status_code=202)
    async def translate(body: TranslationRequest) -> JSONResponse:
        source, target, domain = body.source.upper(), body.target.upper(), body.domain.upper()
        if source == target:
            raise HTTPException(422, "Source and target languages are the same.")
        mode = body.mode
        if mode == "auto":
            mode = "text" if len(body.text) <= relay.settings.snippet_max else "document"
        if mode == "text" and len(body.text) > relay.settings.snippet_max:
            raise HTTPException(
                422, f"Text mode takes at most {relay.settings.snippet_max} characters; "
                     "use mode 'auto' or 'document' for longer text.")
        key = cache_key(source, target, domain, mode, body.text)
        job = relay.store.find_reusable(key)
        if job is None:
            job = relay.store.create(cache_key=key, source=source, target=target,
                                     domain=domain, mode=mode, text=body.text)
            relay.worker.wake.set()
        if body.wait:
            job = await relay.wait_for(job.id, body.wait) or job
        return job_response(job)

    @app.get("/v1/translations/{job_id}", dependencies=auth)
    async def get_translation(job_id: str,
                              wait: Annotated[float, Query(ge=0, le=MAX_WAIT)] = 0) -> JSONResponse:
        job = await relay.wait_for(job_id, wait)
        if job is None:
            raise HTTPException(404, "No translation with this ID.")
        return job_response(job)

    @app.get("/v1/domains", dependencies=auth)
    async def domains() -> Any:
        try:
            return await relay.domains()
        except Exception as exc:
            raise HTTPException(502, f"eTranslation did not return its language list: "
                                     f"{exc.__class__.__name__}") from None

    return app


async def _read_body(request: Request) -> dict[str, Any]:
    raw = await request.body()
    try:
        data = json.loads(raw)
    except ValueError:
        # Fall back to a form body, in case a callback is not sent as JSON.
        form = parse_qs(raw.decode("utf-8", "replace"))
        data = {k: v[0] for k, v in form.items()}
        if "requestId" in data:
            try:
                data["requestId"] = int(data["requestId"])
            except ValueError:
                pass
        if "errorCode" in data:
            try:
                data["errorCode"] = int(data["errorCode"])
            except ValueError:
                pass
    if not isinstance(data, dict):
        raise HTTPException(400, "Expected a JSON object.")
    return data


def create_callbacks(relay: Relay) -> FastAPI:
    app = FastAPI(title="eTranslation relay callbacks", docs_url=None, redoc_url=None,
                  openapi_url=None)

    def job_for(job_id: str, token: str) -> Job:
        job = relay.store.get(job_id) if token_matches(relay.settings.secret, job_id, token) else None
        if job is None:
            raise HTTPException(404)
        return job

    @app.post("/callback/{job_id}/{token}/delivery", status_code=204)
    async def delivery(job_id: str, token: str, request: Request) -> Response:
        job = job_for(job_id, token)
        relay.worker.delivered(job, await _read_body(request))
        return Response(status_code=204)

    @app.post("/callback/{job_id}/{token}/failure", status_code=204)
    async def failure(job_id: str, token: str, request: Request) -> Response:
        job = job_for(job_id, token)
        relay.worker.failed(job, await _read_body(request))
        return Response(status_code=204)

    return app
