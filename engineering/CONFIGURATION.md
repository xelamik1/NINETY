# Configuration and credentials

Settings come from the server process environment. Copying `.env.example` to `.env` alone does **not** load it. Use a process manager or explicitly set environment variables before launching. Never place keys in frontend JavaScript, screenshots, commits, or request URLs.

## Private key file

An optional JSON file outside the checkout can hold provider credentials:

```json
{
  "OPENAI_API_KEY": "",
  "ANTHROPIC_API_KEY": "",
  "DEEPSEEK_API_KEY": "",
  "ODDS_API_KEY": ""
}
```

Enter values locally in an editor, not in chat. Set `NINETY_SECRET_FILE` to its absolute path. In PowerShell, for example:

```powershell
$env:NINETY_SECRET_FILE = 'C:\Private\ninety-secrets.json'
python -m ninety.cli providers
```

Create that directory/file yourself in a private, non-shared location. On Windows restrict file access to your user and the intended service account; the app does not configure or verify Windows ACLs. On Unix the loader rejects group/other access; use mode 600. Do not put the file in a shared sync directory. File size and key names are restricted. Environment variables for individual keys override the file, including blank values.

The status endpoint exposes only configured/not-configured flags, never key values or file contents. These credentials are currently **stored configuration only**; no paid-model transport exists. The provider JSON file does not configure the Rust HTTP bearer token.

## Operational settings

| Setting | Default | Meaning |
| --- | --- | --- |
| `NINETY_DB` | `runtime/ninety.sqlite3` | Local durable SQLite store |
| `NINETY_PYTHON` | `python` | Python executable used by Rust |
| `NINETY_BIND` | `127.0.0.1:8090` | HTTP listener |
| `NINETY_API_TOKEN` | unset | HTTP bearer secret; required for non-loopback binding |
| `NINETY_NETWORK_ENABLED` | `false` | Permit free public collection when explicitly requested |
| `NINETY_HTTP_TIMEOUT_SECONDS` | `10` | Per-request timeout, range 1–20 seconds |
| `NINETY_REQUESTS_PER_PROVIDER_DAY` | `300` | Persistent local request ceiling per provider/UTC day |
| `NINETY_SLATE_TTL_SECONDS` | `120` | How long a saved slate remains fresh, range 15–3600 |

NBA and WNBA share the ESPN provider quota. Attempts count even when the provider fails. This is a local request ceiling, not a representation of provider-approved limits. There are no automatic network retries or continuous collection scheduler in this build. Refresh requires an explicit collection request and, for queued requests, a worker run. Choose new idempotency keys for intentional refreshes.

The monthly cost setting in `.env.example` is reserved configuration, **not an implemented paid-spend guard**. Paid execution must remain disabled until atomic reservations, token caps, reconciliation, and hard-stop tests exist.

## Hosting

Use the hosting platform's secret store or a restricted server secret file, with separate credentials for development and production. Cloudflare Worker secrets apply to code running in Workers; they do not automatically become environment variables on a separate Rust/Python origin server. Never commit `.dev.vars`, `.env`, private keys, raw databases, or backups. Pattern scanning supplements review but cannot guarantee the absence of secrets.

Reference: [Cloudflare secrets](https://developers.cloudflare.com/workers/configuration/secrets/).

## Brain store (roadmap P0.3)

| Setting | Where | Meaning |
|---|---|---|
| `NINETY_STORE` | env | `local` (default, SQLite mirror for tests/offline) or `supabase` |
| `NINETY_LOCAL_DB` | env | path of the local mirror, default `runtime/brain.sqlite3` |
| `SUPABASE_URL` | secret file or env | `https://<project-ref>.supabase.co` |
| `SUPABASE_SECRET_KEY` | secret file or env | server-only secret key (`sb_secret_...` or legacy service_role). Never in Git, the browser, or logs |
| `NINETY_AI_MONTHLY_CAP_USD` | env | hard monthly AI spend cap; `0` blocks paid calls (enforced from P6.1) |

Check the connection with `python -m ninety store-check`. It writes one row to `runs`, updates it, and reads it back.
