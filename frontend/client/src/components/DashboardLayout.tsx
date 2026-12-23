import React from "react";
import { useAuth } from "@/_core/hooks/useAuth";
import { Avatar, AvatarFallback } from "@/components/ui/avatar";
import {
  DropdownMenu,
  DropdownMenuContent,
  DropdownMenuItem,
  DropdownMenuTrigger,
} from "@/components/ui/dropdown-menu";
import { canOpenWorkspace, workspaceDestinations } from "@shared/workspace-access";
import { BriefcaseBusiness, FileClock, Gauge, LogOut, Megaphone, ShieldCheck, UsersRound } from "lucide-react";
import { Link, useLocation } from "wouter";
import { DashboardLayoutSkeleton } from "./DashboardLayoutSkeleton";
import { workspaceSection } from "@/lib/workspace-navigation";

const icons = {
  positions: BriefcaseBusiness,
  create: Megaphone,
  audit: FileClock,
  analysts: UsersRound,
  risk: Gauge,
  operations: ShieldCheck,
};

export default function DashboardLayout({ children }: { children: React.ReactNode }) {
  const { loading, user, logout } = useAuth();
  const [location] = useLocation();
  const section = workspaceSection(location);

  if (loading) return <DashboardLayoutSkeleton />;
  if (!user) return (
    <main dir="rtl" className="flex min-h-screen items-center justify-center bg-background p-6">
      <section className="w-full max-w-md text-center">
        <h1 className="text-2xl font-semibold">سجّل الدخول للمتابعة</h1>
        <p className="my-4 text-sm text-muted-foreground">تتطلب لوحات CapitalGuard مصادقة آمنة قبل الوصول إلى البيانات المالية.</p>
        <p className="rounded-xl border border-cyan-300/15 bg-card p-4 text-sm text-muted-foreground">
          افتح المنصة من زر <strong className="text-foreground">Web App</strong> داخل بوت CapitalGuard على Telegram لإتمام الدخول الآمن.
        </p>
      </section>
    </main>
  );

  const destinations = workspaceDestinations.filter(item => item.inNav);

  return (
    <div dir="rtl" className="min-h-svh bg-background lg:grid lg:grid-cols-[14rem_minmax(0,1fr)] xl:grid-cols-[16rem_minmax(0,1fr)]">
      <header className="border-b border-border bg-sidebar p-3 text-sidebar-foreground lg:sticky lg:top-0 lg:flex lg:h-svh lg:flex-col lg:overflow-y-auto lg:border-b-0 lg:border-e lg:p-5">
        <div className="mb-3 flex items-center justify-between gap-2 lg:mb-6">
          <div className="flex items-center gap-2">
            <span className="grid size-9 shrink-0 place-items-center rounded-xl bg-cyan-300/10 text-cyan-200">
              <ShieldCheck className="size-5" aria-hidden="true" />
            </span>
            <div>
              <p className="text-sm font-semibold" dir="ltr">CapitalGuard</p>
              <p className="text-xs text-muted-foreground">مساحة العمل</p>
            </div>
          </div>
          <DropdownMenu dir="rtl">
            <DropdownMenuTrigger asChild>
              <button type="button" aria-label="قائمة الحساب" className="inline-flex size-10 shrink-0 items-center justify-center rounded-xl border border-border focus-visible:outline-2 focus-visible:outline-cyan-300">
                <Avatar className="size-8"><AvatarFallback className="text-xs">{user.name?.charAt(0).toUpperCase()}</AvatarFallback></Avatar>
              </button>
            </DropdownMenuTrigger>
            <DropdownMenuContent align="end" className="w-52">
              <div className="px-2 py-1.5">
                <p className="truncate text-sm font-medium">{user.name || "-"}</p>
                {user.email ? <p className="truncate text-xs text-muted-foreground"><bdi>{user.email}</bdi></p> : null}
              </div>
              <DropdownMenuItem onClick={logout} className="cursor-pointer text-destructive focus:text-destructive">
                <LogOut className="size-4" aria-hidden="true" /> تسجيل الخروج
              </DropdownMenuItem>
            </DropdownMenuContent>
          </DropdownMenu>
        </div>
        <nav aria-label="محاور CapitalGuard">
          <ul className="grid grid-cols-2 gap-1.5 sm:grid-cols-3 lg:grid-cols-1 lg:gap-2">
            {destinations.map(({ id, path, label, opensAr }) => {
              const Icon = icons[id];
              const active = section === id;
              const open = canOpenWorkspace(user.role, id, user.canCreateRecommendation);
              return <li key={id} className="min-w-0">
                <Link href={path} aria-current={active ? location === path ? "page" : "location" : undefined}
                  aria-label={open ? label : `${label} — ${opensAr}`}
                  className={`flex min-h-11 items-center gap-2 rounded-xl border px-2.5 py-2 text-sm focus-visible:outline-2 focus-visible:outline-cyan-300 lg:px-3 ${active ? "border-cyan-300/30 bg-cyan-300/10 font-semibold text-cyan-100" : "border-transparent bg-white/[.035] text-sidebar-foreground hover:bg-white/[.08]"} ${open ? "" : "opacity-70"}`}>
                  <Icon className="size-4 shrink-0" aria-hidden="true" />
                  <span>{label}{open ? null : <span className="block text-xs text-muted-foreground">{opensAr}</span>}</span>
                </Link>
              </li>;
            })}
          </ul>
        </nav>
      </header>
      <div className="min-w-0 p-4 md:p-6">{children}</div>
    </div>
  );
}
