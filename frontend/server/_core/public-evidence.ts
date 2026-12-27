import { createHash } from "node:crypto";
import { constants } from "node:fs";
import { open } from "node:fs/promises";
import { isAbsolute, join } from "node:path";
import type { Express, Request, Response } from "express";
import { evidenceControlStyles, evidenceField, evidenceResult, evidenceSubmit } from "./public-evidence-controls";

const styles = `:root{color-scheme:dark;background:#071020;color:#ecf2fc;font:16px/1.75 system-ui,sans-serif}*{box-sizing:border-box}body{margin:0}a{color:#a8f1fd}a:focus-visible,button:focus-visible,input:focus-visible{outline:3px solid #a8f1fd;outline-offset:4px}header,main,footer{max-width:67rem;margin:auto;padding:1rem 1.25rem}header{display:flex;align-items:center;gap:1.5rem;flex-wrap:wrap;border-bottom:1px solid #2f3f56}header a:first-child{color:#fff;font-weight:700;text-decoration:none;letter-spacing:.04em}nav{display:flex;gap:1rem;flex-wrap:wrap}.hero{padding:3rem 0 2rem;max-width:49rem}.tag{color:#a8f1fd;font-weight:700}h1{font-size:clamp(2.1rem,6vw,4rem);line-height:1.18;margin:.25rem 0 1.1rem}h2{font-size:1.28rem;margin:.2rem 0 .7rem}.muted{color:#b6c6dd}.grid{display:grid;grid-template-columns:repeat(auto-fit,minmax(min(100%,16rem),1fr));gap:1rem}article,form,.status{background:#101d30;border:1px solid #324660;border-radius:1rem;padding:1.2rem}form{max-width:45rem}label{display:block;margin:.8rem 0 .4rem}input{display:block;width:100%;background:#071020;color:#ecf2fc;border:1px solid #70869f;border-radius:.45rem;padding:.65rem;font:inherit}button{padding:.65rem 1.15rem;margin-top:.95rem;background:#a8f1fd;border:0;border-radius:.55rem;color:#071020;font:inherit;font-weight:750;cursor:pointer}output{display:block;overflow-wrap:anywhere;margin-top:1rem}code,bdi{overflow-wrap:anywhere}footer{margin-top:2.5rem;color:#b6c6dd;border-top:1px solid #2f3f56}::selection{background:#a8f1fd;color:#071020}`;
const verifier = `const form=document.querySelector('#verify');const out=document.querySelector('#result');
const artifact=document.querySelector('#artifact');const reference=document.querySelector('#expected');
let comparison=0;
const announce=(state,message)=>{out.dataset.state=state;out.textContent=message;};
const invalidate=()=>{comparison+=1;announce('stale','تغيّر الملف أو البصمة. أعد المقارنة.');};
artifact.addEventListener('change',invalidate);reference.addEventListener('input',invalidate);
form.addEventListener('submit',async(e)=>{e.preventDefault();const attempt=++comparison;announce('checking','جارٍ فحص الملف على هذا الجهاز…');
const f=artifact.files[0];const expected=reference.value.trim().toLowerCase();
const isCurrent=()=>attempt===comparison&&f===artifact.files[0]&&expected===reference.value.trim().toLowerCase();
if(!f||f.size>8388608||!(/^[a-f0-9]{64}$/).test(expected)){announce('invalid','اختر ملفاً لا يتجاوز 8 ميبيبايت وأدخل بصمة SHA-256 صحيحة من مصدر مستقل.');return;}
try{const bytes=await f.arrayBuffer();if(!isCurrent())return;
const hash=Array.from(new Uint8Array(await crypto.subtle.digest('SHA-256',bytes)),b=>b.toString(16).padStart(2,'0')).join('');
if(!isCurrent())return;
const digest=document.createElement('bdi');digest.dir='ltr';digest.textContent='SHA-256: '+hash;
out.dataset.state=hash===expected?'match':'mismatch';
out.replaceChildren(document.createTextNode(hash===expected?'مطابقة بايتات الملف للبصمة المدخلة.':'الملف لا يطابق البصمة المدخلة.'),document.createElement('br'),digest);
}catch{if(isCurrent())announce('unavailable','تعذّر حساب البصمة في هذا المتصفح. افتح الصفحة عبر HTTPS، أو احسب SHA-256 بأداة محلية مستقلة.');}});`;
const verifierHash = createHash("sha256").update(verifier).digest("base64");

const methodology = `<section class="hero"><p class="tag">منهجية القياس · CapitalGuard</p><h1>ما الذي يثبته السجل؟</h1><p class="muted">نوضح كيف نقرأ توصية منشورة وكيف نميّز نتيجة سوق عن إعلان المصدر أو قرار إداري. لا تحتاج إلى حساب لقراءة هذه الصفحة.</p></section>
<section class="grid" aria-label="قواعد القياس">
<article><h2>المصدر والسوق</h2><p>نسمي السوق ومصدر السعر في بطاقة القياس. تُقرأ صفقات <bdi>Binance Spot</bdi> و<bdi>Binance USD-M</bdi> على مسارين منفصلين؛ لا يحل سعر أحدهما محل الآخر، ولا يعامل سعر المؤشر أو سعر العلامة كآخر صفقة.</p></article>
<article><h2>الوقت والدليل</h2><p>وقت صفقة السوق، ووقت حفظ الحدث، ووقت إشعاره أوقات مختلفة. قرب السعر ليس إصابة، والإصابة المرصودة لا تثبت تنفيذ أمر في حساب. إذا لم يُثبت العبور، نذكر أن دليله غير متاح.</p></article>
<article><h2>المقام والاستبعادات</h2><p>نسبة الفوز تُعرض مع عدد الحالات المغلقة ذات النتيجة المقاسة وفي نافذتها. نسمي ما استُبعد وسببه، ونبقي الخسائر المؤهلة والتعادل في السجل. الإغلاق الإداري بلا نتيجة سوق لا يدخل في المقام أو في R.</p></article>
<article><h2>الحصص والنتائج</h2><p>النتائج الجزئية تظهر بحصصها. يُوزن عائد السعر بالحصص المثبتة، ولا تُنسب نتيجة للباقي من دون دليل. العائد السعري ليس عائد رأس مال ولا يتضمن الرسوم أو تنفيذ صفقة ما لم يُذكر خلاف ذلك بدليل مستقل.</p></article>
<article><h2>النطاق العام</h2><p>تُعرض المواد المأذون بنشرها فقط. غياب الدليل أو التغطية ليس صفراً، والملف الخاص لا يصبح عاماً لأنه يحمل معرّفاً.</p></article>
<article><h2>بصمة الأرشيف</h2><p>تطابق البصمة يعني أن البايتات لم تتغير قياساً إلى المرجع المستقل الذي اخترته. لا يثبت وحده اكتمال السجل، أو صحة الادعاءات، أو زمن نشره.</p><a href="/archive/verify">افتح أداة التحقق</a></article></section>`;
const methodologyArchive = (day?: string, hash?: string) => `<section aria-labelledby="methodology-archive" class="status" style="margin-top:1rem"><h2 id="methodology-archive">مرجع بصمة الأرشيف المنشور</h2>${day && hash
  ? `<p>يوم الأرشيف: <bdi>${day}</bdi> (UTC). بصمة <bdi>SHA-256</bdi> من سجل النشر المنفصل عن الملف: <bdi dir="ltr" style="display:block;margin-top:.45rem;text-align:left;font: .8rem/1.5 monospace;word-break:break-all">${hash}</bdi></p><p>اللقطة غير موقّعة وغير مثبتة خارجياً. تطابق البصمة يثبت مطابقة بايتات الملف لهذا المرجع فقط.</p><a href="/archive/${day}">تفاصيل هذه اللقطة</a> · <a href="/archive/verify?day=${day}">تحقق محلياً من البصمة</a>`
  : `<p>غير متاح: لا يتوفر مرجع لقطة منشورة يمكن التحقق منه الآن. لا يدل ذلك على عينة فارغة أو نتيجة صفرية.</p><a href="/archive/verify">قارن ملفاً بمرجع مستقل</a>`}</section>`;
const archive = `<section class="hero"><p class="tag">الأرشيف · تحقق مستقل</p><h1>قارن بصمة ملف</h1><p class="muted">التحقق هنا من بايتات ملفك، دون حساب أو رفع للملف. قارنها ببصمة حصلت عليها من سجل مستقل، لا من الملف نفسه.</p></section><p class="status">لم تُدرج في هذه الصفحة بعد لقطة يومية منشورة ذات بصمة مثبتة خارجياً. مطابقة ملف محلي ليست إثبات نشر أو توقيع.</p>
<form id="verify" class="cg-evidence-form">${evidenceField({id:"artifact",type:"file"}, "ملف الأرشيف (حتى 8 ميبيبايت)")}${evidenceField({id:"expected",type:"digest"}, "بصمة SHA-256 من المرجع المستقل")}${evidenceSubmit("قارن البصمة")}${evidenceResult()}</form>
<noscript><p>إذا لم يكن JavaScript متاحاً، احسب بصمة الملف بأداة SHA-256 محلية وقارنها بالمرجع المستقل.</p></noscript>`;

function page(title: string, description: string, content: string, script = "") {
  return `<!doctype html><html lang="ar" dir="rtl"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1"><meta name="description" content="${description}"><title>${title} | CapitalGuard</title><style>${styles}${script ? evidenceControlStyles : ""}</style></head><body><header><a href="/">CapitalGuard</a><nav aria-label="دليل الأدلة"><a href="/methodology">المنهجية</a><a href="/archive/verify">تحقق البصمة</a></nav></header><main>${content}</main><footer>CapitalGuard · قياس الأدلة، لا تنفيذ صفقات.</footer>${script ? `<script>${script}</script>` : ""}</body></html>`;
}

/** Methodology alone, without archive snapshot: served by Pages host so the
 * page opens even with no legacy origin; archive stays post-launch. */
export function methodologyPageHtml(): string {
  return page("منهجية القياس", "سوق السعر، توقيت العبور، المقام والاستبعادات وكيف نقرأ نتائج التوصيات.", methodology);
}

const MAX_SNAPSHOT_BYTES = 8 * 1024 * 1024;
const SHA256 = /^[a-f0-9]{64}$/;
const UTC_DAY = /^\d{4}-\d{2}-\d{2}$/;

function completedDay(day: string) {
  if (!UTC_DAY.test(day)) return false;
  const start = Date.parse(`${day}T00:00:00Z`);
  return Number.isFinite(start) && new Date(start).toISOString().slice(0, 10) === day &&
    start + 86_400_000 <= Date.now();
}

function releaseRegister(env: NodeJS.ProcessEnv): Map<string, string> {
  const value = env.CAPITALGUARD_DAILY_ARCHIVE_RELEASES;
  if (!value || value.length > 32_768) return new Map();
  try {
    const entries = Object.entries(JSON.parse(value));
    if (!entries.every(([day, hash]) => completedDay(day) && typeof hash === 'string' && SHA256.test(hash))) return new Map();
    return new Map(entries as [string, string][]);
  } catch { return new Map(); }
}

async function readReleasedSnapshot(dir: string | undefined, day: string, hash: string | undefined) {
  if (!dir || !isAbsolute(dir) || !hash || !completedDay(day)) return null;
  try {
    const file = await open(join(dir, `${day}.json`), constants.O_RDONLY | constants.O_NOFOLLOW | constants.O_NONBLOCK);
    try {
      const stat = await file.stat();
      if (!stat.isFile() || stat.size < 1 || stat.size > MAX_SNAPSHOT_BYTES) return null;
      // Read at most the supported limit even if the file changes after stat.
      const buffer = Buffer.alloc(stat.size + 1);
      let offset = 0;
      while (offset < buffer.length) {
        const { bytesRead } = await file.read(buffer, offset, buffer.length - offset, offset);
        if (!bytesRead) break;
        offset += bytesRead;
      }
      if (offset !== stat.size) return null;
      const bytes = buffer.subarray(0, stat.size);
      if (createHash('sha256').update(bytes).digest('hex') !== hash) return null;
      const snapshot = JSON.parse(bytes.toString('utf8'));
      const manifest = snapshot?.manifest;
      if (snapshot?.contract !== 'capitalguard_daily_snapshot_v1' ||
          manifest?.contract !== 'capitalguard_daily_fingerprint_v1' || manifest.day_utc !== day ||
          manifest.signature_status !== 'NOT_SIGNED' || manifest.anchor_status !== 'NOT_ANCHORED' ||
          !Array.isArray(manifest.scopes) || !manifest.scopes.length || !Array.isArray(snapshot.reports) ||
          snapshot.reports.length !== manifest.scopes.length) return null;
      return {bytes, hash};
    } finally { await file.close(); }
  } catch { return null; }
}

function htmlResponse(res: Response, html: string, opts: {script?: boolean; published?: boolean} = {}) {
  res.set({
    "Cache-Control": opts.published ? "no-store" : "public, max-age=300, s-maxage=3600",
    "Content-Security-Policy": `default-src 'none'; style-src 'unsafe-inline'; script-src ${opts.script ? `'sha256-${verifierHash}'` : "'none'"}; form-action 'none'; base-uri 'none'; frame-ancestors 'none'`,
    "Referrer-Policy": "no-referrer", "X-Content-Type-Options": "nosniff",
  }).type("html").status(200).send(html);
}

function missingSnapshot(res: Response) {
  res.set({"X-Robots-Tag":"noindex", "Cache-Control":"no-store"}).status(404).type("html")
    .send(page("لقطة غير متاحة", "لا توجد لقطة منشورة في المسار المطلوب.", '<section class="hero"><h1>هذه اللقطة غير متاحة</h1><p>لا تتوفر لقطة منشورة في هذا المسار.</p><a href="/archive/verify">تحقق من ملف لديك</a></section>'));
}

const referenceLinks = (day: string, hash: string) => `<p class="status">لقطة يوم <bdi>${day}</bdi> (UTC)، غير موقّعة وغير مثبتة خارجياً. <a href="/archive/${day}/snapshot.json">تنزيل الملف المعياري JSON</a><br>بصمة SHA-256 من سجل النشر المنفصل عن الملف: <bdi>${hash}</bdi></p>`;
const verifyHtml = (body: string) => page("التحقق من بصمة الأرشيف", "تحقق محلي من بصمة ملف SHA-256 مقابل مرجع مستقل دون حساب أو رفع.", body, verifier);

// The archive is default-denied, with no live query or user session. Only frozen bytes individually
// approved in a separate release record can be served, and the digest field is never read from them.
export function registerPublicEvidence(app: Express, env = process.env, privacyAvailable = false) {
  const dir = env.CAPITALGUARD_DAILY_ARCHIVE_DIR;
  const releases = releaseRegister(env);
  const latest = Array.from(releases.keys()).sort().at(-1);
  const read = (day: string) => readReleasedSnapshot(dir, day, releases.get(day));
  const query = (req: Request) => new URLSearchParams(req.originalUrl.split('?', 2)[1] || '');
  app.get('/methodology', async (_req, res) => {
    const snapshot = latest ? await read(latest) : null;
    const reference = snapshot ? methodologyArchive(latest, snapshot.hash) : methodologyArchive();
    const privacy = privacyAvailable ? '<p><a href="/privacy">سياسة الخصوصية</a></p>' : "";
    return htmlResponse(res, page("منهجية القياس", "سوق السعر، توقيت العبور، المقام والاستبعادات وكيف نقرأ نتائج التوصيات.",
      methodology + reference + privacy), {published: !!latest});
  });
  app.get('/archive/verify', async (req, res) => {
    const params = query(req);
    const day = params.get('day');
    if (day === null && !params.size) {
      const available = latest && await read(latest);
      const body = latest && available
        ? archive.replace(/<p class="status">.*?<\/p>/, `${referenceLinks(latest, available.hash)}<p><a href="/archive/${latest}">تفاصيل يوم الأرشيف</a></p>`)
        : archive;
      return htmlResponse(res, verifyHtml(body), {script:true, published:!!latest});
    }
    if (!day || params.size !== 1) return missingSnapshot(res);
    const snapshot = await read(day);
    if (!snapshot) return missingSnapshot(res);
    const body = archive.replace(/<p class="status">.*?<\/p>/, referenceLinks(day, snapshot.hash))
      .replace('id="expected"', `id="expected" value="${snapshot.hash}"`);
    return htmlResponse(res, verifyHtml(body), {script:true, published:true});
  });
  app.get(['/archive/:day/snapshot.json','/archive/:day'], async (req, res) => {
    const day = req.params.day;
    if (query(req).size) return missingSnapshot(res);
    const snapshot = await read(day);
    if (!snapshot) return missingSnapshot(res);
    if (req.path.endsWith('/snapshot.json')) {
      return res.set({"Cache-Control":"no-store", "X-Content-Type-Options":"nosniff", "Referrer-Policy":"no-referrer",
        "Content-Disposition":`attachment; filename="capitalguard-archive-${day}.json"`})
        .type('application/json').status(200).send(snapshot.bytes);
    }
    return htmlResponse(res, page(`أرشيف ${day}`, 'لقطة يومية غير موقّعة، دون ادعاء تثبيت خارجي.',
      `<section class="hero"><h1>لقطة الأرشيف اليومية</h1></section>${referenceLinks(day, snapshot.hash)}<p>يحدد البيان حدود نطاق النشر والمقام والاستبعادات. لا يثبت التطابق منشأً أو توقيعاً أو اكتمالاً خارج النطاق.</p><p><a href="/archive/verify?day=${day}">تحقق محلياً من الملف بعد تنزيله</a></p>`), {published:true});
  });
  app.use('/archive', (_req, res) => missingSnapshot(res));
}
