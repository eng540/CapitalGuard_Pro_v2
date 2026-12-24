import { Button } from "@/components/ui/button";
import { Link } from "wouter";
import { telegramBotUrl } from "@/lib/face";

// Neutral 404 in the system theme: it never reveals whether a record or
// recommendation exists, and every exit works.
export default function NotFound() {
  return <main dir="rtl" lang="ar" className="flex min-h-screen items-center justify-center bg-[#07101d] px-4 text-slate-100">
    <section className="w-full max-w-lg rounded-3xl border border-white/10 bg-card/75 p-8 text-center">
      <h1 className="text-4xl font-bold">404</h1>
      <h2 className="mt-2 text-xl font-semibold">الصفحة غير موجودة</h2>
      <p className="mt-3 leading-relaxed text-slate-300">
        الرابط الذي فتحته لا يقود إلى صفحة قائمة. تحقق من الرابط، أو عد إلى وجه يعمل.
      </p>
      <div className="mt-6 flex flex-col justify-center gap-3 sm:flex-row">
        <Button asChild className="min-h-11"><Link href="/portfolio">مراكزي</Link></Button>
        <Button asChild variant="outline" className="min-h-11"><Link href="/">الصفحة الرئيسية</Link></Button>
        <Button asChild variant="ghost" className="min-h-11"><a href={telegramBotUrl}>الدعم عبر البوت في تيليجرام</a></Button>
      </div>
    </section>
  </main>;
}
