import express, { type Express } from "express";
import fs from "fs";
import { type Server } from "http";
import { nanoid } from "nanoid";
import path from "path";
import { createServer as createViteServer } from "vite";
import viteConfig from "../../vite.config";
import { isKnownSpaRoute, staticCacheControl } from "./security-headers";

export async function setupVite(app: Express, server: Server) {
  const serverOptions = {
    middlewareMode: true,
    hmr: { server },
    allowedHosts: true as const,
  };

  const vite = await createViteServer({
    ...viteConfig,
    configFile: false,
    server: serverOptions,
    appType: "custom",
  });

  app.use(vite.middlewares);
  app.use("*", async (req, res, next) => {
    const url = req.originalUrl;

    try {
      const clientTemplate = path.resolve(
        import.meta.dirname,
        "../..",
        "client",
        "index.html"
      );

      // always reload the index.html file from disk incase it changes
      let template = await fs.promises.readFile(clientTemplate, "utf-8");
      template = template.replace(
        `src="/src/main.tsx"`,
        `src="/src/main.tsx?v=${nanoid()}"`
      );
      const page = await vite.transformIndexHtml(url, template);
      const status = isKnownSpaRoute(new URL(url, "http://internal").pathname) ? 200 : 404;
      res.status(status).set({ "Content-Type": "text/html", "Cache-Control": "no-cache" }).end(page);
    } catch (e) {
      vite.ssrFixStacktrace(e as Error);
      next(e);
    }
  });
}

export function serveStatic(app: Express) {
  const distPath =
    process.env.NODE_ENV === "development"
      ? path.resolve(import.meta.dirname, "../..", "dist", "public")
      : path.resolve(import.meta.dirname, "public");
  if (!fs.existsSync(distPath)) {
    console.error(
      `Could not find the build directory: ${distPath}, make sure to build the client first`
    );
  }

  app.use(express.static(distPath, {
    // Hashed /assets/* are immutable; index.html revalidates (see
    // staticCacheControl). index:false so "/" goes through the SPA
    // fallback below with the same cache policy.
    index: false,
    setHeaders: (res, filePath) => {
      res.setHeader("Cache-Control", staticCacheControl(filePath));
    },
  }));

  // SPA fallback with honest status: known client routes are 200, unknown
  // page routes render the SPA NotFound page with 404, unknown /api paths
  // are JSON 404, and unknown asset-like paths are plain 404 (never HTML
  // masquerading as a script/style).
  app.use("*", (req, res) => {
    // app.use("*") strips the mount point, so req.path is always "/";
    // the real request pathname lives in originalUrl.
    const pathname = new URL(req.originalUrl, "http://internal").pathname;
    if (pathname.startsWith("/api/")) {
      res.setHeader("Cache-Control", "no-store");
      res.status(404).json({ error: { code: "NOT_FOUND", message: "المسار غير موجود." } });
      return;
    }
    if (req.method !== "GET" && req.method !== "HEAD") {
      res.setHeader("Cache-Control", "no-store");
      res.status(404).type("text/plain").send("Not Found");
      return;
    }
    if (/\.[a-z0-9]+$/i.test(pathname)) {
      res.setHeader("Cache-Control", "no-store");
      res.status(404).type("text/plain").send("Not Found");
      return;
    }
    res.setHeader("Cache-Control", "no-cache");
    res.status(isKnownSpaRoute(pathname) ? 200 : 404);
    res.sendFile(path.resolve(distPath, "index.html"));
  });
}
