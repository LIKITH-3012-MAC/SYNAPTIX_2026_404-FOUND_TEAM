# Backend Security Hardening — Audit & Deployment Notes

## Scope

This branch hardens the FastAPI backend, PostgreSQL access, issue/Care workflows, OAuth, AI chat, email, push notifications, exports, and the frontend authentication/push callers that depend on those APIs.

This is a source-code hardening pass. It is not a live penetration test, production database migration rehearsal, or external-provider end-to-end certification.

## Changes implemented

### Authentication and sessions
- Removed the public demo-admin password reset endpoint.
- Replaced client-asserted OAuth identity fields with server-side Auth0 ID-token verification (JWKS signature, issuer, audience, expiry, and verified email).
- Updated the frontend Auth0 caller to send the signed ID token.
- Added typed access tokens, database-backed token versions, live account active/suspended checks, one-hour access-token lifetime, and a logout endpoint that revokes all account sessions.
- Password resets increment the token version and invalidate other outstanding reset links.
- Moved reset tokens into URL fragments and clear the fragment from browser history after reading it.
- Added rate limits to login, OTP, password recovery, OAuth, and AI chat.
- Enforced bcrypt's 72-byte input limit and made malformed password-hash verification fail closed.
- Removed sensitive email addresses, reset tokens, and provider error bodies from common auth/email logs.
- Disabled the legacy direct X/Twitter OAuth callback because it did not validate server-issued state. Configure X as an Auth0 connection and use the verified Auth0 flow instead.

### Authorization and privacy
- Citizen issue lists are limited to public issues; private issue detail/history/evidence is restricted to the owner, administrators, or the authority assigned to that issue.
- Authority issue lists, audit history, metrics, update, escalation, and resolution actions are scoped to assigned issues.
- Only administrators can assign issues and broadcast push notifications.
- Care overview/timeline are administrator-only; report history, notes, map points, and NGO report access are scoped to owners or assigned organizations.
- Single-issue PDF exports now enforce owner/administrator/assigned-authority access.
- Removed authority email addresses from public leaderboards.
- Credits are citizen-only; self-upvotes are rejected and each account can upvote a given issue once.

### Uploads, push and exports
- Image uploads require authentication, bounded size, and supported image signatures; SVG is not served inline.
- Media URLs use the configured backend origin/Render service URL instead of trusting the incoming Host header.
- Push subscriptions are bound to authenticated users and approved browser push-service hosts.
- Targeted broadcasts require a target filter; invalid role/user targets cannot silently fall back to broadcasting to everyone.
- Removed fake VAPID defaults and simulated-success responses. Production push requires a stable VAPID private key.
- CSV exports defend against spreadsheet formula injection and user exports are bounded.
- Admin exports are bounded, issue-export SQL is aligned to the current schema, and raw database errors are not returned to clients.

### Database, workflows and algorithms
- Database DSNs are no longer printed.
- Schema startup is fail-fast and DDL statements are tracked in a migration ledger using content hashes. This is a transitional migration mechanism, not a substitute for a full Alembic revision history.
- Added a database pool shutdown hook and a database-backed readiness endpoint used by Render health checks.
- Added tables for audit-chain events, unique issue upvotes, and one-time resolution rewards, including backfill from existing activity rows.
- Hash-chain writes are serialized per issue, timestamp precision is preserved, and issue mutations can write their audit event in the same transaction.
- SLA scheduler jobs use PostgreSQL advisory locks; escalation stops at level 3.
- Priority scoring now applies the documented impact/urgency/time/safety weights.
- Clustering uses normalized tokens, a less permissive similarity threshold, latitude-aware geographic bounds, category-level transaction locking, and representative/centroid aggregate updates.
- Points cache and activity ledger writes are atomic; resolution rewards are idempotent.

### AI and email
- Removed hardcoded demo RAG facts. The AI service now explicitly says live retrieval is unavailable rather than presenting fake operational data as current truth.
- Chat history roles, message count, and message length are bounded; role context comes from the verified session rather than the request body.
- OTPs are no longer included in email subjects/audit subjects.
- Email delivery still uses FastAPI in-process background tasks; a durable outbox/worker queue remains a production reliability improvement.

## Automated checks

A GitHub Actions workflow was added to:
1. Install backend dependencies.
2. Compile all Python files under `backend/`.
3. Run the new unit regression tests under `backend/tests/`.

The workflow applies the schema and tracked migrations against PostgreSQL 16, imports the FastAPI application to validate route registration, compiles Python, checks the modified frontend JavaScript, and runs unit tests. The unit tests cover token typing/version claims, signup-token separation, bcrypt validation, missing Auth0 configuration fail-closed behavior, and priority scoring. The suite does not perform live Auth0/Groq/Resend/WebPush calls or full workflow integration tests.

## Required production configuration before deployment

- `SECRET_KEY`: at least 32 characters. Render's generated secret satisfies this requirement; local .env files must also use a strong value.
- `AUTH0_DOMAIN`: the Auth0 tenant domain, without a trailing path.
- `AUTH0_AUDIENCE`: the Auth0 SPA client ID used as the ID-token audience. It must match the frontend Auth0 client ID.
- `CORS_ORIGINS`: JSON array of exact frontend origins. Wildcards are rejected.
- `VAPID_PRIVATE_KEY`: stable PEM-encoded P-256 private key stored as a Render secret. The application derives the public key. Do not generate a new key on every deploy.
- `VAPID_CLAIMS_EMAIL` or `VAPID_CLAIMS_SUB`: a valid contact address/subject for WebPush.
- Configure Resend/SMTP and Groq secrets in the Render dashboard as required by the features you enable.

If a stable VAPID private key is not configured on Render, push endpoints intentionally return service-unavailable instead of using fake keys. Existing browser subscriptions may need to be re-created after the stable key is configured.

## Deployment and compatibility notes

- Access tokens issued before this change that do not contain the new `type=access` claim will be rejected; users must sign in again after deployment.
- OAuth login now requires a valid signed Auth0 ID token. The updated frontend sends it. Confirm Auth0 domain/audience configuration before enabling deployment.
- Direct legacy X/Twitter OAuth is disabled; configure X through Auth0 if that provider is needed.
- The first startup after deployment runs the tracked idempotent DDL against the existing database. The Render database user must have the required DDL privileges. Review startup logs and database schema before routing production traffic.
- The audit chain is hash-chained and transactionally serialized; it is not an independently immutable blockchain. Database superusers can still alter rows.
- SlowAPI's default in-memory rate-limit storage is per process. Use shared Redis-backed storage before horizontally scaling multiple API instances.
- Email background tasks can be lost during a process restart. Add a durable transactional outbox/worker queue before relying on guaranteed delivery.
- A real PostgreSQL integration suite, Auth0/Groq/Resend/WebPush end-to-end tests, concurrency/load tests, and an independent penetration test remain outstanding.

## Status

The source changes are on `fix/backend-security-hardening`. Do not treat production as fully certified until the required secrets are configured, migrations are rehearsed against a staging database, and the external-service/integration tests are completed.
