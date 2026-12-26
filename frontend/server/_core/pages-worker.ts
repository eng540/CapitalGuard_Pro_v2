import { createPagesHandler, type PagesEnv } from "./fetch-app";

/** Cloudflare Pages advanced-mode worker entry. Built to dist/public/_worker.js
 * by `pnpm build:pages`; static assets are served through env.ASSETS. */
const handler = createPagesHandler();

export default {
  fetch(request: Request, env: PagesEnv): Promise<Response> {
    return handler(request, env);
  },
};
