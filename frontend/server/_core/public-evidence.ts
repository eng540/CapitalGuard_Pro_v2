import { createHash } from "node:crypto";
import type { Express } from "express";

const styles = `:root{color-scheme:dark;background:#071020;color:#ecf2fc;font:16px/1.75 system-ui,sans-serif}*{box-sizing:border-box}body{margin:0}a{color:#a8f1fd}a:focus-visible,button:focus-visible,input:focus-visible{outline:3px solid #a8f1fd;outline-offset:4px}header,main,footer{max-width:67rem;margin:auto;padding:1rem 1.25rem}header{display:flex;align-items:center;gap:1.5rem;flex-wrap:wrap;border-bottom:1px solid #2f3f56}header a:first-child{color:#fff;font-weight:700;text-decoration:none;letter-spacing:.04em}nav{display:flex;gap:1rem;flex-wrap:wrap}.hero{padding:3rem 0 2rem;max-width:49rem}.tag{color:#a8f1fd;font-weight:700}h1{font-size:clamp(2.1rem,6vw,4rem);line-height:1.18;margin:.25rem 0 1.1rem}h2{font-size:1.28rem;margin:.2rem 0 .7rem}.muted{color:#b6c6dd}.grid{display:grid;grid-template-columns:repeat(auto-fit,minmax(min(100%,16rem),1fr));gap:1rem}article,form,.status{background:#101d30;border:1px solid #324660;border-radius:1rem;padding:1.2rem}form{max-width:45rem}label{display:block;margin:.8rem 0 .4rem}input{display:block;width:100%;background:#071020;color:#ecf2fc;border:1px solid #70869f;border-radius:.45rem;padding:.65rem;font:inherit}button{padding:.65rem 1.15rem;margin-top:.95rem;background:#a8f1fd;border:0;border-radius:.55rem;color:#071020;font:inherit;font-weight:750;cursor:pointer}output{display:block;overflow-wrap:anywhere;margin-top:1rem}code,bdi{overflow-wrap:anywhere}footer{margin-top:2.5rem;color:#b6c6dd;border-top:1px solid #2f3f56}::selection{background:#a8f1fd;color:#071020}`;
const verifier = `const form=document.querySelector('#verify');const out=document.querySelector('#result');
const artifact=document.querySelector('#artifact');const reference=document.querySelector('#expected');
let comparison=0;
const invalidate=()=>{comparison+=1;out.textContent='تغيّر الملف أو البصمة. أعد المقارنة.';};
artifact.addEventListener('change',invalidate);reference.addEventListener('input',invalidate);
form.addEventListener('submit',async(e)=>{e.preventDefault();const attempt=++comparison;out.textContent='جارٍ فحص الملف على هذا الجهاز…';
const f=artifact.files[0];const expected=reference.value.trim().toLowerCase();
const isCurrent=()=>attempt===comparison&&f===artifact.files[0]&&expected===reference.value.trim().toLowerCase();
if(!f||f.size>8388608||!(/^[a-f0-9]{64}$/).test(expected)){out.textContent='اختر ملفاً لا يتجاوز 8 ميبيبايت وأدخل بصمة SHA-256 صحيحة من مصدر مستقل.';return;}
try{const bytes=await f.arrayBuffer();if(!isCurrent())return;
const hash=Array.from(new Uint8Array(await crypto.subtle.digest('SHA-256',bytes)),b=>b.toString(16).padStart(2,'0')).join('');
if(!isCurrent())return;
const digest=document.createElement('bdi');digest.dir='ltr';digest.textContent='SHA-256: '+hash;
out.replaceChildren(document.createTextNode(hash===expected?'مطابقة بايتات الملف للبصمة المدخلة.':'الملف لا يطابق البصمة المدخلة.'),document.createElement('br'),digest);
}catch{if(isCurrent())out.textContent='تعذّر حساب البصمة في هذا المتصفح. افتح الصفحة عبر HTTPS، أو احسب SHA-256 بأداة محلية مستقلة.';}});`;
const verifierHash = createHash("sha256").update(verifier).digest("base64");

const methodology = `<section class="hero"><p class="tag">منهجية القياس · CapitalGuard</p><h1>ما الذي يثبته السجل؟</h1><p class="muted">نوضح كيف نقرأ توصية منشورة وكيف نميّز نتيجة سوق عن إعلان المصدر أو قرار إداري. لا تحتاج إلى حساب لقراءة هذه الصفحة.</p></section>
<section class="grid" aria-label="قواعد القياس">
<article><h2>المصدر والسوق</h2><p>نسمي السوق ومصدر السعر في بطاقة القياس. تُقرأ صفقات <bdi>Binance Spot</bdi> و<bdi>Binance USD-M</bdi> على مسارين منفصلين؛ لا يحل سعر أحدهما محل الآخر، ولا يعامل سعر المؤشر أو سعر العلامة كآخر صفقة.</p></article>
<article><h2>الوقت والدليل</h2><p>وقت صفقة السوق، ووقت حفظ الحدث، ووقت إشعاره أوقات مختلفة. قرب السعر ليس إصابة، والإصابة المرصودة لا تثبت تنفيذ أمر في حساب. إذا لم يُثبت العبور، نذكر أن دليله غير متاح.</p></article>
<article><h2>المقام والاستبعادات</h2><p>نسبة الفوز تُعرض مع عدد الحالات المغلقة ذات النتيجة المقاسة وفي نافذتها. نسمي ما استُبعد وسببه، ونبقي الخسائر المؤهلة والتعادل في السجل. الإغلاق الإداري بلا نتيجة سوق لا يدخل في المقام أو في R.</p></article>
<article><h2>الحصص والنتائج</h2><p>النتائج الجزئية تظهر بحصصها. يُوزن عائد السعر بالحصص المثبتة، ولا تُنسب نتيجة للباقي من دون دليل. العائد السعري ليس عائد رأس مال ولا يتضمن الرسوم أو تنفيذ صفقة ما لم يُذكر خلاف ذلك بدليل مستقل.</p></article>
<article><h2>النطاق العام</h2><p>تُعرض المواد المأذون بنشرها فقط. غياب الدليل أو التغطية ليس صفراً، والملف الخاص لا يصبح عاماً لأنه يحمل معرّفاً.</p></article>
<article><h2>بصمة الأرشيف</h2><p>تطابق البصمة يعني أن البايتات لم تتغير قياساً إلى المرجع المستقل الذي اخترته. لا يثبت وحده اكتمال السجل، أو صحة الادعاءات، أو زمن نشره.</p><a href="/archive/verify">افتح أداة التحقق</a></article></section>`;
const archive = `<section class="hero"><p class="tag">الأرشيف · تحقق مستقل</p><h1>قارن بصمة ملف</h1><p class="muted">التحقق هنا من بايتات ملفك، دون حساب أو رفع للملف. قارنها ببصمة حصلت عليها من سجل مستقل، لا من الملف نفسه.</p></section><p class="status">لم تُدرج في هذه الصفحة بعد لقطة يومية منشورة ذات بصمة مثبتة خارجياً. مطابقة ملف محلي ليست إثبات نشر أو توقيع.</p>
<form id="verify"><label for="artifact">ملف الأرشيف (حتى 8 ميبيبايت)</label><input id="artifact" type="file" required><label for="expected">بصمة SHA-256 من المرجع المستقل</label><input id="expected" type="text" dir="ltr" required minlength="64" maxlength="64" inputmode="text" autocomplete="off" spellcheck="false"><button type="submit">قارن البصمة</button><output id="result" aria-live="polite" dir="auto"></output></form>
<noscript><p>إذا لم يكن JavaScript متاحاً، احسب بصمة الملف بأداة SHA-256 محلية وقارنها بالمرجع المستقل.</p></noscript>`;

function page(title: string, description: string, content: string, script = "") {
  return `<!doctype html><html lang="ar" dir="rtl"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1"><meta name="description" content="${description}"><title>${title} | CapitalGuard</title><style>${styles}</style></head><body><header><a href="/">CapitalGuard</a><nav aria-label="دليل الأدلة"><a href="/methodology">المنهجية</a><a href="/archive/verify">تحقق البصمة</a></nav></header><main>${content}</main><footer>CapitalGuard · قياس الأدلة، لا تنفيذ صفقات.</footer>${script ? `<script>${script}</script>` : ""}</body></html>`;
}

// Only these explicitly listed, session-independent documents are CDN-cacheable.
// No live rows, credentials, user identifiers or conditional session result enter this renderer.
export function registerPublicEvidence(app: Express) {
  const docs = [
    ["/methodology", page("منهجية القياس", "سوق السعر، توقيت العبور، المقام والاستبعادات وكيف نقرأ نتائج التوصيات.", methodology), false],
    ["/archive/verify", page("التحقق من بصمة الأرشيف", "تحقق محلي من بصمة ملف SHA-256 مقابل مرجع مستقل دون حساب أو رفع.", archive, verifier), true],
  ] as const;
  for (const [path, html, hasScript] of docs) {
    app.get(path, (_req, res) => {
      res.set({
        "Cache-Control": "public, max-age=300, s-maxage=3600",
        "Content-Security-Policy": `default-src 'none'; style-src 'unsafe-inline'; script-src ${hasScript ? `'sha256-${verifierHash}'` : "'none'"}; form-action 'none'; base-uri 'none'; frame-ancestors 'none'`,
        "Referrer-Policy": "no-referrer", "X-Content-Type-Options": "nosniff",
      }).type("html").status(200).send(html);
    });
  }
  app.use("/archive", (_req, res) => {
    res.set({"X-Robots-Tag":"noindex", "Cache-Control":"no-store"}).status(404).type("html")
      .send(page("لقطة غير متاحة", "لا توجد لقطة منشورة في المسار المطلوب.", '<section class="hero"><h1>هذه اللقطة غير متاحة</h1><p>لم تُنشر لقطة في هذا المسار.</p><a href="/archive/verify">تحقق من ملف لديك</a></section>'));
  });
}
