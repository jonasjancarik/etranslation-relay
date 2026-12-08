"""The eTranslation REST v2 API: building requests, sending them, reading callbacks."""

from __future__ import annotations

import base64
import binascii
import hashlib
import hmac
import json
import logging
from dataclasses import dataclass
from typing import Any

import httpx

from .config import Settings
from .store import Job

log = logging.getLogger(__name__)

QUOTA_EXCEEDED = -11200
TRANSLATION_TIMEOUT = -50000

# Codes that describe a temporary problem on eTranslation's side; the same
# request may succeed later. Every other negative code means the request itself
# is wrong and will fail again.
RETRYABLE_CODES = frozenset({
    QUOTA_EXCEEDED,
    -40000, -40001, -40002, -40003, -40004, -40005,  # translation backend
    TRANSLATION_TIMEOUT,
    -70001, -70004, -70005,  # could not reach our callback
    -90001, -90002, -90005,  # unknown, internal and cache errors
})


def callback_token(secret: str, job_id: str) -> str:
    return hmac.new(secret.encode(), job_id.encode(), hashlib.sha256).hexdigest()


def token_matches(secret: str, job_id: str, token: str) -> bool:
    return hmac.compare_digest(callback_token(secret, job_id), token)


def callback_base(settings: Settings, job_id: str) -> str:
    return f"{settings.public_url}/callback/{job_id}/{callback_token(settings.secret, job_id)}"


def build_payload(settings: Settings, job: Job) -> dict[str, Any]:
    base = callback_base(settings, job.id)
    caller: dict[str, str] = {"externalReference": job.id}
    if settings.caller_username:
        caller["username"] = settings.caller_username
    payload: dict[str, Any] = {
        "callerInformation": caller,
        "sourceLanguage": job.source,
        "targetLanguages": [job.target],
        "domain": job.domain,
        "notifications": {"failure": {"http": f"{base}/failure"}},
        "deliveries": {"http": f"{base}/delivery"},
    }
    if job.mode == "text":
        payload["textToTranslate"] = job.text
    else:
        payload["documentToTranslate"] = {"document": {
            "content": base64.b64encode(job.text.encode("utf-8")).decode("ascii"),
            "format": "txt",
            "filename": f"{job.id}.txt",
        }}
    return payload


@dataclass(frozen=True)
class Submission:
    request_id: int | None = None
    error_code: int | None = None
    message: str = ""
    retryable: bool = False

    @property
    def ok(self) -> bool:
        return self.request_id is not None


def _number(value: Any) -> int | None:
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value
    if isinstance(value, str):
        try:
            return int(value.strip())
        except ValueError:
            return None
    return None


def read_submission(status: int, body: str) -> Submission:
    """Turn askTranslate's answer into a request ID or an error.

    A valid request returns a positive request ID; an invalid one a negative
    error code, either as the whole body or inside a JSON object.
    """
    try:
        data: Any = json.loads(body)
    except ValueError:
        data = body
    code = _number(data)
    message = ""
    if isinstance(data, dict):
        for key in ("requestId", "errorCode", "code"):
            code = _number(data.get(key))
            if code is not None:
                break
        message = str(data.get("errorMessage") or data.get("message") or "")
    if code is not None and code > 0 and status < 400:
        return Submission(request_id=code)
    if code is not None and code < 0:
        return Submission(error_code=code, message=message or f"eTranslation error {code}",
                          retryable=code in RETRYABLE_CODES)
    if status in (401, 403):
        return Submission(message=f"eTranslation refused the credentials (HTTP {status})",
                          retryable=True)
    snippet = body[:200].replace("\n", " ")
    return Submission(message=f"Unexpected answer from eTranslation (HTTP {status}): {snippet}",
                      retryable=status >= 500 or status == 429)


def decode_delivery(job: Job, body: dict[str, Any]) -> str:
    """The translated text from a delivery callback.

    Snippets come back as plain text; documents as the base64-encoded file.
    """
    value = body.get("translatedText")
    if value is None:
        value = body.get("result")
    if not isinstance(value, str):
        raise ValueError("the callback has no translatedText or result")
    if job.mode == "text" or "translatedText" in body:
        return value
    try:
        raw = base64.b64decode(value, validate=True)
    except (binascii.Error, ValueError):
        raise ValueError("the translated document is not valid base64") from None
    try:
        return raw.decode("utf-8-sig")
    except UnicodeDecodeError:
        raise ValueError("the translated document is not UTF-8 text") from None


class Client:
    def __init__(self, settings: Settings, http: httpx.AsyncClient):
        self._settings = settings
        self._http = http
        self._auth = (settings.app_name, settings.password)

    async def ask_translate(self, payload: dict[str, Any]) -> Submission:
        try:
            response = await self._http.post(
                f"{self._settings.api_base}/askTranslate", json=payload,
                auth=self._auth, timeout=60)
        except httpx.HTTPError as exc:
            return Submission(message=f"Could not reach eTranslation: {exc.__class__.__name__}",
                              retryable=True)
        return read_submission(response.status_code, response.text)

    async def get_domains(self) -> Any:
        response = await self._http.get(
            f"{self._settings.api_base}/getDomains", auth=self._auth, timeout=30)
        response.raise_for_status()
        return response.json()
