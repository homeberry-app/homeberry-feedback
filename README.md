# Private feedback intake

This is a small, independently runnable **private** companion for the native feedback outbox. It is not the public relay, a household Hub API, or a storage backend for workspace content. The intake runs on Python 3.11+ on macOS/Linux; automatic enrollment additionally uses the pinned cryptography and CBOR packages in requirements.txt. No credentials are included in this repository.

## What works

The iOS Settings → Feedback & Ideas flow saves text reports with stable UUIDs, optional explicitly enabled app details, local receipt history, and a Share a Copy fallback. Protected atomic files survive app termination and are excluded from backups. Foreground delivery retries with backoff; a queued intake receipt remains pending until a `sent` receipt arrives (for App Attest enrolled `attest:` clients, private Linear `issueURL` values are omitted from HTTP responses, returning only opaque `id` and `status`; legacy manually provisioned principals retain `issueURL`). No pages, profiles, photos, logs, or household credentials are attached.

The loopback HTTP intake authenticates per-device feedback tokens, bounds input and pending queue size, rate limits each principal, and durably acknowledges an SQLite FULL/WAL commit. A report UUID and payload hash cannot be reused with different content or a different principal. Each accepted report gets a server-generated UUID v4 for its Linear issue, committed before any outbound call. The worker reconciles that ID before creating, including after a lost reply or restart, and always reuses it. It refuses a recovered issue outside the configured team/project. Delivered payloads are removed; minimal hash/identity/issue receipts remain for deduplication. The app retains the user's own local copy until deletion.

## Tests

```sh
python3 -m venv /tmp/prism-feedback-tests
/tmp/prism-feedback-tests/bin/pip install -r apps/feedback/requirements.txt
/tmp/prism-feedback-tests/bin/python -m unittest discover -s apps/feedback -v
```

Tests use temporary databases and a local HTTP fixture; they never call live Linear. Native `FeedbackOutboxTests` cover reopen/retry, UUID conflicts, invalid receipts, opt-in metadata and HTTPS configuration boundaries. The service catches GraphQL errors even for HTTP 200, rejects redirects and caps upstream responses.

## Deployment checklist

1. Create a narrowly scoped Linear runtime credential for the **personal** workspace, with read/create issue access to the target team. Store it in an owner-only file outside Git. Do not paste it into chat, the iOS app, Terraform variables/state, or the public relay. OAuth bearer tokens need the `Bearer ` prefix in that file; personal API keys do not. Use AWS Secrets Manager with a feedback-specific role when deploying there.
2. Enable personal team Triage if available, or deliberately select a Backlog state. Copy the team, Prism project, intake state and Feedback label UUIDs. The service preflight verifies destination membership/state and support for caller-supplied issue IDs. It does not silently route to a default team or status.
3. Provide a trusted HTTPS endpoint reverse-proxying **only** this loopback service. Do not disable TLS validation. For deployment, bound connection concurrency/body/header sizes and redact Authorization/body logging at the proxy. Do not expose the Python listener directly to the internet. TLS/DNS/proxy deployment is intentionally not provisioned here.
4. Provision separate feedback-only credentials for each phone, storing files outside Git:

```sh
python3 apps/feedback/provision.py --endpoint https://YOUR-FEEDBACK-HOST \
  --principal phone-one --tokens /PRIVATE/PATH/feedback-tokens.json \
  --setup /PRIVATE/PATH/phone-one-setup.txt
```

   This legacy provisioning path is for builds through 52. Build 53 removes the manual code UI and uses automatic App Attest enrollment described below. The legacy setup code contains a feedback-only bearer token. Credentials remain device-only in Keychain, separate from Hub/sharing keys. Pending feedback prevents switching an existing connection to another endpoint. Changing a principal's token requires restarting the service; keep the principal stable to retain ownership of receipts.
5. Start the worker/intake, using paths rather than secret values in the environment:

```sh
FEEDBACK_TOKEN_FILE=/PRIVATE/PATH/feedback-tokens.json \
LINEAR_TOKEN_FILE=/PRIVATE/PATH/linear-token.txt \
LINEAR_TEAM_ID=TEAM_UUID LINEAR_PROJECT_ID=PROJECT_UUID \
LINEAR_STATE_ID=TRIAGE_OR_BACKLOG_UUID LINEAR_LABEL_ID=FEEDBACK_LABEL_UUID \
python3 apps/feedback/service.py --data /PRIVATE/PATH/feedback-data
```

   Defaults to 127.0.0.1:8795 and logs the actual bound host and port on startup. Secret files must be owner-only. The data directory should be on encrypted local storage with restricted ownership. Normal service logs do not include content, credentials, or upstream errors. Configure service supervision separately for production.
6. Submit one explicit test report from each phone. Confirm its receipt/issue, interrupt connectivity, retry, and verify no duplicate. Then enable the scoped agent workflow described below.

## Linear agent triage

Use a native Linear Agent Loop if the personal workspace supports it. Trigger only on new issues in the Prism project, intake state, and Feedback label. Preserve originals and keep the result reviewable. Suggested instructions are in `triage-prompt.txt`. Do not enable coding/deployment tools, repository modifications, deletion, or automatic rejection. No Loop has been created by this implementation; workspace availability/permissions must be verified through Linear's UI. This chat connector is not an unattended runtime credential.

Official references: [GraphQL authentication/errors](https://linear.app/developers/graphql), [IssueCreateInput UUID v4 field](https://studio.apollographql.com/public/Linear-API/variant/current/schema/reference/inputs/IssueCreateInput), [native agent Loops](https://linear.app/docs/loops).

## Deliberate limits

Text only for this first slice; screenshots need an explicit preview/redaction and authenticated upload path. No public anonymous intake, accounts, background delivery guarantee, production autoscaling or custom AI worker. Local tests verify retry semantics against controlled Linear fixtures; live credentials, destination preflight, HTTPS route, real two-phone issue delivery and native agent Loop execution remain unverified until activation. Do not present queued/local feedback as delivered to Linear.

## Deployment checks and outage behavior

With the same secret-file paths and destination environment variables, run `python3 apps/feedback/service.py --data /PRIVATE/PATH/feedback-data --check` before enabling phone delivery. This verifies the live destination without starting a listener or creating an issue. Failure is reported without credential/upstream details. This check requires Linear connectivity.

Normal startup can accept durable feedback even when Linear is offline. The worker retries destination preflight with bounded backoff before releasing any queued report. Invalid destinations never receive reports; operators must correct configuration and restart. A runtime Linear outage leaves reports queued for retry. Local storage errors no longer permanently terminate the delivery worker.

`GET /healthz` on loopback returns only `{"status":"ready"}` or `{"status":"unavailable"}`. It checks local database readability, **not** successful Linear delivery or disk write capacity. Keep it local to the supervisor/proxy; it contains no report count, user content or credential details. Monitor actual delivery separately with an explicit test submission during activation. Duplicate tokens across device principals are rejected at startup and provisioning.

The initial service-only milestone shipped with build 52. The current deployment and enrollment status is documented below.

## Current endpoints & TestFlight cohort capacity

- **Configured client endpoints (`apps/ios/project.yml`):** `PRISM_FEEDBACK_ENDPOINT` defaults to `https://feedback-staging.homeberry.app` for `Debug`/`Demo` builds (`PRISM_APP_ATTEST_ENVIRONMENT=development`) and `https://feedback.homeberry.app` for `Release` builds (`PRISM_APP_ATTEST_ENVIRONMENT=production`).
- **Configurable TestFlight cohort quotas (defaults raised in Build 252):**
  - `FEEDBACK_HOURLY_CHALLENGES` (default `500`)
  - `FEEDBACK_DAILY_ENROLLMENTS` (default `200`)
  - `FEEDBACK_MAX_DEVICES` (default `2500`)
  - `FEEDBACK_DAILY_ENROLLED_REPORTS` (default `500`; per-device cap remains `10`/day)

## Live development status (November 22, 2026 — historical dev note)

The earlier private development deployment was hosted at `https://feedback.sandybridge.io`, with infrastructure/service units in private infra. Trusted TLS, authenticated delivery, one Linear issue across repeated requests and a service restart, and unauthenticated rejection were verified using a synthetic test issue. Twelve service tests also pass on the actual Linux host under its unprivileged user. Concurrent handlers are capped at 32; excess connections are closed for later client retry. Native phone enrollment/acceptance and agent Loop activation remain pending. The service targets Backlog plus Feedback for human review; no automatic agent is running. Activation instructions above remain the reproducible checklist, not a claim those remaining steps are complete.

## Automatic enrollment (build 53)

Normal users now write feedback and tap Send. With an unsent report and no existing
connection, the app requests a short-lived server challenge, attests a locally generated
key through Apple's App Attest service, and registers a separate random feedback token.
The attestation binds the challenge, key ID, and token. Pending proof/token state is
persisted in device-only Keychain before registration; lost responses retry the same
request. Existing manually enrolled credentials remain untouched. Offline messages stay
in the durable outbox. No enrollment occurs merely from opening an empty feedback screen.

The verifier validates the certificate path against the bundled Apple App Attestation
Root CA, certificate validity, nonce, app identifier, environment, zero counter, credential
ID and public key. It checks newer distribution-category extensions when provided.
This is classic App Attest available on supported iOS devices, not a beta-only API.
The source for the public trust anchor is
https://www.apple.com/certificateauthority/Apple_App_Attestation_Root_CA.pem.
Validation follows https://developer.apple.com/documentation/devicecheck/validating-apps-that-connect-to-your-server.

Install pinned dependencies in an isolated environment using `pip install -r requirements.txt`.
Enable enrollment with `FEEDBACK_ATTEST_APP_ID=<App-ID-prefix>.<bundle-id>` and
`FEEDBACK_ATTEST_ENVIRONMENT=development` or `production`. With neither setting, the
new routes stay disabled and existing token delivery still works. The current private
household deployment explicitly accepts development attestations for direct Xcode installs.
Before App Store distribution, verify the distribution entitlement and use a production
verifier; do not silently accept both environments. The native public endpoint is set by
`PRISM_FEEDBACK_ENDPOINT` in the XcodeGen project, not by a shared embedded credential.

The proxy exposes only POST `/v1/enrollment/challenge` and `/v1/enrollment/register`
in addition to the existing report PUT. Registration bodies are limited to 32 KiB;
reports remain limited to 16 KiB. Challenges expire after ten minutes. Durable quotas
default to 500 challenges/hour (`FEEDBACK_HOURLY_CHALLENGES`), 200 enrollments/day
(`FEEDBACK_DAILY_ENROLLMENTS`), and 2,500 enrolled keys total (`FEEDBACK_MAX_DEVICES`).
Enrolled devices may create 10 reports/day, with a global 500/day ceiling
(`FEEDBACK_DAILY_ENROLLED_REPORTS`). Exact report
and enrollment retries do not spend creation quotas. A process-local per-IP 20/minute
and global 180/minute enrollment request limit (reading the leftmost valid IP from
`X-Forwarded-For` with peer fallback, checking the global cap before tracking new IPs,
and pruning expired minute buckets) and a 32 concurrent connection limit bound verifier
work. Only token hashes
are stored server-side. Registered-key tombstones prevent replay after revocation.

Operator revocation is local administration, not a public route: instantiate `Enrollment`
against the existing intake database and call `revoke(key_id)`, or set `revoked=1` for
that exact key in `feedback_devices` in a transaction. Do not delete the row: it preserves
the revocation tombstone and report ownership. Revocation takes effect on the next request.
Legacy manually provisioned tokens remain managed through the original secret file.

Limits: App Attest proves an app installation, not household membership or a human
identity. This small intake does not yet consume Apple's fraud-assessment metrics, and
an attacker can exhaust the global challenge budget temporarily; there is no claim of
Internet-scale denial-of-service protection. Unsupported devices retain local feedback
and Share a Copy; there is no anonymous fallback. Production environment/distribution
verification and real phone enrollment are separate release gates. Automated fixtures
use a test-only CA and never enable bypasses in the deployed verifier.

Automatic Linear triage remains paused at the user's request. No AI credits were bought.

### Production endpoint & container deployment (`feedback.homeberry.app`)

Release builds target `https://feedback.homeberry.app` (`FEEDBACK_ATTEST_ENVIRONMENT=production`), while `Debug`/`Demo` builds target `https://feedback-staging.homeberry.app` (`development`). Both App Attest settings are required together; there is no implicit environment. `production.env.example` is a credential-free configuration template—verify live host status, TLS, secrets, and end-to-end delivery directly in the target deployment environment rather than assuming them from this repository. Never point production at the development/staging database or change its verifier in place. An owner-only legacy token file containing `{}` is permitted only when automatic App Attest enrollment is enabled; this does not enable anonymous intake.

`Dockerfile` runs `python:3.12-slim` (digest-pinned) as the unprivileged `feedback` user, prepares `/data` for a runtime volume mount (Docker `-v` or a Railway Volume; `VOLUME` is omitted because Railway rejects Dockerfile `VOLUME` declarations), and defines a Python `HEALTHCHECK` against `http://127.0.0.1:$PORT/healthz` (no `curl` required). `entrypoint.sh` supports:

- `LINEAR_API_TOKEN` — optional secret value written to `$FEEDBACK_RUNTIME_DIR/linear-token` (`0600`) and exported as `LINEAR_TOKEN_FILE` (omit when mounting `LINEAR_TOKEN_FILE` directly).
- `FEEDBACK_LEGACY_TOKENS_JSON` — optional JSON map written to `$FEEDBACK_RUNTIME_DIR/legacy-tokens.json` (`0600`) and exported as `FEEDBACK_TOKEN_FILE`. If unset and `FEEDBACK_TOKEN_FILE` is already set and readable, the existing file is preserved; otherwise `{}` is written.
- `PORT` (default `8796`), `FEEDBACK_DATA_DIR` (default `/data`), and `FEEDBACK_RUNTIME_DIR` (default `/run/feedback`).
- `RAILWAY_RUN_UID=0` — optional Railway migration setting when starting over an existing root-owned `/data` volume. If started as root (`uid 0`) and user `feedback` exists, `entrypoint.sh` runs `chown -R feedback:feedback` and `chmod 0700` on `$FEEDBACK_DATA_DIR` and `$FEEDBACK_RUNTIME_DIR`, writes token files `0600` owned by `feedback:feedback`, and drops privileges via `setpriv` (with `su -s /bin/sh` fallback) before executing `service.py`.
- Cohort quota overrides: `FEEDBACK_HOURLY_CHALLENGES=500`, `FEEDBACK_DAILY_ENROLLMENTS=200`, `FEEDBACK_MAX_DEVICES=2500`, and `FEEDBACK_DAILY_ENROLLED_REPORTS=500`.

The service pins `feedback_service_identity` to one app ID and environment on first
startup. A mismatch fails before HTTP or delivery starts. An occupied older database
cannot be adopted implicitly. For the existing development service only, stop it,
make a verified backup, and run the following as its service user before activating
an approved new bundle (substitute its actual data directory):

```sh
FEEDBACK_ATTEST_APP_ID=8K2D38DRMH.net.prismworkspace.Prism \
FEEDBACK_ATTEST_ENVIRONMENT=development \
python service.py --data /path/to/development-data \
  --bind-enrollment-identity-only --adopt-legacy-development-enrollment
```

This local command requires no token files, performs no network calls, starts no
listener, and delivers no queued reports. It is idempotent for an already matching
identity. Adoption is forbidden for production. Fresh production can use the same
identity-only command with production settings and without the adoption flag.
Recovery must preserve the binding; the infra recovery tool requires explicit
matching expected app ID/environment. `--check` is a different preflight: it checks
secret configuration and the live Linear destination, **not database identity**.
Startup/identity-only checks are still required after that preflight.

Native credentials and pending enrollment proofs are scoped by exact endpoint.
Upgraded old outbox entries retain their original established connection while new
reports use the build endpoint. Unknown persisted URLs cannot initiate enrollment.
If an older credential is unavailable, its messages remain recoverable with Share
a Copy; they are not silently sent to the new service or discarded.

App Attest is an enrollment proof here. Subsequent reports authenticate with a
random device-local bearer token; there is **no per-report App Attest assertion or
counter verification**. A copied bearer can submit feedback as that installation
until revoked. This bounded optional feedback service uses quotas and revocation;
it grants no authority over household documents, keys or membership. Evaluate
per-request proof if this service gains more sensitive authority. Do not describe
current report requests as independently attested.
