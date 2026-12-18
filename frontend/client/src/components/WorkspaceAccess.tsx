import React, { type ReactNode, useRef, useState } from "react";
import { Link } from "wouter";
import { useAuth } from "@/_core/hooks/useAuth";
import { canOpenWorkspace, type WorkspaceDestination } from "@shared/workspace-access";

export function LoginEntry({ inactive = false }: { inactive?: boolean }) {
  return <main dir="rtl" className="flex min-h-screen items-center justify-center bg-background p-6">
    <section className="w-full max-w-md rounded-2xl border border-white/10 bg-card p-6 text-center">
      <h1 className="text-2xl font-semibold">{inactive ? "الحساب غير مفعّل في Core" : "دخول CapitalGuard"}</h1>
      <p className="mt-3 text-sm leading-6 text-muted-foreground">{inactive ? "لا تتوفر وجهات العمل لهذا الحساب. فعّل حسابك لدى CapitalGuard ثم افتح التطبيق من Telegram مرة أخرى." : "افتح التطبيق من زر Web App داخل بوت CapitalGuard في Telegram لتسجيل الدخول. لا تتاح وجهات العمل من دون حساب مفعّل."}</p>
    </section>
  </main>;
}

export function WorkspaceAccess({ destination, children }: { destination: WorkspaceDestination; children: ReactNode }) {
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
  if (checking) return <main dir="rtl" role="status" className="p-6">جارٍ إعادة التحقق من صلاحية Core…</main>;
  if (loading) return <main dir="rtl" role="status" className="p-6">جارٍ التحقق من صلاحية Core…</main>;
  if (error) return <main dir="rtl" className="flex min-h-screen items-center justify-center bg-background p-6">
    <section className="w-full max-w-md rounded-2xl border border-white/10 bg-card p-6 text-center">
      <div role="alert">
        <h1 className="text-2xl font-semibold">تعذر التحقق من صلاحية Core</h1>
        <p className="mt-3 text-sm leading-6 text-muted-foreground">لا تُعرض بيانات العمل حتى ينجح التحقق. يمكنك إعادة المحاولة من هذه الصفحة.</p>
      </div>
      <button type="button" className="mt-4 rounded-xl border border-cyan-300/35 px-4 py-2 text-sm text-cyan-100" onClick={() => void retry()}>
        أعد التحقق من الصلاحية
      </button>
    </section>
  </main>;
  if (!user || user.role === "user") return <LoginEntry inactive={user?.role === "user"}/>;
  if (!canOpenWorkspace(user.role, destination, user.canCreateRecommendation)) return <main dir="rtl" className="p-6"><h1 className="text-2xl font-semibold">لا يسمح دورك بفتح هذه الوجهة</h1>{destination === "create" && <p className="mt-2 text-muted-foreground">يتطلب الإنشاء حساب محلل نشط في Core.</p>}<Link className="mt-4 inline-block text-cyan-300 underline" href="/portfolio">مراكزي وتوصياتي</Link></main>;
  return <>{children}</>;
}
