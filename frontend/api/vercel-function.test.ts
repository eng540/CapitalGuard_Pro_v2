import { afterAll, describe, expect, it } from "vitest";

const previousKey = process.env.JWT_SECRET;
process.env.JWT_SECRET = "fixture-signing-key-not-used-outside-tests";
const previousVercel = process.env.VERCEL;
process.env.VERCEL = "1";

const modulePromise = import("./[...path]");

afterAll(() => {
  if (previousKey === undefined) delete process.env.JWT_SECRET;
  else process.env.JWT_SECRET = previousKey;
  if (previousVercel === undefined) delete process.env.VERCEL;
  else process.env.VERCEL = previousVercel;
});

describe("Vercel catch-all Function", () => {
  it("exports a request handler without starting a persistent listener", async () => {
    const module = await modulePromise;
    expect(typeof module.default).toBe("function");
  });
});
