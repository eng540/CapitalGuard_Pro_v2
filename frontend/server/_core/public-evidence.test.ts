import { createHash, webcrypto } from "node:crypto";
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

async function start() {
  const app = express();
  registerPublicEvidence(app);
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
  const result = {textContent: "", replaceChildren(...chunks: {textContent?: string}[]) {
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
  f.digest("next");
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
