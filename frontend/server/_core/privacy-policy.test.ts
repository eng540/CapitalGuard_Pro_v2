import { createServer, type Server } from 'node:http';
import express from 'express';
import { afterEach, expect, it } from 'vitest';
import { registerPrivacyPolicy } from './privacy-policy';
import { registerPublicEvidence } from './public-evidence';

const fixture = {
  version: 'test-1', effectiveDate: '2026-01-01', operator: 'جهة اصطناعية للاختبار <script>inert</script>',
  identityRetention: 'مدة الحساب في العينة: 30 يومًا؛ والجلسة: 8 ساعات.',
  workspaceRetention: 'مدة المتابعة في العينة: 30 يومًا.',
  contentRetention: 'مدة المرفقات في العينة: 7 أيام.',
  operationsRetention: 'مدة التسجيل في العينة: يومان.',
  recipientsAndRegions: 'مكان معالجة اصطناعي للاختبار، غير مستخدم في الإنتاج.',
  purposesAndBasis: 'أغراض العينة: ربط الجلسة والتحقق من الحساب.',
  deletionProcess: 'أرسل طلب حذف من قناة الخصوصية في العينة.', contact: 'https://support.example.test/privacy',
};
let server: Server | undefined;
afterEach(async () => {
  const instance = server;
  server = undefined;
  if (instance) await new Promise<void>(resolve => instance.close(() => resolve()));
});

async function start(env: NodeJS.ProcessEnv) {
  const app = express();
  registerPublicEvidence(app, env, registerPrivacyPolicy(app, env));
  app.use((_req, res) => res.status(404).send('fallback')); // Detect stub routing, not SPA HTML.
  const instance = createServer(app);
  server = instance;
  await new Promise<void>(resolve => instance.listen(0, '127.0.0.1', resolve));
  const address = instance.address();
  if (!address || typeof address === 'string') throw new Error('no loopback server');
  return `http://127.0.0.1:${address.port}`;
}

it('is inert by default, even with a complete policy payload', async () => {
  const base = await start({ CAPITALGUARD_PRIVACY_APPROVED_POLICY_JSON: JSON.stringify(fixture) });
  expect((await fetch(`${base}/privacy`)).status).toBe(404);
  expect(await (await fetch(`${base}/methodology`)).text()).not.toContain('href="/privacy"');
});

it.each([null, {...fixture, identityRetention: ''}, {...fixture, contact: 'javascript:alert(1)'},
  {...fixture, contact: 'https://u:p@sample.test/path'}, {...fixture, effectiveDate: '9999-01-01'}])(
  'does not claim publication without a current, structurally complete config', async payload => {
    const base = await start({ CAPITALGUARD_PRIVACY_POLICY_ENABLED: 'true', CAPITALGUARD_PRIVACY_APPROVED_POLICY_JSON: JSON.stringify(payload) });
    const r = await fetch(`${base}/privacy`);
    expect(r.status).toBe(503);
    expect(r.headers.get('x-robots-tag')).toBe('noindex');
    expect(await r.text()).not.toContain(fixture.operator);
    expect(await (await fetch(`${base}/methodology`)).text()).not.toContain('href="/privacy"');
  },
);

it('serves accessible static Arabic, exact retention and deletion copy, and a public link without sessions', async () => {
  const base = await start({ CAPITALGUARD_PRIVACY_POLICY_ENABLED: 'true', CAPITALGUARD_PRIVACY_APPROVED_POLICY_JSON: JSON.stringify(fixture) });
  const headerless = await fetch(`${base}/privacy`);
  const withCookie = await fetch(`${base}/privacy`, { headers: { cookie: 'private=dummy', authorization: 'Bearer not-a-session' }});
  const html = await headerless.text();
  expect(headerless.status).toBe(200);
  expect(headerless.headers.get('set-cookie')).toBeNull();
  expect(headerless.headers.get('content-security-policy')).toContain("script-src 'none'");
  expect(html).toEqual(await withCookie.text());
  expect(html).toContain('lang="ar" dir="rtl"');
  expect(html).toContain(fixture.identityRetention);
  expect(html).toContain(fixture.deletionProcess);
  expect(html).toContain(`href="${fixture.contact}"`);
  expect(html).toContain('&lt;script&gt;inert&lt;/script&gt;');
  expect(html).not.toMatch(/<script|\/api\/trpc|TelegramWebApp|private=dummy/);
  expect(await (await fetch(`${base}/methodology`)).text()).toContain('href="/privacy"');
});
