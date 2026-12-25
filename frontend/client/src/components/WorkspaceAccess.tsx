import { useTelegramLaunchGate } from "./TmaBridge";
import { TELEGRAM_LAUNCH_REQUIRED } from "@shared/telegram-launch";
import React, { type ReactNode, useRef, useState } from "react";
import { Link } from "wouter";
import { useAuth } from "@/_core/hooks/useAuth";
import { canOpenWorkspace, type WorkspaceDestination } from "@shared/workspace-access";

export function LoginEntry({ inactive = false, recheck }: { inactive?: boolean; recheck?: () => void }) {
  return <main dir="rtl" className="flex min-h-screen items-center justify-center bg-background p-6">
    <section className="w-full max-w-md rounded-2xl border border-white/10 bg-card p-6 text-center">
      <h1 className="text-2xl font-semibold">{inactive ? "حسابك لم يُفعّل بعد" : "دخول CapitalGuard"}</h1>
      {inactive ? <ol className="mt-4 list-decimal space-y-2 ps-5 text-start text-sm leading-6 text-muted-foreground">
        <li>ارجع إلى محادثتك الخاصة مع بوت CapitalGuard في تيليجرام وأرسل <bdi dir="ltr" className="font-mono">/start</bdi>.</li>
        <li>إذا طلب البوت الاشتراك في قناة التحديثات، انضم إليها ثم اضغط زر التحقق في المحادثة.</li>
        <li>بعد أن يؤكد البوت التفعيل، افتح التطبيق من قائمته مرة أخرى.</li>
      </ol> : <p className="mt-3 text-sm leading-6 text-muted-foreground">
        {recheck && <>لم تصل بيانات إطلاق Telegram إلى هذه الصفحة بعد. </>}
        افتح CapitalGuard من زر التطبيق داخل تيليجرام. للإنشاء، أرسل <bdi dir="ltr" className="font-mono">/newrec</bdi> في محادثتك الخاصة مع البوت ثم اختر زر الإنشاء داخل الرسالة. لا تُعرض بيانات حساب دون تسجيل دخول مثبت.
      </p>}
      {recheck && <button type="button" onClick={recheck} className="mt-4 min-h-11 rounded-xl border border-cyan-300/35 px-4 py-2 text-sm text-cyan-100">تحقق من الإطلاق مجدداً</button>}
    </section>
  </main>;
}

export function WorkspaceAccess({ destination, children }: { destination: WorkspaceDestination; children: ReactNode }) {
  const launch = useTelegramLaunchGate();
  if (launch.state === "missing") return <LoginEntry recheck={launch.recheck} />;
  if (launch.state === "checking") return <main dir="rtl" role="status" className="p-6">{launch.stage === "session" ? "جارٍ مطابقة الجلسة مع حسابك…" : "جارٍ التحقق من إطلاق Telegram…"}</main>;
  if (launch.state === "failed") return <main dir="rtl" role="alert" className="p-6">
    <p>{launch.stage === "session" ? "لم تكتمل مطابقة الجلسة مع حسابك." : "لم يكتمل التحقق من إطلاق Telegram."}</p>
    <p>{TELEGRAM_LAUNCH_REQUIRED}</p>
  </main>;
  if (launch.state !== "verified") return null;
  return <VerifiedWorkspaceAccess key={launch.actor} actor={launch.actor} destination={destination}>{children}</VerifiedWorkspaceAccess>;
}

function VerifiedWorkspaceAccess({ actor, destination, children }: { actor: string; destination: WorkspaceDestination; children: ReactNode }) {
  const { user, loading, error, refresh } = useAuth();
  const inFlight = useRef(false);
  const [checking, setChecking] = useState(false);
  const retry = async () => {
    if (inFlight.current) return;
    inFlight.current = true;
    setChecking(true);
    try {
      await refresh();
    } catch {
      // The account hook owns the failure state. Do not surface transport details.
    } finally {
      inFlight.current = false;
      setChecking(false);
    }
  };
  if (checking) return <main dir="rtl" role="status" className="p-6">جارٍ إعادة التحقق من صلاحيتك…</main>;
  if (loading) return <main dir="rtl" role="status" className="p-6">جارٍ التحقق من صلاحيتك…</main>;
  if (error) return <main dir="rtl" className="flex min-h-screen items-center justify-center bg-background p-6">
    <section className="w-full max-w-md rounded-2xl border border-white/10 bg-card p-6 text-center">
      <div role="alert">
        <h1 className="text-2xl font-semibold">تعذر التحقق من صلاحية حسابك</h1>
        <p className="mt-3 text-sm leading-6 text-muted-foreground">لا تُعرض بيانات العمل حتى ينجح التحقق. يمكنك إعادة المحاولة من هذه الصفحة.</p>
      </div>
      <button type="button" className="mt-4 min-h-11 rounded-xl border border-cyan-300/35 px-4 py-2 text-sm text-cyan-100" onClick={() => void retry()}>
        أعد التحقق من الصلاحية
      </button>
    </section>
  </main>;
  if (user && user.openId !== actor) return <main dir="rtl" role="alert" className="p-6">{TELEGRAM_LAUNCH_REQUIRED}</main>;
  if (!user || user.role === "user") return <LoginEntry inactive={user?.role === "user"}/>;
  if (!canOpenWorkspace(user.role, destination, user.canCreateRecommendation)) {
    const reason = destination === "create"
      ? "إنشاء التوصيات للمحللين المفعّلين. حسابك متداول — يمكنك متابعة التوصيات وتنبيهاتها، وطلب الترقية لمحلل من البوت في تيليجرام."
      : destination === "operations"
        ? "الإدارة لمالك النظام وحده. حسابك لا يملك هذه الصلاحية، ولا تظهر لك بيانات الإدارة."
        : "هذه الوجهة ليست لدور حسابك الحالي. ما يفتحها هو الدور المسمى في قائمة التنقل بجانبها.";
    return <main dir="rtl" className="flex min-h-screen items-center justify-center bg-background p-6">
      <section className="w-full max-w-md rounded-2xl border border-white/10 bg-card p-6 text-center" role="alert">
        <h1 className="text-2xl font-semibold">هذه الوجهة ليست لدورك</h1>
        <p className="mt-3 text-sm leading-6 text-muted-foreground">{reason}</p>
        <nav aria-label="ما يمكنك فتحه" className="mt-5 flex flex-wrap justify-center gap-2">
          <Link className="inline-flex min-h-11 items-center rounded-xl bg-cyan-300 px-4 text-sm font-medium text-slate-950" href="/portfolio">مراكزي وتوصياتي</Link>
          <Link className="inline-flex min-h-11 items-center rounded-xl border border-white/15 px-4 text-sm" href="/recommendations">التوصيات المتتبعة</Link>
          <Link className="inline-flex min-h-11 items-center rounded-xl border border-white/15 px-4 text-sm" href="/analysts">المحللون</Link>
        </nav>
      </section>
    </main>;
  }
  return <>{children}</>;
}
