import { TELEGRAM_LAUNCH_HEADER, TELEGRAM_LAUNCH_MAX_LENGTH } from "@shared/telegram-launch";
import { getTelegramInitData } from "./tma";
import { httpBatchLink, httpLink, splitLink, type HTTPLinkOptions } from "@trpc/client";
import { HISTORICAL_INTAKE_PROCEDURE, MAX_WEB_RPC_BATCH } from "@shared/web-intake";
import superjson from "superjson";
import type { AppRouter } from "../../../server/routers";

// Analyst creation preview/confirm must never hang silently: they run
// standalone (a batch sibling must not hold the reply) and abort with a
// named timeout instead of leaving the composer «قيد التحقق» for minutes.
// The server-side Core call already aborts at 15s; 20s bounds the whole
// Pages/auth round trip while staying above that inner deadline.
export const ANALYST_CREATION_TIMEOUT_MS = 20_000;
export const ANALYST_CREATION_PROCEDURES = new Set([
  "capitalguard.analyst.previewRecommendation",
  "capitalguard.analyst.confirmRecommendation",
]);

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
      const pathname = new URL(String(input), "https://rpc.invalid").pathname;
      const isCreation = Array.from(ANALYST_CREATION_PROCEDURES).some(procedure => pathname.endsWith(`/${procedure}`));
      if (!isCreation) {
        return globalThis.fetch(input, { ...(init ?? {}), headers, credentials: "include", cache: "no-store", redirect: "error" });
      }
      const controller = new AbortController();
      const forwardAbort = () => controller.abort(init?.signal?.reason);
      if (init?.signal?.aborted) forwardAbort();
      else init?.signal?.addEventListener("abort", forwardAbort, { once: true });
      const timer = setTimeout(
        () => controller.abort(new Error("ANALYST_CREATION_TIMEOUT: لم يصل رد خلال المهلة")),
        ANALYST_CREATION_TIMEOUT_MS,
      );
      try {
        return await globalThis.fetch(input, {
          ...(init ?? {}), headers, credentials: "include", cache: "no-store", redirect: "error",
          signal: controller.signal,
        });
      } finally {
        clearTimeout(timer);
        init?.signal?.removeEventListener("abort", forwardAbort);
      }
    },
  } satisfies HTTPLinkOptions<AppRouter["_def"]["_config"]["$types"]>;
  return [splitLink<AppRouter>({
    condition: operation => operation.path === HISTORICAL_INTAKE_PROCEDURE ||
      ANALYST_CREATION_PROCEDURES.has(operation.path) ||
      (operation.path === "capitalguard.core.price" && operation.context.authorMarketQuote === true),
    true: httpLink<AppRouter>(options),
    false: httpBatchLink<AppRouter>({ ...options, maxItems: MAX_WEB_RPC_BATCH }),
  })];
}
