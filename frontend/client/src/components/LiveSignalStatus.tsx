import { Bell, Radio } from "lucide-react";
import React, { useEffect, useRef, useState } from "react";
import { WorkspaceReadState } from "@/components/WorkspaceReadState";
import { trpc } from "@/lib/trpc";

export default function LiveSignalStatus() {
  const signals = trpc.capitalguard.recommendations.useQuery(undefined, { refetchInterval: 15_000, refetchOnWindowFocus: true });
  const rows = signals.isError || signals.fetchStatus === "paused" ? undefined : signals.data?.items;
  const loading = signals.isLoading || (!rows && signals.isFetching);
  const known = useRef<Set<string> | null>(null);
  const [permission, setPermission] = useState<NotificationPermission | "unsupported">(() => typeof Notification === "undefined" ? "unsupported" : Notification.permission);
  useEffect(() => {
    if (!rows) return;
    const refs: string[] = rows.map(row => row.public_ref).filter((ref): ref is string => Boolean(ref?.trim()));
    const baseline = known.current;
    // An empty successful read is still a baseline for the next update.
    if (baseline === null) { known.current = new Set(refs); return; }
    const incoming = refs.filter(ref => !baseline.has(ref));
    incoming.forEach(ref => baseline.add(ref));
    if (incoming.length && permission === "granted") new Notification("CapitalGuard · إشارة جديدة", { body: `${incoming.length} إشارة جديدة متاحة للمراجعة.` });
  }, [rows, permission]);
  const requestPermission = async () => { if (typeof Notification === "undefined") return; setPermission(await Notification.requestPermission()); };
  return <section aria-label="تحديث الإشارات المتتبعة" className="space-y-2 rounded-2xl border border-white/8 bg-white/[.025] px-4 py-3">
    <div className="flex flex-wrap items-center justify-between gap-3">
      <div className="flex items-center gap-2 text-xs">
        <Radio aria-hidden="true" className={rows ? "h-4 w-4 text-emerald-300" : "h-4 w-4 text-muted-foreground"}/>
        <span className="font-medium">تحديث الإشارات المتتبعة</span>
        {rows ? <span className="text-muted-foreground">· مراجعة كل 15 ثانية أثناء فتح الصفحة</span> : null}
      </div>
      {permission === "default" ? <button type="button" onClick={requestPermission} className="inline-flex items-center gap-2 rounded-lg bg-white/5 px-3 py-1.5 text-xs text-cyan-200 hover:bg-white/10"><Bell className="h-3.5 w-3.5"/>فعّل التنبيهات</button> : <span className="text-[11px] text-muted-foreground">{permission === "granted" ? "تنبيهات المتصفح مفعلة" : "تنبيهات المتصفح غير مفعلة"}</span>}
    </div>
    {loading ? <WorkspaceReadState state="loading" message="جارٍ تحميل الإشارات المتتبعة…" /> : !rows ?
      <WorkspaceReadState state="failure" message="تعذّر تحديث الإشارات المتتبعة. لا يمكن معرفة ما إذا كانت هناك إشارات جديدة."
        onRetry={signals.fetchStatus === "idle" ? () => { void signals.refetch({ cancelRefetch: false }); } : undefined} /> :
      rows.length === 0 ? <WorkspaceReadState state="empty" message="لا توجد إشارات متتبعة في القراءة الحالية." /> : null}
  </section>;
}
