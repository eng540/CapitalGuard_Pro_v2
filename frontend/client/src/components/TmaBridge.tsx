import { applyTelegramViewport, getTelegramInitData, getTelegramWebApp, observeTelegramLaunch } from "@/lib/tma";
import { trpc } from "@/lib/trpc";
import { useQueryClient } from "@tanstack/react-query";
import React, { createContext, useContext, useEffect, useRef, useState } from "react";

export type LaunchGate = { state: "missing"; recheck?: () => void }
  | { state: "checking" | "failed"; stage: "verification" | "session" }
  | { state: "verified"; actor: string };
export const TelegramLaunchGate = createContext<LaunchGate>({ state: "missing" });
export const useTelegramLaunchGate = () => useContext(TelegramLaunchGate);

export default function TmaBridge({ children }: { children?: React.ReactNode }) {
  const [launch, observeLaunch] = useState(() => getTelegramInitData().trim());
  const [revision, setRevision] = useState(0);
  const [checked, setChecked] = useState<{ launch: string; revision: number; actor?: string; stage?: "verification" | "session"; failed?: boolean }>({ launch: "", revision: -1 });
  const discover = useRef<() => void>(() => {});
  const queue = useRef(Promise.resolve());
  const queryClient = useQueryClient();
  const utils = trpc.useUtils();
  const auth = trpc.auth.telegram.useMutation();
  const actions = useRef({ login: auth.mutateAsync, identity: utils.auth.me.fetch });
  actions.current = { login: auth.mutateAsync, identity: utils.auth.me.fetch };

  useEffect(() => {
    let sdk: ReturnType<typeof getTelegramWebApp>;
    const back = () => window.history.back();
    const recheck = () => watcher.recheck();
    const detach = () => {
      sdk?.BackButton?.offClick?.(back);
      sdk?.offEvent?.("activated", recheck);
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
          app.onEvent?.("activated", recheck);
        }
      }
      observeLaunch(proof);
    });
    const restore = (event: PageTransitionEvent) => {
      recheck();
      if (event.persisted) setRevision(value => value + 1);
    };
    discover.current = recheck;
    window.addEventListener("pageshow", restore);
    window.addEventListener("focus", recheck);
    document.addEventListener("visibilitychange", recheck);
    recheck();
    return () => {
      watcher.stop();
      discover.current = () => {};
      detach();
      window.removeEventListener("pageshow", restore);
      window.removeEventListener("focus", recheck);
      document.removeEventListener("visibilitychange", recheck);
    };
  }, []);

  useEffect(() => {
    let disposed = false;
    const active = () => !disposed && getTelegramInitData().trim() === launch;
    // Only one cookie-setting exchange may run at a time. Until a complete new
    // exchange is verified, neither cached account data nor old component state renders.
    queue.current = queue.current.then(async () => {
      if (!active()) return;
      await queryClient.cancelQueries();
      if (!active()) return;
      queryClient.removeQueries({ predicate: query => {
        const path = query.queryKey[0];
        return Array.isArray(path) && (path[0] === "auth" || path[0] === "capitalguard");
      } });
      if (!launch || !active()) return;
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
        if (user?.openId && user.openId === session.openId) {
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
  return <TelegramLaunchGate.Provider value={gate}>
    {children}
    {gate.state !== "missing" ? <div className="fixed left-3 z-50 rounded-full border border-cyan-300/15 bg-[#0c1728]/90 px-3 py-1.5 text-[10px] text-cyan-200 shadow-lg backdrop-blur" style={{ bottom: "calc(0.75rem + var(--tma-safe-bottom, 0px))" }}>{gate.state === "failed" ? <button type="button" onClick={() => setRevision(value => value + 1)} className="underline decoration-cyan-300/50 underline-offset-2">{label} · أعد المحاولة</button> : label}</div> : null}
  </TelegramLaunchGate.Provider>;
}
