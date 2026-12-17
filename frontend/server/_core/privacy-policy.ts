import type { Express } from 'express';
import { z } from 'zod';

const text = z.string().trim().min(1).max(1500);
const policy = z.object({
  version: text,
  effectiveDate: z.iso.date(),
  operator: text,
  identityRetention: text,
  workspaceRetention: text,
  contentRetention: text,
  operationsRetention: text,
  recipientsAndRegions: text,
  purposesAndBasis: text,
  deletionProcess: text,
  contact: z.url({ protocol: /^https$/ }).max(512).refine(value => {
    try { const url = new URL(value); return !url.username && !url.password && !url.hash; }
    catch { return false; }
  }),
}).strict();

function readApprovedPolicy(env: NodeJS.ProcessEnv) {
  const raw = env.CAPITALGUARD_PRIVACY_APPROVED_POLICY_JSON;
  if (!raw || Buffer.byteLength(raw) > 24_576) return null;
  try {
    const result = policy.safeParse(JSON.parse(raw));
    if (!result.success || result.data.effectiveDate > new Date().toISOString().slice(0, 10)) return null;
    return result.data;
  } catch { return null; }
}

const escape = (value: string) => value.replace(/[&<>"']/g, char => ({
  '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;',
}[char]!));
const styles = `:root{color-scheme:dark;color:#ecf2fc;background:#071020;font:16px/1.75 system-ui,sans-serif}body{margin:0}header,main{max-width:42rem;margin:auto;padding:1rem 1.25rem}header{border-bottom:1px solid #304258}h1{font-size:clamp(1.8rem,6vw,3rem);line-height:1.2;margin:0 0 .75rem}h2{font-size:1.2rem;margin:0 0 .45rem}p,dd{margin:0 0 .75rem}dl{margin:0}dt{font-weight:700}dd{margin-inline-start:0}section{margin-block:1rem;padding:1rem;border-radius:.75rem;border:1px solid #344962;background:#101d30}a{color:#a8f1fd}a:focus-visible{outline:3px solid #a8f1fd;outline-offset:4px}main{overflow-wrap:anywhere}bdi{unicode-bidi:isolate}`;

function render(title: string, body: string) {
  return `<!doctype html><html lang="ar" dir="rtl"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1"><title>${title} | CapitalGuard</title><style>${styles}</style></head><body><header><a href="/">CapitalGuard</a></header><main><h1>${title}</h1>${body}</main></body></html>`;
}

function documentBody(current: z.infer<typeof policy>) {
  const e = escape;
  return `<p>المسؤول عن البيانات: ${e(current.operator)}.</p><p>السريان: <bdi>${e(current.effectiveDate)}</bdi> · النسخة: <bdi>${e(current.version)}</bdi></p>
<section><h2>ما البيانات التي نحفظها ولماذا؟</h2><dl>
<dt>الحساب والدخول</dt><dd>يحفظ البوت معرّف حساب Telegram والاسم الأول واسم المستخدم إن وجد، لربط الحساب والتحقق من صلاحية الوصول. تحفظ مساحة العمل بيانات تسجيل الدخول اللازمة وتستخدم ملف ارتباط للجلسة؛ قد يحتفظ متصفحك بتفضيلات العرض.</dd>
<dt>المتابعة والمحتوى</dt><dd>نحفظ ما تدخله للمتابعة أو التدقيق وسجل الأحداث والنشر. قد تصل بيانات مصدر الرسالة إذا أعدت توجيهها عبر Telegram. لا ترسل كلمات سر أو رموز تحقق أو معلومات شخصية لآخرين.</dd>
<dt>الغرض وأساس المعالجة</dt><dd>${e(current.purposesAndBasis)}</dd></dl></section>
<section><h2>كم نحتفظ بالبيانات؟</h2><dl>
<dt>الحساب والجلسة</dt><dd>${e(current.identityRetention)}</dd>
<dt>سجل المتابعة والنشر</dt><dd>${e(current.workspaceRetention)}</dd>
<dt>المحتوى والمرفقات وطوابير إعادة المحاولة</dt><dd>${e(current.contentRetention)}</dd>
<dt>سجلات التشغيل والدعم والنسخ الاحتياطية</dt><dd>${e(current.operationsRetention)}</dd></dl></section>
<section><h2>من يتلقى البيانات وأين تُعالج؟</h2><p>${e(current.recipientsAndRegions)}</p><p>تُرسل رسائل البوت عبر Telegram، وتطبق عليه <a href="https://telegram.org/privacy/">سياسة Telegram</a>.</p></section>
<section><h2>كيف تطلب حذف بياناتك؟</h2><p>${e(current.deletionProcess)}</p><p><a href="${e(current.contact)}">طريقة التواصل لطلبات الخصوصية</a>. لا ترسل كلمة سر أو رمز تحقق.</p></section>`;
}

/** Returns whether the approved policy can be shown in Web navigation. No session or I/O. */
export function registerPrivacyPolicy(app: Express, env = process.env): boolean {
  if (env.CAPITALGUARD_PRIVACY_POLICY_ENABLED !== 'true') return false;
  const current = readApprovedPolicy(env);
  const body = current
    ? render('سياسة الخصوصية', documentBody(current))
    : render('سياسة الخصوصية غير متاحة', '<p>تعذّر عرض السياسة الآن. لا تبدأ التسجيل قبل قراءتها.</p>');
  app.get('/privacy', (_req, res) => res.status(current ? 200 : 503).set({
    'Cache-Control': 'no-store',
    'Content-Security-Policy': "default-src 'none'; style-src 'unsafe-inline'; script-src 'none'; form-action 'none'; base-uri 'none'; frame-ancestors 'none'",
    'Referrer-Policy': 'no-referrer',
    'X-Content-Type-Options': 'nosniff',
    ...(!current && { 'X-Robots-Tag': 'noindex' }),
  }).type('html').send(body));
  return current !== null;
}
