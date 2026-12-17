import { httpBatchLink, httpLink, splitLink, type HTTPLinkOptions } from "@trpc/client";
import { HISTORICAL_INTAKE_PROCEDURE, MAX_WEB_RPC_BATCH } from "@shared/web-intake";
import superjson from "superjson";
import type { AppRouter } from "../../../server/routers";

export function webRpcLinks(url = "/api/trpc") {
  const options = {
    url,
    transformer: superjson,
    fetch(input, init) {
      return globalThis.fetch(input, { ...(init ?? {}), credentials: "include" });
    },
  } satisfies HTTPLinkOptions<AppRouter["_def"]["_config"]["$types"]>;
  return [splitLink<AppRouter>({
    condition: operation => operation.path === HISTORICAL_INTAKE_PROCEDURE ||
      (operation.path === "capitalguard.core.price" && operation.context.authorMarketQuote === true),
    true: httpLink<AppRouter>(options),
    false: httpBatchLink<AppRouter>({ ...options, maxItems: MAX_WEB_RPC_BATCH }),
  })];
}
