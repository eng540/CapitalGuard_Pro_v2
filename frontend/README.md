# CapitalGuard Web SaaS

`frontend/` is a standalone Node 22 service providing the CapitalGuard Web SaaS. It is deliberately separated from the Python Core and Telegram Bot: the web layer owns presentation, role-aware tRPC APIs, and assistant features, while CapitalGuard Core remains the source of truth for live recommendations, trades, Temporal Decisioning, historical evidence, and Market Replay.

## Railway deployment

Set up the Web application as a separate service, such as `CapitalGuard Web`, in the approved environment. Do not replace the Python Core/Bot service or point Web at Core PostgreSQL.

| Railway service setting | Required selection |
|---|---|
| Repository and branch | `eng540/CapitalGuard_Pro_v2`, `main` at the reviewed commit |
| Root Directory | `/frontend` |
| Config File Path | `/frontend/railway.toml` (absolute within the repository; independent of Root Directory) |
| Builder and runtime | Railpack, Node 22 from `frontend/package.json`; no Web Dockerfile |
| Build Command | `npx --yes pnpm@10.4.1 install --frozen-lockfile && npx --yes pnpm@10.4.1 build` |
| Start Command | `npx --yes pnpm@10.4.1 run db:migrate && npx --yes pnpm@10.4.1 run start` |
| Healthcheck | `/health` (Web liveness, not authenticated Core readiness) |

The repository-root `Dockerfile` and `railway.toml` belong to Core. [Railway does not resolve a config file relative to the service root](https://docs.railway.com/deployments/monorepo). Review both paths before the first deploy. Web starts the built `dist/index.js` in production mode; startup applies only the already-reviewed Web migrations against the dedicated Web database and does not generate a schema. Use one replica for the initial migration, and let Railway supply `PORT`.

## Environment variable names

- Web server: `DATABASE_URL`, `JWT_SECRET`, `CAPITALGUARD_CORE_BASE_URL`, `CAPITALGUARD_CORE_API_KEY`.
- Public branding: `VITE_APP_TITLE` and optional `VITE_APP_LOGO`.
- Optional Web issuer: `CAPITALGUARD_WEB_APP_ID`. `CAPITALGUARD_OWNER_TELEGRAM_ID` is for Web owner actions, not required for the signed recommendation-detail read.
- Core keeps its existing `API_KEY` and configured paper analyst; do not put the Core key in a `VITE_` field or set a Telegram bot token in Web. Legacy OAuth stays disabled for the Telegram-first route.

Only the operator sets values in the service. See [environment boundaries](ENVIRONMENT_VARIABLES.md) and the [separate Web PostgreSQL setup](POSTGRESQL_WEB_SERVICE_SETUP.md).

## Deployment check

1. Verify Railway built the intended GitHub commit and Web `/health` returns `service: capitalguard-web`. Verify the intended Core endpoint separately using Core `/ready`; the two health checks are not interchangeable.
2. Open the deployed HTTPS Web app from the authorized Telegram Mini App to obtain the existing signed session. A direct browser visit does not establish one. The operator must link the correct deployed HTTPS URL to the existing bot launch; no new auth mechanism or bot token in Web is needed.
3. Through the existing protected `capitalguard.recommendationDetail` procedure, request `paper_proof: true` for an existing qualifying `REC-…`. The actor is derived from the session and must not be supplied by the client. Report only success/status and the proof stage or the exact gate that blocked the read. This smoke test must not create a recommendation, publish, or expose an authorization value.

## Core integration safety

The Web service calls Core from the server only. The browser never receives `CAPITALGUARD_CORE_API_KEY`, Telegram tokens, exchange secrets, or direct PostgreSQL access. Core-owned Read Model routes (`health`, price, signal details, analyst discovery, trader read models, and TMA portfolio) do not persist financial records in Web PostgreSQL. Separate role-gated Command APIs exist for explicit analyst confirmation, UserTrade lifecycle actions, Owner Review, evidence ingestion, and historical replay; these commands remain server-side, require Core authorization and idempotency where applicable, and must not be confused with read-only queries.

## Vercel deployment

Vercel support is included through `api/[...path].ts` and `vercel.json`. The Vite client is generated into `dist/public`, while the Express/tRPC application is exposed through a Node 22 serverless Function. The apparently relative `../dist/public` line printed by Vite is relative to Vite's `client/` root; it resolves to `frontend/dist/public`, matching `vercel.json`. Import the repository in Vercel, set the **Root Directory** to `frontend`, and use `environment.template.txt` and `ENVIRONMENT_VARIABLES.md` for the variables.

The rewrite sends `/api/*` traffic to the serverless handler so the protected tRPC layer remains server-side. Do not configure this deployment as a static-only Vite site: that would remove the API, authentication, and Core Adapter layers.
