# eTranslation relay

A small self-hosted service that makes the European Commission's
[eTranslation](https://language-tools.ec.europa.eu/) machine translation easy to
call from scripts and other programs.

eTranslation's API never returns a translation in the response to your request.
It sends the result later to a public web address that you provide. That means
every program that wants a translation has to run a public web server. This
relay does that once for all of them. Your programs send text to the relay and
either wait for the translation in the same call or ask for it again later.

- Uses the current eTranslation REST v2 API (v1 was switched off on 31 October 2026).
- Text up to 5,000 characters is sent as a snippet. Longer text goes as a `.txt`
  document, so it can be as long as eTranslation's 20 MB document limit allows.
- The same text is never translated twice: repeated requests return the stored result.
- When eTranslation is busy or its limit of 50 open requests is reached, the
  relay waits and sends the request again.
- Python, one process, SQLite. It needs about 60 MB of memory.

## How it works

```
your program ──POST /v1/translations──▶ relay ──askTranslate──▶ eTranslation
your program ◀──translation (or job ID)── relay ◀──callback (HTTPS)── eTranslation
```

The relay listens on two ports:

| Port | Default | Who reaches it |
|---|---|---|
| Client API | 8795 | Your own programs. Keep it on a private network. |
| Callbacks | 8796 | eTranslation. This is the only port that has to be public. |

Each request carries its own callback address, signed with your secret, so a
callback cannot be forged for a job without knowing the secret.

## Who can use eTranslation

eTranslation is free for EU institutions, public sector bodies, small and
medium-sized enterprises (including self-employed people), academia,
non-governmental organisations and Digital Europe Programme projects based in
the EU or an associated country. Register for API credentials (an application
name and a password) at
<https://language-tools.ec.europa.eu/registerApiKey>.

## Setup

1. Copy `.env.example` to `.env` and fill in:
   - `ETR_APP_NAME` and `ETR_PASSWORD`: your eTranslation credentials.
   - `ETR_PUBLIC_URL`: the public HTTPS address that reaches the callback port.
   - `ETR_CALLBACK_SECRET`: `openssl rand -hex 32`
   - `ETR_API_TOKENS`: one or more tokens for your programs, `openssl rand -hex 24` each.
2. Start it with Docker:
   ```bash
   docker compose up -d --build
   ```
   or with [uv](https://docs.astral.sh/uv/):
   ```bash
   uv run --env-file .env etranslation-relay
   ```
3. Make the callback port reachable at `ETR_PUBLIC_URL`, for example with a
   Cloudflare Tunnel or a reverse proxy (see below).

Check that your credentials work and see which languages are available:

```bash
curl -H "Authorization: Bearer $TOKEN" http://localhost:8795/v1/domains
```

### Making the callbacks public

eTranslation only ever calls `POST <ETR_PUBLIC_URL>/callback/...`. Route that
address to the callback port, and nothing else.

With a Cloudflare Tunnel, add a public hostname that points to
`http://localhost:8796`. If the hostname sits behind Cloudflare Access, add a
bypass for it: eTranslation cannot sign in, so Access would block every result.

With nginx or Caddy, proxy `/callback/` on an HTTPS host to port 8796.

eTranslation calls back with the user agent `etranslation/2.0`, in case your
firewall filters by it.

## Using the API

Every call needs `Authorization: Bearer <token>`.

### Translate text

```bash
curl -X POST http://localhost:8795/v1/translations \
  -H "Authorization: Bearer $TOKEN" -H "Content-Type: application/json" \
  -d '{"text": "今天天气很好。", "source": "ZH", "target": "EN", "wait": 60}'
```

| Field | Required | Meaning |
|---|---|---|
| `text` | yes | The text to translate. |
| `source`, `target` | yes | Two-letter language codes. Simplified Chinese is `ZH`, traditional `ZT`. |
| `domain` | no | eTranslation engine: `GEN` (general text, default) or `SPD` (EU formal language), among others. Not every domain supports every language pair; `/v1/domains` lists them. |
| `wait` | no | Seconds to wait for the result, up to 120. Without it the call returns at once. |
| `mode` | no | `auto` (default), `text` or `document`. `auto` sends text up to 5,000 characters as a snippet and anything longer as a document. |

The answer is the job. It comes back with **200** when the job is finished and
**202** while the relay is still waiting for eTranslation:

```json
{
  "id": "0f6c1c1e9a8b4f1c9c3c7a1d2e4b5f60",
  "status": "done",
  "source": "ZH",
  "target": "EN",
  "domain": "GEN",
  "mode": "text",
  "translation": "The weather is very good today.",
  "error": null,
  "attempts": 1,
  "created_at": "2026-12-08T14:02:11.120000+00:00",
  "finished_at": "2026-12-08T14:02:15.480000+00:00"
}
```

`status` is one of:

- `queued`: waiting to be sent, or waiting to be sent again after a temporary problem.
- `submitted`: waiting for eTranslation's result.
- `done`: `translation` holds the result.
- `failed`: `error` says why, with eTranslation's error code when there is one.

Sending the same text, languages and domain again returns the same job instead
of translating it again. A failed job is not reused: sending its text again
starts a new attempt.

### Check on a job

```bash
curl -H "Authorization: Bearer $TOKEN" "http://localhost:8795/v1/translations/<id>?wait=30"
```

### Other endpoints

- `GET /v1/domains`: eTranslation's domains and language pairs (cached for an hour).
- `GET /healthz`: no token needed; shows how many jobs are queued and submitted.
- `GET /docs`: interactive API documentation.

## Security

- Only the callback port needs to be reachable from the internet, and only for
  `POST /callback/...`. The client API, `/healthz` and the API documentation are
  on the other port.
- Each callback address carries an HMAC-SHA256 signature of its job ID, made
  with `ETR_CALLBACK_SECRET`. The relay checks it before reading the request
  body and answers a wrong signature and an unknown job with the same 404.
- A result for a finished job is ignored, so a repeated or replayed callback
  cannot change a translation.
- Signatures are removed from the access log.
- The Docker image runs as an unprivileged user. `compose.yaml` adds a
  read-only filesystem, no Linux capabilities, `no-new-privileges`, memory and
  process limits, and binds both ports to `127.0.0.1`. The job database lives
  in the `relay-data` volume and is readable only by the relay's user.

## Retries and limits

- A full quota (error `-11200`) makes the relay wait 30 seconds and try again.
  That does not count as a failed attempt.
- Temporary eTranslation errors, network errors and results that do not arrive
  within `ETR_RESULT_TIMEOUT` (one hour by default) are retried with growing
  delays, up to `ETR_MAX_ATTEMPTS` times.
- Errors that mean the request itself is wrong, such as an unsupported language
  pair, fail the job at once.
- At most `ETR_MAX_ACTIVE` requests (40 by default) wait at eTranslation at the
  same time; eTranslation's own limit is 50.

## Development

```bash
uv sync
uv run pytest
```

The tests use a fake eTranslation and need no credentials or network access.

## Licence

MIT. eTranslation is a service of the European Commission; this project is not
affiliated with it.
