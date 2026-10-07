# Deployment boundary

The application currently runs locally. No domain, DNS, paid hosting, or cloud deployment is configured by this repository.

## Target private deployment

1. Cloudflare serves/protects the web entry point with an Access policy limited to approved users.
2. A private origin server runs the Rust HTTP process, Python workers, and persistent storage. A Cloudflare Tunnel connects the origin without requiring a public inbound application port.
3. The origin validates authenticated identity, enforces authorization and rate limits, and keeps provider credentials server-side. A shared static bearer token is useful for local development but is not multi-user account management.
4. Background ingestion and models run on supervised workers. Large numerical jobs must not run inside a frontend request or rely on the current bounded subprocess bridge for long-running execution.

The current Rust-to-Python subprocess design cannot be deployed unchanged as a Cloudflare Worker. Keep numerical compute on the origin initially; use Workers only for suitable edge functions if needed. This is an architectural recommendation, not a benchmarked hosting-price estimate.

## Required before exposing the origin

- HTTPS and Access policy tested from an unauthorized browser; origin bypass prevented.
- Production authentication/authorization, request limits, CORS review, CSRF review where cookies are introduced, token rotation, redacted logs and dependency checks.
- Persistent volume, consistent SQLite backups and a tested restoration procedure. Do not copy a live SQLite file without its transactional backup mechanism. Multiple writers/hosts require a reviewed shared-database design rather than copying databases between machines.
- Supervised API/worker processes, health and dependency monitoring, job leases, controlled retries and clear stale-data indicators.
- Actual monthly spending enforcement before any paid provider calls; operational request caps are not monetary caps.
- Verification of provider rights and allowed retention/display for the intended deployment. Public endpoints alone do not authorize commercial reuse.

## Sources

- [Cloudflare Tunnel](https://developers.cloudflare.com/tunnel/) describes outbound connectivity to origin services.
- [Worker limits](https://developers.cloudflare.com/workers/platform/limits/) define edge runtime constraints.
- [Worker secrets](https://developers.cloudflare.com/workers/configuration/secrets/) describes protected configuration for Worker code. Origin secrets must be configured separately.
