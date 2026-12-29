import React from "react";
import { Radio } from "lucide-react";
import { Button } from "@/components/ui/button";
import { CoreReadStamp } from "@/components/TodayBoard";
import { WorkspaceReadState } from "@/components/WorkspaceReadState";
import { trpc } from "@/lib/trpc";

function ChannelFollowingControls() {
  const [cursors, setCursors] = React.useState([0]);
  const afterId = cursors[cursors.length - 1];
  const channels = trpc.capitalguard.channelFollowing.useQuery({ afterId }, { refetchOnWindowFocus: true });
  const change = trpc.capitalguard.setChannelFollowing.useMutation({
    onSettled: () => { void channels.refetch(); },
  });
  const paused = channels.fetchStatus === "paused";
  const page = channels.isError || paused || !Array.isArray(channels.data?.items) ? undefined : channels.data;
  const next = page?.next_after_id;
  const loading = !paused && (channels.isLoading || (!page && channels.isFetching));
  return <div id="my-channel-following-list" className="mt-3 space-y-3 border-t border-white/10 pt-3">
    <CoreReadStamp source="متابعة القنوات لهذا الحساب" time={undefined}/>
    <p className="text-xs leading-relaxed text-slate-300">عقد المتابعة لا يعيد رابط القناة أو وقت قراءة السجل. الإيقاف يمنع متابعة الإشارات الجديدة من هذه القناة. سجلاتك ومراكزها الحالية وتنبيهاتها تبقى حتى الإغلاق.</p>
    {change.isError ? <p role="alert" className="text-sm">لم يتأكد تغيير المتابعة. تحقق من الحالة الحالية قبل إعادة المحاولة.</p> : null}
    {loading ? <WorkspaceReadState state="loading" message="جارٍ تحميل صفحة متابعة القنوات…" /> : !page ?
      <WorkspaceReadState state="failure" message={paused ? "قراءة متابعة القنوات غير متاحة دون اتصال." : "تعذر تحميل صفحة متابعة القنوات. لم تُعرض بيانات من قراءة سابقة."}
        onRetry={channels.fetchStatus === "idle" ? () => { void channels.refetch({ cancelRefetch: false }); } : undefined} /> :
      page.items.length === 0 ? <WorkspaceReadState state="empty" message="لا قنوات متابعة في هذه الصفحة." /> :
      <ul aria-label="قنوات المتابعة لهذا الحساب" className="grid gap-2 xl:grid-cols-2">{page.items.map(row => {
        const following = typeof row.following === "boolean" ? row.following : null;
        const canChange = following !== null && Number.isSafeInteger(row.id) && row.id > 0 && typeof row.version === "string" && row.version.length > 0 && row.version.length <= 64;
        return <li key={row.id} className="flex min-w-0 flex-col items-start gap-x-3 gap-y-2 rounded-xl sm:flex-row sm:flex-wrap sm:justify-between border border-white/10 bg-slate-950/45 p-3 text-sm">
          <div className="min-w-0 space-y-1">
            <h3 className="break-words font-semibold text-slate-100">{typeof row.title === "string" && row.title.trim() ? <bdi>{row.title}</bdi> : "اسم القناة: غير متاح"}</h3>
            <p className="text-xs text-slate-200">{following === true ? "المتابعة مستمرة" : following === false ? "المتابعة الجديدة متوقفة" : "حالة المتابعة: غير متاح"}</p>
            <p className="text-xs text-slate-300">رابط القناة: غير متاح</p>
          </div>
          {canChange ? <Button type="button" size="sm" variant="outline" disabled={change.isPending || channels.isFetching} onClick={() => change.mutate({ watchId: row.id, following: !following, expectedVersion: row.version })}>
            {following ? "إيقاف متابعة الإشارات الجديدة" : "استئناف المتابعة"}
          </Button> : <span className="text-xs text-slate-300">تغيير المتابعة: غير متاح</span>}
        </li>;
      })}</ul>}
    <div className="flex flex-wrap gap-2">
      {cursors.length > 1 ? <Button type="button" variant="outline" disabled={change.isPending} onClick={() => setCursors(current => current[current.length - 1] === afterId ? current.slice(0, -1) : current)}>صفحة القنوات السابقة</Button> : null}
      {cursors.length > 2 ? <Button type="button" variant="ghost" disabled={change.isPending} onClick={() => setCursors([0])}>أول القنوات</Button> : null}
      {typeof next === "number" && Number.isSafeInteger(next) && next > afterId ? <Button type="button" variant="ghost" disabled={change.isPending || channels.isFetching}
        onClick={() => setCursors(current => current[current.length - 1] === afterId ? [...current, next] : current)}>المزيد من القنوات</Button> : null}
    </div>
  </div>;
}

export default function MyChannelFollowing({ open, onToggle }: { open: boolean; onToggle: () => void }) {
  return <section id="my-channels" aria-labelledby="my-channels-heading" tabIndex={-1}
    className="mt-3 min-w-0 scroll-mt-6 rounded-2xl border border-white/10 bg-card/75 p-3 outline-none focus-visible:outline-2 focus-visible:outline-cyan-300 sm:p-4">
    <div className="flex flex-wrap items-start justify-between gap-3">
      <div className="min-w-0">
        <h2 id="my-channels-heading" className="flex items-center gap-2 font-semibold text-cyan-100"><Radio className="size-4" aria-hidden="true"/>قنواتي ومتابعاتي</h2>
        <p className="mt-1 text-xs leading-relaxed text-slate-300">قنوات متابعة الإشارات لهذا الحساب وحالة المتابعة لكل قناة. هذه ليست قائمة قنوات النشر.</p>
      </div>
      <Button aria-expanded={open} aria-controls="my-channel-following-list" type="button" variant="outline" size="sm" onClick={onToggle}>{open ? "إخفاء المتابعة" : "إدارة متابعة القنوات"}</Button>
    </div>
    {open ? <ChannelFollowingControls/> : <div id="my-channel-following-list" hidden/>}
  </section>;
}
