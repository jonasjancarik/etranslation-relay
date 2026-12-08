"""Sends queued jobs to eTranslation and handles their results."""

from __future__ import annotations

import asyncio
import logging
import time
from typing import Any

from .config import Settings
from .etranslation import (QUOTA_EXCEEDED, RETRYABLE_CODES, TRANSLATION_TIMEOUT, Client,
                           build_payload, decode_delivery)
from .store import Job, Store

log = logging.getLogger(__name__)

QUOTA_DELAY = 30.0
MAX_DELAY = 900.0


def retry_delay(attempts: int, code: int | None) -> float:
    if code == QUOTA_EXCEEDED:
        return QUOTA_DELAY
    return min(30.0 * 2 ** max(attempts - 1, 0), MAX_DELAY)


class Worker:
    def __init__(self, settings: Settings, store: Store, client: Client):
        self.settings = settings
        self.store = store
        self.client = client
        self.wake = asyncio.Event()

    async def run(self, interval: float = 2.0) -> None:
        while True:
            try:
                await self.tick()
            except Exception:
                log.exception("worker tick failed")
            try:
                await asyncio.wait_for(self.wake.wait(), timeout=interval)
            except TimeoutError:
                pass
            self.wake.clear()

    async def tick(self, now: float | None = None) -> None:
        now = time.time() if now is None else now
        for job in self.store.expired(now - self.settings.result_timeout):
            self._retry_or_fail(job, TRANSLATION_TIMEOUT,
                                f"No result from eTranslation within {self.settings.result_timeout:.0f} s",
                                now)
        free = self.settings.max_active - self.store.count("submitted")
        if free <= 0:
            return
        for job in self.store.due(now, free):
            await self.submit(job, now)

    async def submit(self, job: Job, now: float) -> None:
        if not self.store.mark_sending(job.id, now):
            return
        result = await self.client.ask_translate(build_payload(self.settings, job))
        if result.ok:
            self.store.set_request_id(job.id, result.request_id)  # type: ignore[arg-type]
            log.info("job %s sent as eTranslation request %s", job.id, result.request_id)
            return
        current = self.store.get(job.id)
        if current is None:
            return
        if result.retryable:
            self._retry_or_fail(current, result.error_code, result.message, now)
        else:
            self.store.fail(job.id, result.error_code, result.message, now)
            log.warning("job %s rejected: %s", job.id, result.message)

    def _retry_or_fail(self, job: Job, code: int | None, message: str, now: float) -> None:
        # A full quota is not the job's fault, so it does not use up an attempt.
        counts = code != QUOTA_EXCEEDED
        if counts and job.attempts >= self.settings.max_attempts:
            self.store.fail(job.id, code, f"{message} (gave up after {job.attempts} attempts)", now)
            log.warning("job %s failed: %s", job.id, message)
            return
        if not counts:
            self.store.refund_attempt(job.id)
        retry_at = now + retry_delay(job.attempts, code)
        if self.store.requeue(job.id, retry_at, code, message):
            log.info("job %s will be retried in %.0f s: %s", job.id, retry_at - now, message)

    # Callbacks from eTranslation.

    def delivered(self, job: Job, body: dict[str, Any]) -> None:
        if job.final:
            return
        request_id = body.get("requestId")
        if isinstance(request_id, int) and job.request_id is None:
            self.store.set_request_id(job.id, request_id)
        try:
            text = decode_delivery(job, body)
        except ValueError as exc:
            self.store.fail(job.id, None, f"Unreadable result from eTranslation: {exc}")
            log.warning("job %s: unreadable delivery: %s", job.id, exc)
            return
        if self.store.complete(job.id, text):
            log.info("job %s translated", job.id)

    def failed(self, job: Job, body: dict[str, Any]) -> None:
        if job.final:
            return
        request_id = body.get("requestId")
        if job.request_id is not None and isinstance(request_id, int) and request_id != job.request_id:
            return  # a late answer to an earlier attempt
        code = body.get("errorCode")
        code = code if isinstance(code, int) else None
        message = str(body.get("errorMessage") or f"eTranslation error {code}")
        if code in RETRYABLE_CODES and job.status == "submitted":
            self._retry_or_fail(job, code, message, time.time())
        else:
            self.store.fail(job.id, code, message)
            log.warning("job %s failed: %s", job.id, message)
        self.wake.set()
