import { TELEGRAM_LAUNCH_HEADER, TELEGRAM_LAUNCH_MAX_LENGTH } from "@shared/telegram-launch";
import { getTelegramInitData } from "./tma";
import { httpBatchLink, httpLink, splitLink, type HTTPLinkOptions } from "@trpc/client";
import { HISTORICAL_INTAKE_PROCEDURE, MAX_WEB_RPC_BATCH } from "@shared/web-intake";
import superjson from "superjson";
import type { AppRouter } from "../../../server/routers";

export function webRpcLinks(url = "/api/trpc") {
  const options = {
    url,
    transformer: superjson,
    async fetch(input, init) {
      const headers = new Headers(init?.headers);
      headers.delete(TELEGRAM_LAUNCH_HEADER);
      if (typeof window !== "undefined") {
        const target = new URL(String(input), window.location.href);
        const launch = getTelegramInitData().trim();
        if (target.origin === window.location.origin && launch && launch.length <= TELEGRAM_LAUNCH_MAX_LENGTH) {
          const digest = await window.crypto?.subtle?.digest("SHA-256", new TextEncoder().encode(launch));
          if (digest && launch === getTelegramInitData().trim()) {
            headers.set(TELEGRAM_LAUNCH_HEADER, Array.from(new Uint8Array(digest), byte => byte.toString(16).padStart(2, "0")).join(""));
          }
        }
      }
      return globalThis.fetch(input, { ...(init ?? {}), headers, credentials: "include", cache: "no-store", redirect: "error" });
    },
  } satisfies HTTPLinkOptions<AppRouter["_def"]["_config"]["$types"]>;
  return [splitLink<AppRouter>({
    condition: operation => operation.path === HISTORICAL_INTAKE_PROCEDURE ||
      (operation.path === "capitalguard.core.price" && operation.context.authorMarketQuote === true),
    true: httpLink<AppRouter>(options),
    false: httpBatchLink<AppRouter>({ ...options, maxItems: MAX_WEB_RPC_BATCH }),
  })];
}
