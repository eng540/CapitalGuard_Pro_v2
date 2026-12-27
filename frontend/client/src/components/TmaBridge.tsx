import { applyTelegramViewport, getTelegramInitData, getTelegramWebApp, isTelegramLaunchExpired, observeTelegramLaunch, telegramLaunchClaimedOpenId } from "@/lib/tma";
import { trpc } from "@/lib/trpc";
import { useQueryClient } from "@tanstack/react-query";
import React, { createContext, useContext, useEffect, useRef, useState } from "react";

export type LaunchGate = { state: "missing"; recheck?: () => void }
  | { state: "checking" | "failed"; stage: "verification" | "session" }
  | { state: "verified"; actor: string };
export const TelegramLaunchGate = createContext<LaunchGate>({ state: "missing" });
export const useTelegramLaunchGate = () => useContext(TelegramLaunchGate);

type Checked = { launch: string; revision: number; actor?: string; stage?: "verification" | "session"; failed?: boolean };

export default function TmaBridge({ children }: { children?: React.ReactNode }) {
  const [launch, observeLaunch] = useState(() => getTelegramInitData().trim());
  const [revision, setRevision] = useState(0);
  const [sessionTick, setSessionTick] = useState(0);
  const [checked, setChecked] = useState<Checked>({ launch: "", revision: -1 });
  const discover = useRef<() => void>(() => {});
  const queue = useRef(Promise.resolve());
  // A session the server already proved for this exact launch string. While
  // it stands, re-entry (focus, visibility, pageshow, activated) only
  // re-checks that session through auth.me; the same initData is never sent
  // to auth.telegram again, fresh or expired, so an aged launch cannot
  // demolish a verified session.
  const verified = useRef<{ launch: string; actor: string } | null>(null);
  const lastAttempt = useRef<{ launch: string; revision: number } | null>(null);
  const checkedRef = useRef(checked);
  checkedRef.current = checked;
  const revisionRef = useRef(revision);
  revisionRef.current = revision;
  const queryClient = useQueryClient();
  const utils = trpc.useUtils();
  const auth = trpc.auth.telegram.useMutation();
  const actions = useRef({ login: auth.mutateAsync, identity: utils.auth.me.fetch });
  actions.current = { login: auth.mutateAsync, identity: utils.auth.me.fetch };

  const clearAccountCache = async () => {
    await queryClient.cancelQueries();
    queryClient.removeQueries({ predicate: query => {
      const path = query.queryKey[0];
      return Array.isArray(path) && (path[0] === "auth" || path[0] === "capitalguard");
    } });
  };

  useEffect(() => {
    let sdk: ReturnType<typeof getTelegramWebApp>;
    const back = () => window.history.back();
    // Re-entry with the same launch is a session check, never a new login:
    // a verified session is re-proved through auth.me, and a failed launch
    // past the freshness window can only be re-proved the same way (its
    // initData would be refused as expired). A different launch is left to
    // discovery, which starts that account's own exchange.
    const reenter = () => {
      watcher.recheck();
      const current = getTelegramInitData().trim();
      if (!current) return;
      const proven = verified.current?.launch === current;
      const failedExpired = checkedRef.current.launch === current && checkedRef.current.failed
        && isTelegramLaunchExpired(current);
      if (proven || failedExpired) setSessionTick(value => value + 1);
    };
    const recheck = () => watcher.recheck();
    const detach = () => {
      sdk?.BackButton?.offClick?.(back);
      sdk?.offEvent?.("activated", reenter);
    };
    const watcher = observeTelegramLaunch((proof, app) => {
      if (app !== sdk) {
        detach();
        sdk = app;
        if (app) {
          app.ready?.();
          app.expand?.();
          applyTelegramViewport(app);
          app.BackButton?.onClick?.(back);
          app.onEvent?.("activated", reenter);
        }
      }
      observeLaunch(proof);
    });
    const restore = () => reenter();
    const visible = () => { if (document.visibilityState === "visible") reenter(); else recheck(); };
    discover.current = recheck;
    window.addEventListener("pageshow", restore);
    window.addEventListener("focus", reenter);
    document.addEventListener("visibilitychange", visible);
    recheck();
    return () => {
      watcher.stop();
      discover.current = () => {};
      detach();
      window.removeEventListener("pageshow", restore);
      window.removeEventListener("focus", reenter);
      document.removeEventListener("visibilitychange", visible);
    };
  }, []);

  // Session re-check on re-entry: auth.me only. The verified gate stays up
  // while it runs and survives a transport failure; only a proven non-match
  // (no session, or another actor) closes it, with the account cache cleared.
  useEffect(() => {
    if (sessionTick === 0) return;
    const target = getTelegramInitData().trim();
    const targetRevision = revisionRef.current;
    if (!target) return;
    let disposed = false;
    const active = () => !disposed && getTelegramInitData().trim() === target && revisionRef.current === targetRevision;
    queue.current = queue.current.then(async () => {
      if (!active()) return;
      const prior = verified.current?.launch === target ? verified.current : null;
      const claimed = telegramLaunchClaimedOpenId(target);
      let user;
      try {
        user = await actions.current.identity(undefined, { staleTime: 0 });
      } catch {
        // A failed check proves nothing against a session already proved
        // for this launch; a launch with no proven session stays refused.
        if (active() && !prior) setChecked({ launch: target, revision: targetRevision, stage: "verification", failed: true });
        return;
      }
      if (!active()) return;
      if (user?.openId && (prior ? user.openId === prior.actor : claimed !== null && user.openId === claimed)) {
        verified.current = { launch: target, actor: user.openId };
        setChecked({ launch: target, revision: targetRevision, actor: user.openId });
        return;
      }
      verified.current = null;
      await clearAccountCache();
      if (active()) setChecked({ launch: target, revision: targetRevision, stage: "session", failed: true });
    });
    return () => { disposed = true; };
  }, [sessionTick]);

  useEffect(() => {
    let disposed = false;
    const active = () => !disposed && getTelegramInitData().trim() === launch;
    // Only one cookie-setting exchange may run at a time. Until a complete new
    // exchange is verified, neither cached account data nor old component state renders.
    queue.current = queue.current.then(async () => {
      if (!active() || !launch) return;
      if (lastAttempt.current?.launch === launch && lastAttempt.current.revision === revision) return;
      lastAttempt.current = { launch, revision };
      if (verified.current?.launch !== launch) verified.current = null;
      await clearAccountCache();
      if (!active()) return;
      // An existing session is proved first: the cookie is bound to this
      // exact launch, so auth.me matching the claimed actor is proof without
      // re-sending initData to auth.telegram — on reload as on re-entry, and
      // the only path left once the launch is past its freshness window,
      // where a new login would be refused as expired. Login runs only when
      // no session is proved and the launch can still pass it.
      const claimed = telegramLaunchClaimedOpenId(launch);
      const expired = isTelegramLaunchExpired(launch);
      if (claimed !== null) {
        let user;
        try {
          user = await actions.current.identity(undefined, { staleTime: 0 });
        } catch {
          if (!active()) return;
          if (expired) {
            setChecked({ launch, revision, stage: "verification", failed: true });
            return;
          }
          user = null;
        }
        if (!active()) return;
        if (user?.openId && user.openId === claimed) {
          verified.current = { launch, actor: user.openId };
          setChecked({ launch, revision, actor: user.openId });
          return;
        }
        if (expired) {
          setChecked({ launch, revision, stage: "verification", failed: true });
          return;
        }
      } else if (expired) {
        setChecked({ launch, revision, stage: "verification", failed: true });
        return;
      }
      // Freshness is re-evaluated at the moment of the login call, after
      // every wait above (the exchange queue, the account-cache clear, and
      // the auth.me session check): a launch that was inside its window
      // when first read may have crossed it while a slow or failing check
      // was held, and its raw initData must never be sent past the window.
      if (isTelegramLaunchExpired(launch)) {
        setChecked({ launch, revision, stage: "verification", failed: true });
        return;
      }
      let session;
      try {
        session = await actions.current.login({ initData: launch });
      } catch {
        if (active()) setChecked({ launch, revision, stage: "verification", failed: true });
        return;
      }
      if (!active()) return;
      setChecked({ launch, revision, stage: "session" });
      try {
        const user = await actions.current.identity(undefined, { staleTime: 0 });
        if (!active()) return;
        if (user?.openId && user.openId === session.openId && (claimed === null || claimed === user.openId)) {
          verified.current = { launch, actor: user.openId };
          setChecked({ launch, revision, actor: user.openId });
        } else {
          setChecked({ launch, revision, stage: "session", failed: true });
        }
      } catch {
        if (active()) setChecked({ launch, revision, stage: "session", failed: true });
      }
    });
    return () => { disposed = true; };
  }, [launch, revision, queryClient]);

  const current = getTelegramInitData().trim();
  const gate: LaunchGate = !current ? { state: "missing", recheck: () => discover.current() }
    : checked.launch !== current || checked.revision !== revision ? { state: "checking", stage: "verification" }
    : checked.actor ? { state: "verified", actor: checked.actor }
    : { state: checked.failed ? "failed" : "checking", stage: checked.stage ?? "verification" };
  const label = gate.state === "verified" ? "جلسة Telegram مؤمنة"
    : gate.state === "failed" ? "تعذر التحقق من جلسة Telegram" : "جارٍ تأمين جلسة Telegram…";
  // Retrying only helps while the launch is still inside its freshness
  // window; past it the same initData is refused as expired, so the honest
  // path is reopening the Mini App from the bot button for fresh launch data.
  const retryable = gate.state === "failed" && !isTelegramLaunchExpired(current);
  const retry = () => {
    if (isTelegramLaunchExpired(getTelegramInitData().trim())) setSessionTick(value => value + 1);
    else setRevision(value => value + 1);
  };
  return <TelegramLaunchGate.Provider value={gate}>
    {children}
    {gate.state !== "missing" ? <div className="fixed left-3 z-50 max-w-[calc(100vw-1.5rem)] rounded-2xl border border-cyan-300/15 bg-[#0c1728]/90 px-3 py-1.5 text-[10px] leading-4 text-cyan-200 shadow-lg backdrop-blur" style={{ bottom: "calc(0.75rem + var(--tma-safe-bottom, 0px))" }}>
      {gate.state === "failed"
        ? <span>{label} · أعد فتح التطبيق من زر CapitalGuard داخل محادثتك الخاصة مع البوت في تيليجرام{retryable ? <> · <button type="button" onClick={retry} className="underline decoration-cyan-300/50 underline-offset-2">أعد المحاولة</button></> : null}</span>
        : label}
    </div> : null}
  </TelegramLaunchGate.Provider>;
}
