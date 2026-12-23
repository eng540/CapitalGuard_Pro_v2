import React from "react";
import { useTelegramLaunchGate } from "@/components/TmaBridge";
import { Button } from "@/components/ui/button";
import { ArrowLeft, BarChart3, Bell, ShieldCheck } from "lucide-react";
import { Link } from "wouter";
import { workspacePaths } from "@shared/workspace-access";

// The working bot is the entry and the support channel. An operator can
// point the face at another bot without a code change.
const botUsername = (import.meta.env.VITE_TELEGRAM_BOT_USERNAME as string | undefined)
  ?.replace(/^@/, "") || "cg_test_lab_540_bot";
export const telegramBotUrl = `https://t.me/${botUsername}`;

export default function Home() {
  const insideWorkspace = useTelegramLaunchGate().state === "verified";
  return <div dir="rtl" className="min-h-screen bg-[#07101d] text-slate-100">
    <header className="mx-auto flex max-w-6xl items-center justify-between px-6 py-5">
      <div className="flex items-center gap-3">
        <div className="grid h-10 w-10 place-items-center rounded-2xl bg-gradient-to-br from-cyan-300 to-violet-500 text-slate-950">
          <ShieldCheck className="h-5 w-5" aria-hidden="true" />
        </div>
        <p className="font-semibold tracking-tight">CapitalGuard</p>
      </div>
      <a href="/methodology" className="inline-flex min-h-11 items-center text-sm text-slate-300 underline-offset-4 hover:text-white hover:underline">المنهجية</a>
    </header>
    <main className="mx-auto max-w-6xl px-6 pb-20 pt-10 lg:pt-20">
      <section aria-labelledby="entry-heading" className="max-w-3xl">
        <p className="text-sm font-medium text-cyan-200">للمتداولين والمحللين في تيليجرام</p>
        <h1 id="entry-heading" className="mt-4 text-4xl font-semibold leading-tight tracking-tight lg:text-6xl">
          كل توصية بسجلها الكامل، من النشر إلى الإغلاق
        </h1>
        <p className="mt-5 max-w-xl text-base leading-7 text-slate-300">
          للمحلل: أنشئ توصيتك وراجعها قبل نشرها في قناتك، وتابع أحداثها ونتائجها بحصصها ومتبقيها.
          للمتداول: تابع التوصيات التي اخترتها وتصلك أحداثها أولاً بأول. لا ينفّذ CapitalGuard صفقاتٍ نيابةً عنك.
        </p>
        <div className="mt-7 flex flex-wrap gap-3">
          {insideWorkspace
            ? <Button asChild size="lg" className="min-h-11 bg-cyan-300 text-slate-950 hover:bg-cyan-200">
                <Link href={workspacePaths.positions}>افتح مساحة العمل <ArrowLeft className="ms-2 h-4 w-4" aria-hidden="true" /></Link>
              </Button>
            : <Button asChild size="lg" className="min-h-11 bg-cyan-300 text-slate-950 hover:bg-cyan-200">
                <a href={telegramBotUrl}>افتح في تيليجرام <ArrowLeft className="ms-2 h-4 w-4" aria-hidden="true" /></a>
              </Button>}
          <Button asChild size="lg" variant="outline" className="min-h-11 border-white/12 bg-white/[.03]">
            <a href="/methodology">اقرأ المنهجية</a>
          </Button>
        </div>
        {!insideWorkspace
          ? <p className="mt-3 max-w-xl text-sm leading-6 text-slate-300">
              ابدأ من البوت في تيليجرام، ثم افتح التطبيق من قائمته بعد تفعيل وصولك. للدعم راسل البوت نفسه.
            </p> : null}
      </section>
      <section className="mt-16 grid gap-4 md:grid-cols-3" aria-label="ما يقدمه CapitalGuard">
        <Feature icon={<BarChart3 aria-hidden="true" />} title="سجل توصية واحد"
          copy="بطاقة القناة وسجل التوصية والتنبيهات من مصدر واحد: أهداف بحصصها، نتيجة بأساسها، ومتبقٍّ معلن دائماً." />
        <Feature icon={<Bell aria-hidden="true" />} title="حدث واحد لا إغراق"
          copy="إشعار واحد لكل حدث جديد يستبدل سابقه في القناة، وتنبيهاتك الخاصة محفوظة في مركز تنبيهاتك." />
        <Feature icon={<ShieldCheck aria-hidden="true" />} title="نتيجة بلا اختراع"
          copy="لا رقم بلا أساس، ولا نتيجة لصفقة لم تدخل، وعبارة التكاليف بجانب كل نتيجة مفصلة." />
      </section>
    </main>
  </div>;
}

function Feature({ icon, title, copy }: { icon: React.ReactNode; title: string; copy: string }) {
  return <article className="rounded-3xl border border-white/8 bg-white/[.025] p-6">
    <span className="inline-flex rounded-2xl bg-cyan-300/10 p-3 text-cyan-200">{icon}</span>
    <h2 className="mt-5 text-lg font-semibold">{title}</h2>
    <p className="mt-3 text-sm leading-6 text-slate-300">{copy}</p>
  </article>;
}
