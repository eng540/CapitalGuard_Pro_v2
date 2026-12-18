import { createHash, webcrypto } from "node:crypto";
import { mkdtemp, rm, writeFile } from "node:fs/promises";
import { tmpdir } from "node:os";
import { join } from "node:path";
import { runInNewContext } from "node:vm";
import { createServer, type Server } from "node:http";
import express from "express";
import { afterEach, describe, expect, it } from "vitest";
import { registerPublicEvidence } from "./public-evidence";

let server: Server | undefined;
afterEach(async () => {
  const s = server;
  server = undefined;
  if (s) await new Promise<void>(resolve => s.close(() => resolve()));
});

async function start(env: NodeJS.ProcessEnv = {}) {
  const app = express();
  registerPublicEvidence(app, env);
  app.get("/portfolio", (_req, res) => res.status(401).send("workspace authorization unchanged"));
  const s = createServer(app);
  server = s;
  await new Promise<void>(resolve => s.listen(0, "127.0.0.1", resolve));
  const address = s.address();
  if (!address || typeof address === "string") throw new Error("Missing loopback address");
  return `http://127.0.0.1:${address.port}`;
}

describe("public evidence documents", () => {
  it("serves identical cacheable no-account HTML without reading cookies, sessions or Core", async () => {
    const base = await start();
    const open = await fetch(`${base}/methodology`);
    const cookie = await fetch(`${base}/methodology`, {headers: {cookie: "arbitrary=private", authorization: "Bearer untrusted"}});
    const anonymous = await open.text();
    expect(open.status).toBe(200);
    expect(anonymous).toEqual(await cookie.text());
    expect(open.headers.get("set-cookie")).toBeNull();
    expect(open.headers.get("cache-control")).toContain("s-maxage=3600");
    expect(anonymous).toContain('lang="ar" dir="rtl"');
    expect(anonymous).toContain("عدد الحالات المغلقة ذات النتيجة المقاسة");
    expect(anonymous).toContain("لا يدخل في المقام أو في R");
    expect(anonymous).toContain("لا يتوفر مرجع لقطة منشورة يمكن التحقق منه الآن");
    expect(anonymous).not.toMatch(/[a-f0-9]{64}/);
    expect(anonymous).not.toMatch(/\/api\/trpc|TelegramWebApp|arbitrary=private/);
    expect((await fetch(`${base}/portfolio`)).status).toBe(401);
  });

  it("explicitly distinguishes local SHA-256 comparison from a published day, blocks network & fallback form writes", async () => {
    const base = await start();
    const response = await fetch(`${base}/archive/verify`);
    const html = await response.text();
    const script = html.match(/<script>([\s\S]*?)<\/script>/)?.[1];
    expect(response.status).toBe(200);
    expect(script).toBeTruthy();
    const hash = createHash("sha256").update(script!).digest("base64");
    expect(response.headers.get("content-security-policy")).toContain(`script-src 'sha256-${hash}'`);
    expect(response.headers.get("content-security-policy")).toContain("default-src 'none'");
    expect(response.headers.get("content-security-policy")).toContain("form-action 'none'");
    expect(script).toContain('crypto.subtle.digest(\'SHA-256\'');
    expect(script).not.toContain("fetch(");
    expect(html).toContain("لم تُدرج في هذه الصفحة بعد لقطة يومية منشورة");
    const absent = await fetch(`${base}/archive/2026-12-17`);
    expect(absent.status).toBe(404);
    expect(absent.headers.get("x-robots-tag")).toBe("noindex");
  });
});

function verifierFixture(script: string) {
  const listeners = new Map<string, (e: {preventDefault: () => void}) => Promise<void> | void>();
  const file = {files: [] as {size: number; arrayBuffer: () => Promise<ArrayBuffer>}[]};
  const expected = {value: ""};
  const result = {textContent: "", dataset: {state: "idle"}, replaceChildren(...chunks: {textContent?: string}[]) {
    this.textContent = chunks.map(c => c.textContent ?? "").join(" ");
  }};
  const handle = (id: string) => (event: string, fn: (e: {preventDefault: () => void}) => Promise<void> | void) =>
    listeners.set(`${id}:${event}`, fn);
  const form = {addEventListener: handle("form")};
  const document = {
    querySelector(selector: string) {
      if (selector === "#verify") return form;
      if (selector === "#artifact") return {...file, get files() {return file.files;}, addEventListener: handle("file")};
      if (selector === "#expected") return {...expected, get value() {return expected.value;}, addEventListener: handle("expected")};
      return result;
    },
    createElement: () => ({}),
    createTextNode: (textContent: string) => ({textContent}),
  };
  runInNewContext(script, {document, crypto: webcrypto});
  const dispatch = (id: string, event: string) => listeners.get(`${id}:${event}`)?.({preventDefault() {}});
  const submit = () => dispatch("form", "submit");
  const select = (raw: string, bytes?: Promise<ArrayBuffer>) => {
    const value = Uint8Array.from(Buffer.from(raw));
    file.files = [{size: value.length, arrayBuffer: () => bytes ?? Promise.resolve(value.buffer)}];
    dispatch("file", "change");
  };
  const digest = (raw: string) => {
    expected.value = createHash("sha256").update(raw).digest("hex");
    dispatch("expected", "input");
  };
  return {result, submit, select, digest};
}

it("clears an old comparison when either selected file or input digest changes", async () => {
  const base = await start();
  const script = (await (await fetch(`${base}/archive/verify`)).text()).match(/<script>([\s\S]*?)<\/script>/)![1];
  const f = verifierFixture(script);
  f.select("previous"); f.digest("previous");
  await f.submit();
  expect(f.result.textContent).toContain("مطابقة بايتات الملف");
  expect(f.result.dataset.state).toBe("match");
  f.digest("next");
  expect(f.result.dataset.state).toBe("stale");
  expect(f.result.textContent).not.toContain("مطابقة بايتات الملف");
  f.select("next");
  await f.submit();
  expect(f.result.textContent).toContain("مطابقة بايتات الملف");
  f.select("unverified");
  expect(f.result.textContent).not.toContain("مطابقة بايتات الملف");
});

it("does not let a slow older file comparison overwrite the newer visible result", async () => {
  const base = await start();
  const script = (await (await fetch(`${base}/archive/verify`)).text()).match(/<script>([\s\S]*?)<\/script>/)![1];
  const f = verifierFixture(script);
  let finish: (x: ArrayBuffer) => void = () => {};
  const waiting = new Promise<ArrayBuffer>(resolve => { finish = resolve; });
  f.select("old", waiting); f.digest("old");
  const old = f.submit();
  f.select("new"); f.digest("new");
  await f.submit();
  const visible = f.result.textContent;
  expect(visible).toContain(createHash("sha256").update("new").digest("hex"));
  finish(Uint8Array.from(Buffer.from("old")).buffer);
  await old;
  expect(f.result.textContent).toBe(visible);
});

it('downloads exact scoped UTC snapshot only with separately released matching digest; links current verifier', async () => {
  const day = '2026-12-16';
  const artifact = Buffer.from(JSON.stringify({contract:'capitalguard_daily_snapshot_v1', manifest:{day_utc:day,
    contract:'capitalguard_daily_fingerprint_v1', signature_status:'NOT_SIGNED', anchor_status:'NOT_ANCHORED', scopes:[{}]}, reports:[{}]}));
  const expected = createHash('sha256').update(artifact).digest('hex');
  const dir = await mkdtemp(join(tmpdir(), 'cg-archive-test-'));
  const path = join(dir, `${day}.json`);
  try {
    await writeFile(path, artifact);
    const base = await start({CAPITALGUARD_DAILY_ARCHIVE_DIR:dir, CAPITALGUARD_DAILY_ARCHIVE_RELEASES:JSON.stringify({[day]:expected})});
    const method = await fetch(`${base}/methodology`, {headers:{cookie:"arbitrary=private"}});
    const methodHtml = await method.text();
    expect(method.status).toBe(200);
    expect(method.headers.get("set-cookie")).toBeNull();
    expect(method.headers.get("cache-control")).toBe("no-store");
    expect(methodHtml).toContain("مرجع بصمة الأرشيف المنشور");
    expect(methodHtml).toContain(expected);
    expect(methodHtml).toContain(`/archive/${day}`);
    expect(methodHtml).toContain(`/archive/verify?day=${day}`);
    expect(methodHtml).toContain("اللقطة غير موقّعة وغير مثبتة خارجياً");
    expect(methodHtml).not.toMatch(/capitalguard_daily_snapshot|arbitrary=private|<script|snapshot\.json/);
    const listing = await fetch(`${base}/archive/${day}`);
    expect(listing.status).toBe(200);
    const html = await listing.text();
    expect(html).toContain(expected);
    expect(html).toContain(`/archive/${day}/snapshot.json`);
    expect(html).toContain(`/archive/verify?day=${day}`);
    expect(html).toContain('غير موقّعة');
    const download = await fetch(`${base}/archive/${day}/snapshot.json`);
    expect(download.status).toBe(200);
    expect(download.headers.get('content-disposition')).toMatch(/attachment.*\.json/);
    const original = Buffer.from(await download.arrayBuffer());
    expect(original).toEqual(artifact);
    expect(createHash('sha256').update(original).digest('hex')).toBe(expected);
    const verify = await fetch(`${base}/archive/verify?day=${day}`);
    const verificationPage = await verify.text();
    expect(verificationPage).toContain(`value="${expected}"`);
    expect(verificationPage).toContain('id="verify" class="cg-evidence-form"');
    const script = verificationPage.match(/<script>([\s\S]*?)<\/script>/)![1];
    const verifier = verifierFixture(script);
    verifier.select(original.toString('utf8'));
    verifier.digest(original.toString('utf8'));
    await verifier.submit();
    expect(verifier.result.textContent).toContain('مطابقة بايتات الملف');
    expect(await (await fetch(`${base}/archive/verify`)).text()).toContain(`/archive/${day}`);
    expect((await fetch(`${base}/archive/${day}?day=${day}&day=2026-12-15`)).status).toBe(404);
    expect((await fetch(`${base}/archive/2026-12-15/snapshot.json`)).status).toBe(404);
    const changed = Buffer.from(artifact); changed[changed.length-2] ^= 1;
    verifier.select(changed.toString('utf8'));
    await verifier.submit();
    expect(verifier.result.textContent).toContain('الملف لا يطابق البصمة');
    expect(verifier.result.dataset.state).toBe("mismatch");
    await writeFile(path, changed);
    const tampered = await fetch(`${base}/methodology`);
    expect(tampered.headers.get("cache-control")).toBe("no-store");
    const tamperedHtml = await tampered.text();
    expect(tamperedHtml).toContain("لا يتوفر مرجع لقطة منشورة يمكن التحقق منه الآن");
    expect(tamperedHtml).not.toContain(expected);
    for (const view of [day, `${day}/snapshot.json`, `verify?day=${day}`]) {
      const denied = await fetch(`${base}/archive/${view}`);
      expect(denied.status).toBe(404);
      expect(denied.headers.get('cache-control')).toBe('no-store');
    }
  } finally { await rm(dir, {recursive:true, force:true}); }
});


it('does not publish a staged file by presence, and fails closed on a wrong-day artifact', async () => {
  const day = '2026-12-16';
  const staged = Buffer.from(JSON.stringify({contract:'capitalguard_daily_snapshot_v1', manifest:{day_utc:'2026-12-15',
    contract:'capitalguard_daily_fingerprint_v1', signature_status:'NOT_SIGNED', anchor_status:'NOT_ANCHORED', scopes:[{}]}, reports:[{}]}));
  const dir = await mkdtemp(join(tmpdir(), 'cg-archive-default-'));
  const hash = createHash('sha256').update(staged).digest('hex');
  try {
    await writeFile(join(dir, `${day}.json`), staged);
    const hidden = await start({CAPITALGUARD_DAILY_ARCHIVE_DIR:dir});
    expect((await fetch(`${hidden}/archive/${day}/snapshot.json`)).status).toBe(404);
    expect(await (await fetch(`${hidden}/methodology`)).text()).not.toContain(hash);
    const old = server!;
    server = undefined;
    await new Promise<void>(resolve => old.close(() => resolve()));
    const wrong = await start({CAPITALGUARD_DAILY_ARCHIVE_DIR:dir, CAPITALGUARD_DAILY_ARCHIVE_RELEASES:JSON.stringify({[day]:hash})});
    expect((await fetch(`${wrong}/archive/${day}/snapshot.json`)).status).toBe(404);
    expect(await (await fetch(`${wrong}/methodology`)).text()).not.toContain(hash);
  } finally { await rm(dir, {recursive:true, force:true}); }
});

it('shares labeled RTL, keyboard-friendly controls with the verifier and its status region', async () => {
  const base = await start();
  const html = await (await fetch(`${base}/archive/verify`)).text();
  expect(html).toContain('id="verify" class="cg-evidence-form"');
  expect(html).toContain('for="artifact"');
  expect(html).toContain('for="expected"');
  expect(html).toMatch(/<input\b[^>]*id="expected"[^>]*dir="ltr"/);
  expect(html).toContain('class="cg-evidence-action"');
  expect(html).toContain('aria-live="polite"');
  expect(html).toContain('min-block-size:var(--cg-evidence-target)');
  expect(html).toContain('--cg-evidence-target:44px');
  const content = await (await fetch(`${base}/methodology`)).text();
  expect(content).not.toContain('--cg-evidence-target');
});
