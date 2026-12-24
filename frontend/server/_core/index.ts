import "dotenv/config";
import express from "express";
import { createServer } from "http";
import net from "net";
import { createExpressMiddleware } from "@trpc/server/adapters/express";
import { ENV, requireWebSigningKey } from "./env";
import { inputErrorHandler, rpcRequestBoundary } from "./request-boundary";
import { type WebResourceLimits, webResourceLimits } from "./resource-limits";
import { appRouter } from "../routers";
import { createContext } from "./context";
import { serveStatic, setupVite } from "./vite";
import { registerTelegramMiniAppForwarding } from "./telegram-mini-app";
import { registerPublicEvidence } from "./public-evidence";
import { registerPrivacyPolicy } from "./privacy-policy";
import { registerArabicEvidenceLedger } from "./arabic-evidence-ledger";
import { csrfProtection, securityHeaders } from "./security-headers";
import { runWebDbMergeSafely } from "../web-db-merge";

export function createCapitalGuardApp(limits: WebResourceLimits = webResourceLimits) {
  requireWebSigningKey();
  const app = express();
  app.disable("x-powered-by");
  // Default protective headers first; stricter routes override CSP/cache.
  app.use(securityHeaders);
  // Cookie-authenticated /api mutations must be same-origin (CSRF).
  app.use("/api", csrfProtection);
  // Same declared-fingerprint contract as Core/ai-service (stage 4.4):
  // validated 40-hex commit or a named missing/invalid state; the raw
  // value is never echoed when invalid.
  const declaredBuildIdentity = () => {
    const raw = process.env.RAILWAY_GIT_COMMIT_SHA;
    if (!raw) return { build_commit: null, build_commit_state: "missing" };
    const value = raw.trim().toLowerCase();
    if (!/^[0-9a-f]{40}$/.test(value))
      return { build_commit: null, build_commit_state: "invalid" };
    return { build_commit: value, build_commit_state: "declared" };
  };
  // Liveness only: Railway can verify that Web is running without needing a
  // user session, Core key, or any financial data.
  app.get("/health", (_req, res) => {
    res.status(200).json({
      status: "ok",
      service: "capitalguard-web",
      ...declaredBuildIdentity(),
    });
  });
  // This retired path cannot fall through to the SPA or contact storage.
  app.all(["/manus-storage", "/manus-storage/*"], (_req, res) => res.sendStatus(404));
  registerPublicEvidence(app, process.env, registerPrivacyPolicy(app));
  registerArabicEvidenceLedger(app);
  registerTelegramMiniAppForwarding(app, process.env, fetch, limits);
  // Retired template login must not fall through to the application shell.
  app.all("/api/oauth/callback", (_req, res) => res.sendStatus(404));
  app.use(
    "/api/trpc",
    rpcRequestBoundary(limits),
    createExpressMiddleware({
      router: appRouter,
      createContext: opts => createContext(opts, limits),
    })
  );
  app.use(inputErrorHandler);
  return app;
}

function isPortAvailable(port: number): Promise<boolean> {
  return new Promise(resolve => {
    const server = net.createServer();
    server.listen(port, () => {
      server.close(() => resolve(true));
    });
    server.on("error", () => resolve(false));
  });
}

async function findAvailablePort(startPort: number = 3000): Promise<number> {
  for (let port = startPort; port < startPort + 20; port++) {
    if (await isPortAvailable(port)) {
      return port;
    }
  }
  throw new Error(`No available port found starting from ${startPort}`);
}

async function startServer() {
  await runWebDbMergeSafely();
  const app = createCapitalGuardApp();
  const server = createServer({
    headersTimeout: 15_000,
    requestTimeout: 30_000,
    connectionsCheckingInterval: 5_000,
  }, app);
  // development mode uses Vite, production mode uses static files
  if (process.env.NODE_ENV === "development") {
    await setupVite(app, server);
  } else {
    serveStatic(app);
  }

  const preferredPort = parseInt(process.env.PORT || "3000");
  const port = await findAvailablePort(preferredPort);

  if (port !== preferredPort) {
    console.log(`Port ${preferredPort} is busy, using port ${port} instead`);
  }

  server.listen(port, () => {
    console.log(`Server running on http://localhost:${port}/`);
  });
}

if (process.env.VERCEL !== "1") startServer().catch(error => {
  console.error(error);
  process.exitCode = 1;
});
