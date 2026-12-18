import React from "react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { cleanup, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import type { PublicChannelAudit } from "../../../server/channel-audit";

const mock = vi.hoisted(() => ({
  start: vi.fn(), publicStatus: vi.fn(), forwardList: vi.fn(), forwardStatus: vi.fn(), refresh: vi.fn(),
}));
vi.mock("@/lib/trpc", () => ({ trpc: { capitalguard: { channelAudit: {
  start: { useMutation: () => ({ mutateAsync: mock.start, isPending: false }) },
  publicStatus: { useQuery: mock.publicStatus }, forwardList: { useQuery: mock.forwardList },
  forwardStatus: { useQuery: mock.forwardStatus },
} } } }));
import { ChannelAuditEntry } from "./ChannelAuditEntry";

const saved: PublicChannelAudit = {
  id: 91, link: "https://t.me/arabic_example", kind: "PUBLIC_CHANNEL_PREVIEW", phase: "FINISHED",
  failure: null, pages: 3, max_pages: 3, max_posts: 60, observed: 60,
  observed_at: "2026-12-18T10:00:00Z", scope_start: "2026-10-17T10:00:00Z", scope_end: "2026-12-16T10:00:00Z",
  limit_reached: true, scope_complete: true, window_hours: 24, min_sample: 20, min_coverage_percent: 80,
  report: { observed: 60, denominator: 53, excluded: 7, non_auditable: 45, fully_replayed: 8, pending: 0,
    coverage: { numerator: 8, denominator: 53 }, exclusion_reasons: { DUPLICATE_TEXT: 7 },
    non_auditable_reasons: { EDIT_MARKER_VISIBLE: 4, STANDALONE_LEVELS_NOT_PROVEN: 41 }, sample_outcomes: null },
  price_sources: [{ name: "CORE_OTHER_FIXTURE", status: "UNVERIFIABLE", as_of: "2026-12-18T11:00:00Z" }],
};

function response(audit: PublicChannelAudit | null = null) { return { data: { audit }, refetch: mock.refresh }; }

beforeEach(() => {
  vi.clearAllMocks();
  mock.publicStatus.mockReturnValue(response());
  mock.forwardList.mockReturnValue({ data: { forwards: [] } });
  mock.forwardStatus.mockReturnValue({});
  mock.start.mockResolvedValue({ id: 91 });
});
afterEach(cleanup);

describe("scoped historical channel audit entry", () => {
  it("starts a normalized public profile once and loads the returned private id", async () => {
    render(<ChannelAuditEntry scopeKey="fixture-actor" />);
    fireEvent.change(screen.getByRole("textbox", { name: "رابط صفحة القناة" }), { target: {value: "t.me/s/Arabic_Example"} });
    fireEvent.click(screen.getByRole("button", { name: "ابدأ التدقيق" }));
    await waitFor(() => expect(mock.publicStatus).toHaveBeenLastCalledWith({ scopeKey: "fixture-actor", auditId: 91 }, expect.anything()));
    expect(mock.start).toHaveBeenCalledTimes(1);
    expect(mock.start).toHaveBeenCalledWith({ link: "https://t.me/arabic_example" });
  });

  it.each(["https://t.me/+nope", "https://t.me/arabic_example/77", "https://elsewhere.test/arabic_example"])("rejects %s without Core write", link => {
    render(<ChannelAuditEntry scopeKey="fixture-actor" />);
    fireEvent.change(screen.getByRole("textbox", { name: "رابط صفحة القناة" }), { target: {value: link} });
    fireEvent.click(screen.getByRole("button", { name: "ابدأ التدقيق" }));
    expect(screen.getByRole("alert").textContent).toMatch(/رابط صفحة قناة عامة/);
    expect(mock.start).not.toHaveBeenCalled();
  });

  it("shows upstream read progress without presenting unstaged zero counts as a report", () => {
    mock.publicStatus.mockReturnValue(response({ ...saved, phase: "READING", observed: 20, pages: 1 }));
    render(<ChannelAuditEntry scopeKey="fixture-actor" />);
    expect(screen.getByRole("status").textContent).toMatch(/شوهد 20/);
    expect(screen.queryByText("المقام بعد الاستبعادات")).toBeNull();
    expect(screen.queryByRole("heading", {name: "نتيجة العينة"})).toBeNull();
  });

  it("shows real progress and never submits another audit while that one runs", () => {
    mock.publicStatus.mockReturnValue(response({ ...saved, phase: "PROCESSING", report: {...saved.report,
      pending: 45, non_auditable: 0, non_auditable_reasons: {} } }));
    render(<ChannelAuditEntry scopeKey="fixture-actor" />);
    expect(screen.getByRole("status").textContent).toMatch(/عولج 15 من 60/);
    fireEvent.change(screen.getByRole("textbox", { name: "رابط صفحة القناة" }), { target: {value: saved.link} });
    expect((screen.getByRole("button", { name: "ابدأ التدقيق" }) as HTMLButtonElement).disabled).toBe(true);
  });

  it("shows an age warning without treating the job as interrupted or allowing another start", () => {
    mock.publicStatus.mockReturnValue(response({ ...saved, phase: "PROCESSING", age_seconds: 1260, age_warning: true }));
    const { rerender } = render(<ChannelAuditEntry scopeKey="fixture-actor" />);
    expect(screen.getByText(/مضى 21 دقيقة/).textContent).toContain("الحجز ما زال قائماً");
    expect(screen.getByRole("status").textContent).toContain("جارٍ استخراج");
    expect(screen.queryByText(/توقف التدقيق/)).toBeNull();
    fireEvent.change(screen.getByRole("textbox", { name: "رابط صفحة القناة" }), { target: { value: saved.link } });
    expect((screen.getByRole("button", { name: "ابدأ التدقيق" }) as HTMLButtonElement).disabled).toBe(true);
    mock.publicStatus.mockReturnValue(response({ ...saved, age_seconds: 1260, age_warning: false }));
    rerender(<ChannelAuditEntry scopeKey="fixture-actor" />);
    expect(screen.queryByText(/الحجز ما زال قائماً/)).toBeNull();
  });

  it("restores saved numbers, gives denominator and lack of a verdict, and presents a provider-neutral name", () => {
    mock.publicStatus.mockReturnValue(response(saved));
    render(<ChannelAuditEntry scopeKey="fixture-actor" />);
    const result = within(screen.getByRole("region", {name: "نتيجة العينة"}));
    expect(result.getByText("المقام بعد الاستبعادات").nextElementSibling?.textContent).toBe("53");
    expect(result.getByText("تغطية المحاكاة").nextElementSibling?.textContent).toBe("8 / 53");
    expect(result.getByText(/معاينة عامة غير موثقة/)).toBeTruthy();
    expect(result.getByText(/لا يظهر ملخص أداء/)).toBeTruthy();
    expect(result.getByText("CORE_OTHER_FIXTURE")).toBeTruthy();
    expect(result.queryByText(/أُغلقت عند/)).toBeNull();
  });

  it("lists proven forwards privately without transferring a link or starting a public audit", () => {
    mock.forwardList.mockReturnValue({ data: { forwards: [{ id: 22, published_at: "2026-12-16T10:00:00Z" }] } });
    render(<ChannelAuditEntry scopeKey="fixture-actor" />);
    fireEvent.click(screen.getByRole("button", {name: "إعادة توجيه مثبتة"}));
    expect(screen.queryByRole("textbox")).toBeNull();
    fireEvent.change(screen.getByRole("combobox", {name: "رسالة محفوظة"}), { target: {value: "22"} });
    expect(mock.forwardStatus).toHaveBeenLastCalledWith({ scopeKey: "fixture-actor", receiptId: 22 }, expect.objectContaining({enabled: true}));
    expect(mock.start).not.toHaveBeenCalled();
  });
});
