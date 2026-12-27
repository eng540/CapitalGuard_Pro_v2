type TelegramWebApp = {
  initData?: string;
  initDataUnsafe?: { user?: { id?: number; first_name?: string } };
  colorScheme?: "light" | "dark";
  expand?: () => void;
  ready?: () => void;
  close?: () => void;
  onEvent?: (name: string, callback: () => void) => void;
  offEvent?: (name: string, callback: () => void) => void;
  themeParams?: { bg_color?: string; text_color?: string; button_color?: string; button_text_color?: string };
  safeAreaInset?: { top?: number; bottom?: number; left?: number; right?: number };
  contentSafeAreaInset?: { top?: number; bottom?: number; left?: number; right?: number };
  BackButton?: { isVisible?: boolean; show?: () => void; hide?: () => void; onClick?: (callback: () => void) => void; offClick?: (callback: () => void) => void };
  MainButton?: { setText?: (text: string) => void; show?: () => void; hide?: () => void };
};

declare global {
  interface Window { Telegram?: { WebApp?: TelegramWebApp }; }
}

export function getTelegramWebApp() { return typeof window === "undefined" ? undefined : window.Telegram?.WebApp; }
export function getTelegramInitData() { return getTelegramWebApp()?.initData ?? ""; }

// Mirrors the Pages server freshness window (server/telegram-auth.ts): a
// launch older than this can never pass a new login exchange, so the client
// must not re-send it. Reading auth_date here decides only whether a login
// attempt is futile; it proves nothing about identity.
export const TELEGRAM_LAUNCH_FRESH_SECONDS = 5 * 60;

export function telegramLaunchAgeSeconds(launch: string, nowMs = Date.now()): number | null {
  const raw = new URLSearchParams(launch).get("auth_date");
  if (!raw) return null;
  const authDate = Number(raw);
  if (!Number.isSafeInteger(authDate) || authDate <= 0) return null;
  return Math.floor(nowMs / 1000) - authDate;
}

export function isTelegramLaunchExpired(launch: string, nowMs = Date.now()): boolean {
  const age = telegramLaunchAgeSeconds(launch, nowMs);
  return age !== null && age > TELEGRAM_LAUNCH_FRESH_SECONDS;
}

// The unsigned user id inside initData, used only as a consistency check
// against a session the server already proved (login result or the
// launch-bound cookie behind auth.me). It is never identity proof by itself.
export function telegramLaunchClaimedOpenId(launch: string): string | null {
  const raw = new URLSearchParams(launch).get("user");
  if (!raw) return null;
  try {
    const id = (JSON.parse(raw) as { id?: unknown }).id;
    return typeof id === "number" && Number.isSafeInteger(id) && id > 0 ? `telegram:${id}` : null;
  } catch {
    return null;
  }
}

export function applyTelegramViewport(app: TelegramWebApp) {
  const root = document.documentElement;
  const inset = app.contentSafeAreaInset ?? app.safeAreaInset ?? {};
  root.style.setProperty("--tma-safe-top", `${inset.top ?? 0}px`);
  root.style.setProperty("--tma-safe-bottom", `${inset.bottom ?? 0}px`);
  if (app.colorScheme) root.dataset.tmaTheme = app.colorScheme;
  if (app.themeParams?.bg_color) root.style.setProperty("--tma-bg", app.themeParams.bg_color);
  if (app.themeParams?.text_color) root.style.setProperty("--tma-text", app.themeParams.text_color);
}

// The WebView can expose its SDK or signed launch after React mounts. Sample
// the official bridge during a short local-only window, never the URL or
// initDataUnsafe. No auth request is made here and there is no open-ended loop.
export function observeTelegramLaunch(notify: (launch: string, app: TelegramWebApp | undefined) => void) {
  const attempts = 16;
  const delayMs = 125;
  let timer: number | undefined;
  const stop = () => { if (timer !== undefined) window.clearTimeout(timer); timer = undefined; };
  const sample = (remaining: number) => {
    const app = getTelegramWebApp();
    const launch = app?.initData?.trim() ?? "";
    notify(launch, app);
    if (!launch && remaining > 0) timer = window.setTimeout(() => sample(remaining - 1), delayMs);
  };
  return { recheck: () => { stop(); sample(attempts); }, stop };
}
