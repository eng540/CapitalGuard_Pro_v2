import { httpBatchLink, httpLink, splitLink, type HTTPLinkOptions } from "@trpc/client";
import { COOKIE_NAME } from "@shared/const";
import { HISTORICAL_INTAKE_PROCEDURE, MAX_WEB_RPC_BATCH } from "@shared/web-intake";
import superjson from "superjson";
import type { AppRouter } from "../../../server/routers";

export function webRpcLinks(url = "/api/trpc") {
  const options = {
    url,
    transformer: superjson,
    headers() {
      // The signed session cookie is preferred server-side. Browser previews
      // that block iframe cookies may use the existing bearer fallback.
      try {
        const raw = sessionStorage.getItem("manus-cookie");
        const prefix = `${COOKIE_NAME}=`;
        const pair = raw?.split(";").find(value => value.trim().startsWith(prefix));
        const token = pair?.trim().slice(prefix.length);
        if (token) return { Authorization: `Bearer ${token}` };
      } catch {
        // sessionStorage may be unavailable.
      }
      return {};
    },
    fetch(input, init) {
      return globalThis.fetch(input, { ...(init ?? {}), credentials: "include" });
    },
  } satisfies HTTPLinkOptions<AppRouter["_def"]["_config"]["$types"]>;
  return [splitLink<AppRouter>({
    condition: operation => operation.path === HISTORICAL_INTAKE_PROCEDURE,
    true: httpLink<AppRouter>(options),
    false: httpBatchLink<AppRouter>({ ...options, maxItems: MAX_WEB_RPC_BATCH }),
  })];
}
