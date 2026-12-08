import asyncio
import base64
import json

import httpx
import pytest

from etranslation_relay import PortRouter
from etranslation_relay.apps import Relay, create_api, create_callbacks
from etranslation_relay.config import ConfigError, Settings
from etranslation_relay.etranslation import Client, callback_token, read_submission
from etranslation_relay.store import Store
from etranslation_relay.worker import Worker

TOKEN = "client-token"
AUTH = {"Authorization": f"Bearer {TOKEN}"}


class FakeETranslation:
    """Answers askTranslate with the next queued answer and records requests."""

    def __init__(self):
        self.sent = []
        self.answers = []
        self.next_id = 1000

    def handler(self, request: httpx.Request) -> httpx.Response:
        assert request.headers["authorization"].startswith("Basic ")
        if request.url.path.endswith("/getDomains"):
            return httpx.Response(200, json=[{"domain": "GEN", "languagePairs": ["ZH-EN-GLS"]}])
        self.sent.append(json.loads(request.content))
        if self.answers:
            status, body = self.answers.pop(0)
            return httpx.Response(status, content=body)
        self.next_id += 1
        return httpx.Response(200, json={"requestId": self.next_id})


@pytest.fixture
def env(tmp_path):
    settings = Settings(app_name="app", password="pw", public_url="https://cb.example",
                        secret="s" * 40, api_tokens=(TOKEN,), db_path=str(tmp_path / "r.db"),
                        snippet_max=20, max_attempts=2)
    fake = FakeETranslation()
    http = httpx.AsyncClient(transport=httpx.MockTransport(fake.handler))
    store = Store(settings.db_path)
    client = Client(settings, http)
    worker = Worker(settings, store, client)
    relay = Relay(settings, store, client, worker)
    api = httpx.AsyncClient(transport=httpx.ASGITransport(create_api(relay)), base_url="http://api")
    callbacks = httpx.AsyncClient(transport=httpx.ASGITransport(create_callbacks(relay)),
                                  base_url="http://cb")
    yield settings, fake, store, worker, api, callbacks
    store.close()


def run(coro):
    return asyncio.run(coro)


def callback_path(settings, job_id, kind):
    return f"/callback/{job_id}/{callback_token(settings.secret, job_id)}/{kind}"


def test_snippet_round_trip_and_cache(env):
    settings, fake, store, worker, api, callbacks = env

    async def scenario():
        r = await api.post("/v1/translations", headers=AUTH,
                           json={"text": "你好", "source": "zh", "target": "en"})
        assert r.status_code == 202 and r.json()["status"] == "queued"
        job_id = r.json()["id"]

        await worker.tick()
        payload = fake.sent[0]
        assert payload["textToTranslate"] == "你好"
        assert payload["sourceLanguage"] == "ZH" and payload["targetLanguages"] == ["EN"]
        assert payload["deliveries"]["http"] == "https://cb.example" + callback_path(settings, job_id, "delivery")
        assert payload["callerInformation"]["externalReference"] == job_id

        r = await callbacks.post(callback_path(settings, job_id, "delivery"),
                                 json={"requestId": 1001, "targetLanguage": "EN", "result": "Hello"})
        assert r.status_code == 204
        # eTranslation may deliver twice; the second one changes nothing.
        r = await callbacks.post(callback_path(settings, job_id, "delivery"),
                                 json={"requestId": 1001, "result": "Other"})
        assert r.status_code == 204

        r = await api.get(f"/v1/translations/{job_id}", headers=AUTH)
        assert r.status_code == 200
        assert r.json()["translation"] == "Hello" and r.json()["status"] == "done"

        r = await api.post("/v1/translations", headers=AUTH,
                           json={"text": "你好", "source": "ZH", "target": "EN"})
        assert r.status_code == 200 and r.json()["id"] == job_id
        await worker.tick()
        assert len(fake.sent) == 1

    run(scenario())


def test_long_text_goes_as_document(env):
    settings, fake, store, worker, api, callbacks = env
    text = "第一段。\n\n第二段很长很长很长很长很长很长很长。"

    async def scenario():
        job_id = (await api.post("/v1/translations", headers=AUTH,
                                 json={"text": text, "source": "ZH", "target": "EN"})).json()["id"]
        await worker.tick()
        document = fake.sent[0]["documentToTranslate"]["document"]
        assert document["format"] == "txt"
        assert base64.b64decode(document["content"]).decode() == text
        english = "First paragraph.\n\nSecond paragraph is very long."
        await callbacks.post(callback_path(settings, job_id, "delivery"),
                             json={"requestId": 1001, "outputFormat": "txt",
                                   "result": base64.b64encode(("﻿" + english).encode()).decode()})
        assert store.get(job_id).translation == english

    run(scenario())


def test_full_quota_waits_without_using_an_attempt(env):
    settings, fake, store, worker, api, callbacks = env
    fake.answers.append((200, "-11200"))

    async def scenario():
        job_id = (await api.post("/v1/translations", headers=AUTH,
                                 json={"text": "你好", "source": "ZH", "target": "EN"})).json()["id"]
        t0 = store.get(job_id).created_at
        await worker.tick(now=t0)
        job = store.get(job_id)
        assert job.status == "queued" and job.attempts == 0 and job.next_attempt_at == t0 + 30
        await worker.tick(now=t0 + 10)
        assert len(fake.sent) == 1
        await worker.tick(now=t0 + 31)
        assert store.get(job_id).status == "submitted"

    run(scenario())


def test_rejected_request_fails_at_once(env):
    settings, fake, store, worker, api, callbacks = env
    fake.answers.append((400, json.dumps({"errorCode": -10701,
                                          "errorMessage": "INVALID_LANGUAGE_PAIR_FOR_DOMAIN"})))

    async def scenario():
        job_id = (await api.post("/v1/translations", headers=AUTH,
                                 json={"text": "hello", "source": "EN", "target": "ZH",
                                       "domain": "ECB"})).json()["id"]
        await worker.tick()
        body = (await api.get(f"/v1/translations/{job_id}", headers=AUTH)).json()
        assert body["status"] == "failed"
        assert body["error"] == {"code": -10701, "message": "INVALID_LANGUAGE_PAIR_FOR_DOMAIN"}
        # A failed job is not reused: asking again creates a new one.
        again = (await api.post("/v1/translations", headers=AUTH,
                                json={"text": "hello", "source": "EN", "target": "ZH",
                                      "domain": "ECB"})).json()
        assert again["id"] != job_id

    run(scenario())


def test_failure_callback_retries_then_gives_up(env):
    settings, fake, store, worker, api, callbacks = env

    async def scenario():
        job_id = (await api.post("/v1/translations", headers=AUTH,
                                 json={"text": "你好", "source": "ZH", "target": "EN"})).json()["id"]
        await worker.tick(now=store.get(job_id).created_at)
        await callbacks.post(callback_path(settings, job_id, "failure"),
                             json={"requestId": 1001, "errorCode": -50000,
                                   "errorMessage": "TRANSLATION_TIMEOUT"})
        assert store.get(job_id).status == "queued"
        await worker.tick(now=store.get(job_id).next_attempt_at)
        assert store.get(job_id).request_id == 1002
        # A late failure for the first attempt is ignored.
        await callbacks.post(callback_path(settings, job_id, "failure"),
                             json={"requestId": 1001, "errorCode": -50000, "errorMessage": "x"})
        assert store.get(job_id).status == "submitted"
        await callbacks.post(callback_path(settings, job_id, "failure"),
                             json={"requestId": 1002, "errorCode": -50000,
                                   "errorMessage": "TRANSLATION_TIMEOUT"})
        job = store.get(job_id)
        assert job.status == "failed" and "gave up after 2 attempts" in job.error_message

    run(scenario())


def test_missing_callback_is_retried_after_the_timeout(env):
    settings, fake, store, worker, api, callbacks = env

    async def scenario():
        job_id = (await api.post("/v1/translations", headers=AUTH,
                                 json={"text": "你好", "source": "ZH", "target": "EN"})).json()["id"]
        t0 = store.get(job_id).created_at
        await worker.tick(now=t0)
        await worker.tick(now=t0 + settings.result_timeout + 1)
        job = store.get(job_id)
        assert job.status == "queued" and job.error_code == -50000

    run(scenario())


def test_callbacks_need_the_right_token(env):
    settings, fake, store, worker, api, callbacks = env

    async def scenario():
        job_id = (await api.post("/v1/translations", headers=AUTH,
                                 json={"text": "你好", "source": "ZH", "target": "EN"})).json()["id"]
        r = await callbacks.post(f"/callback/{job_id}/{'0' * 64}/delivery", json={"result": "x"})
        assert r.status_code == 404
        assert store.get(job_id).status == "queued"

    run(scenario())


def test_api_needs_a_token_and_checks_input(env):
    settings, fake, store, worker, api, callbacks = env

    async def scenario():
        r = await api.post("/v1/translations", json={"text": "x", "source": "ZH", "target": "EN"})
        assert r.status_code == 401
        r = await api.post("/v1/translations", headers={"Authorization": "Bearer wrong"},
                           json={"text": "x", "source": "ZH", "target": "EN"})
        assert r.status_code == 401
        r = await api.post("/v1/translations", headers=AUTH,
                           json={"text": "x", "source": "EN", "target": "en"})
        assert r.status_code == 422
        r = await api.post("/v1/translations", headers=AUTH,
                           json={"text": "x" * 21, "source": "ZH", "target": "EN", "mode": "text"})
        assert r.status_code == 422
        assert (await api.get("/healthz")).json()["status"] == "ok"
        assert (await api.get("/v1/domains", headers=AUTH)).json()[0]["domain"] == "GEN"

    run(scenario())


def test_wait_returns_the_translation_when_it_arrives(env):
    settings, fake, store, worker, api, callbacks = env

    async def scenario():
        async def deliver_soon():
            while not fake.sent:
                await worker.tick()
                await asyncio.sleep(0.05)
            job_id = fake.sent[0]["callerInformation"]["externalReference"]
            await callbacks.post(callback_path(settings, job_id, "delivery"),
                                 json={"requestId": 1001, "result": "Hello"})

        task = asyncio.create_task(deliver_soon())
        r = await api.post("/v1/translations", headers=AUTH,
                           json={"text": "你好", "source": "ZH", "target": "EN", "wait": 5})
        await task
        assert r.status_code == 200 and r.json()["translation"] == "Hello"

    run(scenario())


def test_read_submission_shapes():
    assert read_submission(200, '{"requestId": 845201}').request_id == 845201
    assert read_submission(200, "845201").request_id == 845201
    quota = read_submission(200, "-11200")
    assert quota.error_code == -11200 and quota.retryable
    assert not read_submission(400, '{"errorCode": -10803}').retryable
    assert read_submission(401, "").retryable
    assert read_submission(503, "<html>").retryable


def test_port_router_sends_each_port_to_its_app():
    seen = []

    def app(name):
        async def asgi(scope, receive, send):
            seen.append(name)
        return asgi

    router = PortRouter({1: app("api"), 2: app("callbacks")})
    run(router({"type": "http", "server": ("0.0.0.0", 2)}, None, None))
    assert seen == ["callbacks"]


def test_settings_from_env():
    env = {"ETR_APP_NAME": "a", "ETR_PASSWORD": "p", "ETR_PUBLIC_URL": "https://x/",
           "ETR_CALLBACK_SECRET": "s" * 32, "ETR_API_TOKENS": "t1, t2"}
    settings = Settings.from_env(env)
    assert settings.public_url == "https://x" and settings.api_tokens == ("t1", "t2")
    with pytest.raises(ConfigError):
        Settings.from_env({**env, "ETR_CALLBACK_SECRET": "short"})
    with pytest.raises(ConfigError):
        Settings.from_env({**env, "ETR_CALLBACK_PORT": "8795"})


def test_access_log_hides_callback_signatures():
    import logging
    from etranslation_relay import RedactCallbackTokens

    record = logging.LogRecord("uvicorn.access", logging.INFO, "", 0, '%s - "%s %s HTTP/%s" %d',
                               ("1.2.3.4:5", "POST", "/callback/abc123/" + "f" * 64 + "/delivery", "1.1", 204), None)
    RedactCallbackTokens().filter(record)
    assert record.getMessage() == '1.2.3.4:5 - "POST /callback/abc123/<redacted>/delivery HTTP/1.1" 204'
