import { useState } from "react";
import { trpc } from "@/lib/trpc";
import { Button } from "@/components/ui/button";
import { Input } from "@/components/ui/input";
import {
  AlertDialog, AlertDialogCancel, AlertDialogContent,
  AlertDialogDescription, AlertDialogFooter, AlertDialogTitle,
} from "@/components/ui/alert-dialog";

export default function AnalystAssignment() {
  const [input, setInput] = useState("");
  const [open, setOpen] = useState(false);
  const [attempt, setAttempt] = useState<{ targetTelegramId: number; idempotencyKey: string }>();
  const assignment = trpc.capitalguard.admin.assignAnalyst.useMutation({
    onSuccess: () => { setOpen(false); setInput(""); setAttempt(undefined); },
  });
  const target = Number(input.trim());
  const valid = /^[1-9][0-9]*$/.test(input.trim()) && Number.isSafeInteger(target);

  return <section className="mt-6 rounded-3xl border border-white/8 bg-card/70 p-5" aria-labelledby="analyst-assignment-title">
    <h2 id="analyst-assignment-title" className="text-lg font-semibold">تعيين محلل</h2>
    <p className="mt-1 text-sm text-muted-foreground">لحساب Telegram نشط ومسجّل في CapitalGuard. يُسجَّل القرار في سجل التدقيق.</p>
    <form className="mt-4 space-y-2" onSubmit={event => {
      event.preventDefault();
      if (!valid || assignment.isPending) return;
      setAttempt(current => current?.targetTelegramId === target ? current : { targetTelegramId: target, idempotencyKey: crypto.randomUUID() });
      assignment.reset();
      setOpen(true);
    }}>
      <label htmlFor="target-telegram-id" className="block text-sm">معرّف مستخدم Telegram</label>
      <div className="flex flex-wrap gap-2">
        <Input className="w-full sm:max-w-xs" id="target-telegram-id" dir="ltr" inputMode="numeric" maxLength={16}
          value={input} onChange={event => setInput(event.target.value)} />
        <Button type="submit" disabled={!valid || assignment.isPending}>مراجعة التعيين</Button>
      </div>
    </form>
    {assignment.isSuccess && <p className="mt-3 text-sm text-emerald-300" role="status">{assignment.data.changed
      ? "تم تعيين المحلل. يظهر الدور عند إعادة فتح التطبيق من Telegram."
      : "هذا الحساب معيّن كمحلل بالفعل."}</p>}
    <AlertDialog open={open} onOpenChange={next => { if (!assignment.isPending) setOpen(next); }}>
      <AlertDialogContent dir="rtl">
        <AlertDialogTitle>تأكيد تعيين محلل</AlertDialogTitle>
        <AlertDialogDescription>تأكد من معرّف حساب Telegram قبل منح صلاحية المحلل: <bdi className="font-mono">{attempt?.targetTelegramId}</bdi>.</AlertDialogDescription>
        {assignment.isError && <p className="text-sm text-rose-300" role="alert">لم يؤكد النظام التعيين. تأكد من المعرّف وصلاحية المالك، ثم أعد المحاولة.</p>}
        <AlertDialogFooter>
          <AlertDialogCancel disabled={assignment.isPending}>إلغاء</AlertDialogCancel>
          <Button type="button" disabled={!attempt || assignment.isPending} onClick={() => { if (attempt) assignment.mutate(attempt); }}>
            {assignment.isPending ? "جارٍ التعيين…" : "تعيين كمحلل"}
          </Button>
        </AlertDialogFooter>
      </AlertDialogContent>
    </AlertDialog>
  </section>;
}
