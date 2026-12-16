# CapitalGuard Web SaaS — Environment Variables

This file is intentionally visible in GitHub. It explains every variable needed by the standalone `frontend` service and never contains a real credential.

| Variable | Required | Where to set it | Purpose |
|---|---:|---|---|
| `DATABASE_URL` | Yes | Railway/Vercel server environment | Dedicated PostgreSQL database for the Web service. Do not point it at Core PostgreSQL. |
| `JWT_SECRET` | Yes | Server environment only | Signs web-session cookies. Web refuses to start with fewer than 32 characters. Generate a unique random value. |
| `CAPITALGUARD_CORE_BASE_URL` | Yes | Server environment only | Base URL of the verified Core service in the same approved environment. Do not use a sample or stale domain. |
| `CAPITALGUARD_CORE_API_KEY` | Yes | Server environment only | Read-only Core service key. Never use a `VITE_` prefix. |
| `CAPITALGUARD_WEB_APP_ID` | No | Server environment | Stable, non-secret issuer and audience for Web session JWTs. Defaults to `capitalguard-web`; use a different value per independent deployment. |
| `CAPITALGUARD_OWNER_TELEGRAM_ID` | Required for Web owner actions | Server environment only | Numeric Telegram ID of the platform owner. It promotes only the matching `telegram:<id>` Web session to `admin`; it is not a bot token. |
| `VITE_APP_TITLE` | Yes | Browser build environment | Browser-visible application title. |
| `VITE_APP_LOGO` | Optional | Browser build environment | Public logo URL only. |

## Railway

Create a **separate Web PostgreSQL service** and a separate Web application service with Root Directory `/frontend` and Config File Path `/frontend/railway.toml`. Railway sets `PORT` automatically; do not create it manually. Reference the Web PostgreSQL URL as `DATABASE_URL`, then deploy. Keep the Core/Bot service and Core PostgreSQL unchanged.

The committed `frontend/drizzle/0000_*.sql` migration creates only `web_*` tables and web enums. The service runs `db:migrate` before startup; it does not generate or alter any Core migration.

## Telegram-first login

Web authenticates users from Telegram Mini App `initData`. The browser sends this data to the Web server; Web forwards it to Core with the server-only Core service key. Core verifies Telegram's HMAC using the bot token already owned by Core, and Web creates its own signed, HttpOnly session only if Core confirms the payload and the `auth_date` is fresh. Do **not** add `OAUTH_SERVER_URL`, `VITE_OAUTH_PORTAL_URL`, `VITE_APP_ID`, or a Telegram Bot Token to Railway for this path.

For the Core-owned live read models and audited Web commands, set the same rotated service-secret value as `API_KEY` in the **Core** Railway service and as `CAPITALGUARD_CORE_API_KEY` in the **Web** Railway service. The Core variable is never browser-visible; the Web service forwards it only in server-to-server `Authorization: Bearer` requests.

`CAPITALGUARD_ENABLE_LEGACY_OAUTH` remains disabled by default. Do not enable it on Railway unless a separately configured, real OAuth provider is introduced and reviewed.

For the private owner menu on the existing bot, set `TELEGRAM_WEB_APP_URL` to the final HTTPS Web origin and `TELEGRAM_WEB_APP_OWNER_CHAT_ID` to the owner's existing private chat ID, on **Core only**. On startup Core checks the private chat, updates only its Menu button if needed, and verifies the result with `getChatMenuButton`. Look for `telegram_owner_web_app_menu verified`, then open **Open CapitalGuard Web** in that private Telegram chat. These settings do not change the webhook, public menus, inline creator/portfolio buttons, BotFather short-name links, or the signed authentication flow. Leave both unset to skip reconciliation; that does not clear a previously set Telegram button. A normal browser intentionally receives a prompt to open the application through Telegram. The configured origin is also used on new internal inline launches for Portfolio, the Visual Creator, and the private values editor. The Web service serves Portfolio directly and forwards only the existing Core form/assets and required signed endpoints for the other two; Core owns their authorization and state. Verify both Web and Core builds are live before testing freshly generated buttons. Previously sent Telegram buttons keep their original URLs.

## Vercel

Import the repository with root directory `frontend`. Configure the same variables in Project Settings → Environment Variables. `CAPITALGUARD_CORE_API_KEY`, `JWT_SECRET`, and `DATABASE_URL` must remain server-only.

## Smart Dropzone

The current implementation uses Manus built-in AI integration when it runs in Manus. Before enabling the Smart Dropzone on standalone Railway or Vercel, either connect a server-side AI provider through a dedicated adapter or hide the feature. Do not expose any AI provider key to the browser.

### W1 session and analyst assignment rollout

- Apply the checked-in Web database migration via the existing startup command. `web_sessions` contains session metadata only, not bearer tokens. The rollout invalidates old cookies; open the Mini App again from Telegram. Web sessions expire after at most eight hours and logout removes the current session from the Web database. Existing sessions in other devices are not revoked by that logout.
- Deploy Core and confirm its normal readiness before Web rollout validation. A previous Core can still verify the Telegram identity during rolling deployment but cannot assign analysts. Core provides the current Web role at sign-in. The Core role and authorization are authoritative for analyst commands even if a Web session still shows its prior role.
- The Core owner comes from the existing `TELEGRAM_ADMIN_CHAT_ID` and must be active in Core for assignment. Only existing active Core accounts can be assigned. The action is recorded in Core's `web_command_audit`; it creates no trading data or notification and does not change the target's active status. The target sees the new role on their next Telegram sign-in.

### W2 request budgets

The Web service no longer forwards `/manus-storage` to a storage provider. The existing server-side Smart Dropzone analysis provider is separate and remains configured as before. No new environment variable or migration is needed.

- Normal Web RPC mutations and forwarded Mini App writes accept up to **32 KiB** of uncompressed JSON. A standalone historical intake has a separate **4 MiB** aggregate request cap and retains the existing 5,000-item/50,000-character-per-text ceilings. The first limit reached applies. Large exports should be split; they are never truncated. One RPC HTTP batch can contain at most 16 operations. Mixed batches retain the ordinary cap; the Web client sends intake alone. Core still owns intake identity, persistence and deduplication.
- Per Web process, sign-in allows 24 attempts per network address and 120 total per minute. Analysis allows 6 attempts per signed Web account and 30 total per minute, with at most 1 per account and 4 total running; one provider call per attempt and a 25-second deadline. Historical intake allows 4 attempts per signed account and 24 total per minute, with at most 1 per account and 4 total running. A separate transport budget limits uploads to four in flight per process. The legacy Mini App allows 180 reads and 30 writes per network address per minute, with independent process-wide limits. `/health`, `/ready`, and Mini App static assets are outside the API rate limits. The form entry uses the Mini App read budget. Oversized data is rejected and admission waits use `429` with `Retry-After`.
- These are bounded fixed-window, per-process safety limits, not a distributed quota. The public network budgets use the direct TCP peer only. The service does not trust client-supplied forwarding headers or infer ingress trust from a hostname. Traffic behind the same proxy or network can share those budgets. Authenticated work budgets use the verified session identity. Core service authentication is unchanged.
- After approved deployment, verify normal owner sign-in, a normal existing Mini App editor read, and Web/Core readiness. Test paid/provider analysis or submitting a historical batch only with an approved test input and applicable usage permission. Test throttling, large bodies, and upstream failure in isolated fixtures only.
