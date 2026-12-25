# CapitalGuard Web server (static client + tRPC) — separate from root Core image.
# Build context: frontend/  (docker build -f frontend/Dockerfile frontend)
FROM node:22-slim

ENV NODE_ENV=production \
    PORT=3000
WORKDIR /app

RUN corepack enable && corepack prepare pnpm@10.4.1 --activate

# Dependencies first for layer caching; frozen lockfile, no scripts skipped:
# native build scripts (esbuild, @tailwindcss/oxide) must run for the build.
COPY package.json pnpm-lock.yaml ./
COPY patches ./patches
RUN pnpm install --frozen-lockfile

COPY . .

# Client build-time variables (public, non-secret).
ARG VITE_TELEGRAM_BOT_USERNAME=cg_test_lab_540_bot
ARG VITE_APP_TITLE=CapitalGuard
ENV VITE_TELEGRAM_BOT_USERNAME=$VITE_TELEGRAM_BOT_USERNAME \
    VITE_APP_TITLE=$VITE_APP_TITLE

# Full build: vite build (dist/public) + esbuild server bundle (dist/index.js).
RUN pnpm build

EXPOSE 3000

HEALTHCHECK --interval=30s --timeout=5s --start-period=40s --retries=3 \
  CMD node -e "fetch('http://127.0.0.1:'+(process.env.PORT||3000)+'/health').then(r=>process.exit(r.ok?0:1)).catch(()=>process.exit(1))"

# Same start sequence as frontend/railway.toml: Drizzle migrations, then server.
CMD ["sh", "-c", "pnpm run db:migrate && pnpm run start"]
