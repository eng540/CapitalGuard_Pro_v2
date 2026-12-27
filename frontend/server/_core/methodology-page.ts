/**
 * Single source for the public methodology page, shared by the Express
 * host and the Cloudflare Pages fetch host so the two never drift.
 * The archive surface stays deferred: callers that must not open it pass
 * archive:false and get the same methodology without any archive link,
 * reference, or navigation entry.
 */
export const evidenceStyles = `:root{color-scheme:dark;background:#071020;color:#ecf2fc;font:16px/1.75 system-ui,sans-serif}*{box-sizing:border-box}body{margin:0}a{color:#a8f1fd}a:focus-visible,button:focus-visible,input:focus-visible{outline:3px solid #a8f1fd;outline-offset:4px}header,main,footer{max-width:67rem;margin:auto;padding:1rem 1.25rem}header{display:flex;align-items:center;gap:1.5rem;flex-wrap:wrap;border-bottom:1px solid #2f3f56}header a:first-child{color:#fff;font-weight:700;text-decoration:none;letter-spacing:.04em}nav{display:flex;gap:1rem;flex-wrap:wrap}.hero{padding:3rem 0 2rem;max-width:49rem}.tag{color:#a8f1fd;font-weight:700}h1{font-size:clamp(2.1rem,6vw,4rem);line-height:1.18;margin:.25rem 0 1.1rem}h2{font-size:1.28rem;margin:.2rem 0 .7rem}.muted{color:#b6c6dd}.grid{display:grid;grid-template-columns:repeat(auto-fit,minmax(min(100%,16rem),1fr));gap:1rem}article,form,.status{background:#101d30;border:1px solid #324660;border-radius:1rem;padding:1.2rem}form{max-width:45rem}label{display:block;margin:.8rem 0 .4rem}input{display:block;width:100%;background:#071020;color:#ecf2fc;border:1px solid #70869f;border-radius:.45rem;padding:.65rem;font:inherit}button{padding:.65rem 1.15rem;margin-top:.95rem;background:#a8f1fd;border:0;border-radius:.55rem;color:#071020;font:inherit;font-weight:750;cursor:pointer}output{display:block;overflow-wrap:anywhere;margin-top:1rem}code,bdi{overflow-wrap:anywhere}footer{margin-top:2.5rem;color:#b6c6dd;border-top:1px solid #2f3f56}::selection{background:#a8f1fd;color:#071020}`;

export const METHODOLOGY_CSP =
  "default-src 'none'; style-src 'unsafe-inline'; script-src 'none'; form-action 'none'; base-uri 'none'; frame-ancestors 'none'";

const methodologyHead = `<section class="hero"><p class="tag">منهجية القياس · CapitalGuard</p><h1>ما الذي يثبته السجل؟</h1><p class="muted">نوضح كيف نقرأ توصية منشورة وكيف نميّز نتيجة سوق عن إعلان المصدر أو قرار إداري. لا تحتاج إلى حساب لقراءة هذه الصفحة.</p></section>
<section class="grid" aria-label="قواعد القياس">
<article><h2>المصدر والسوق</h2><p>نسمي السوق ومصدر السعر في بطاقة القياس. تُقرأ صفقات <bdi>Binance Spot</bdi> و<bdi>Binance USD-M</bdi> على مسارين منفصلين؛ لا يحل سعر أحدهما محل الآخر، ولا يعامل سعر المؤشر أو سعر العلامة كآخر صفقة.</p></article>
<article><h2>الوقت والدليل</h2><p>وقت صفقة السوق، ووقت حفظ الحدث، ووقت إشعاره أوقات مختلفة. قرب السعر ليس إصابة، والإصابة المرصودة لا تثبت تنفيذ أمر في حساب. إذا لم يُثبت العبور، نذكر أن دليله غير متاح.</p></article>
<article><h2>المقام والاستبعادات</h2><p>نسبة الفوز تُعرض مع عدد الحالات المغلقة ذات النتيجة المقاسة وفي نافذتها. نسمي ما استُبعد وسببه، ونبقي الخسائر المؤهلة والتعادل في السجل. الإغلاق الإداري بلا نتيجة سوق لا يدخل في المقام أو في R.</p></article>
<article><h2>الحصص والنتائج</h2><p>النتائج الجزئية تظهر بحصصها. يُوزن عائد السعر بالحصص المثبتة، ولا تُنسب نتيجة للباقي من دون دليل. العائد السعري ليس عائد رأس مال ولا يتضمن الرسوم أو تنفيذ صفقة ما لم يُذكر خلاف ذلك بدليل مستقل.</p></article>
<article><h2>النطاق العام</h2><p>تُعرض المواد المأذون بنشرها فقط. غياب الدليل أو التغطية ليس صفراً، والملف الخاص لا يصبح عاماً لأنه يحمل معرّفاً.</p></article>
</section>`;
const methodologyArchiveArticle = `<article><h2>بصمة الأرشيف</h2><p>تطابق البصمة يعني أن البايتات لم تتغير قياساً إلى المرجع المستقل الذي اخترته. لا يثبت وحده اكتمال السجل، أو صحة الادعاءات، أو زمن نشره.</p><a href="/archive/verify">افتح أداة التحقق</a></article>`;

export function methodologyContent(archive: boolean): string {
  if (!archive) return methodologyHead;
  const close = methodologyHead.lastIndexOf("</section>");
  return methodologyHead.slice(0, close) + methodologyArchiveArticle + methodologyHead.slice(close);
}

export function evidencePage(
  title: string, description: string, content: string,
  opts: { script?: string; extraStyles?: string; archiveNav?: boolean } = {},
): string {
  const script = opts.script ?? "";
  const nav = opts.archiveNav === false
    ? '<a href="/methodology">المنهجية</a>'
    : '<a href="/methodology">المنهجية</a><a href="/archive/verify">تحقق البصمة</a>';
  return `<!doctype html><html lang="ar" dir="rtl"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1"><meta name="description" content="${description}"><title>${title} | CapitalGuard</title><style>${evidenceStyles}${script ? opts.extraStyles ?? "" : ""}</style></head><body><header><a href="/">CapitalGuard</a><nav aria-label="دليل الأدلة">${nav}</nav></header><main>${content}</main><footer>CapitalGuard · قياس الأدلة، لا تنفيذ صفقات.</footer>${script ? `<script>${script}</script>` : ""}</body></html>`;
}

export function methodologyPageHtml(
  opts: { archive: boolean; referenceHtml?: string; privacyHtml?: string },
): string {
  return evidencePage(
    "منهجية القياس",
    "سوق السعر، توقيت العبور، المقام والاستبعادات وكيف نقرأ نتائج التوصيات.",
    methodologyContent(opts.archive) + (opts.referenceHtml ?? "") + (opts.privacyHtml ?? ""),
    { archiveNav: opts.archive },
  );
}
