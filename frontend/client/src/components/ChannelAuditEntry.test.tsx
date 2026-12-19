import React from "react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { act, cleanup, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { channelAuditCopy as copy } from "@shared/arabic-user-copy.generated";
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
  limit_reached: true, scope_complete: true, window_hours: 24, min_sample: 30, min_coverage_percent: 80,
  report: { observed: 60, denominator: 53, excluded: 7, non_auditable: 45, fully_replayed: 8, pending: 0,
    coverage: { numerator: 8, denominator: 53 }, exclusion_reasons: { DUPLICATE_TEXT: 7 },
    non_auditable_reasons: { EDIT_MARKER_VISIBLE: 4, STANDALONE_LEVELS_NOT_PROVEN: 41 }, sample_outcomes: null },
  price_sources: [{ name: "مصدر اختبار", status: "UNVERIFIABLE", as_of: "2026-12-18T11:00:00Z" }],
};

const props = { scopeKey: "fixture-actor", availability: "available" as const, sourceUri: "", onUseAsSource: vi.fn(), onReadDelivery: vi.fn() };
const previewLabel = "معاينة عينة القناة العامة";
const startLabel = "ابدأ تدقيق هذه العينة";
const paste = (value: string) => fireEvent.change(screen.getByRole("textbox", {name: copy.inputLabel}), {target: {value}});
const preview = () => fireEvent.click(screen.getByRole("button", {name: copy.checkLabel}));
const response = (audit: PublicChannelAudit | null = null) => ({ data: { audit }, refetch: mock.refresh });

beforeEach(() => {
  vi.clearAllMocks();
  mock.publicStatus.mockReturnValue(response());
  mock.forwardList.mockReturnValue({ data: { forwards: [] } });
  mock.forwardStatus.mockReturnValue({});
  mock.start.mockResolvedValue({ id: 91 });
});
afterEach(cleanup);

describe("one paste, scope and evidence journey", () => {
  it("starts the exact reviewed public scope once, only after a separate confirmation", async () => {
    render(<ChannelAuditEntry {...props} />);
    expect(screen.getAllByRole("textbox", {name: copy.inputLabel})).toHaveLength(1);
    expect(screen.queryByRole("button", {name:startLabel})).toBeNull();
    paste("t.me/s/Arabic_Example");
    preview();
    expect(screen.getByRole("region", {name: previewLabel}).textContent).toMatch(/60 منشوراً ظاهراً عبر 3 صفحات.*24 ساعة/);
    expect(screen.getByText(saved.link).closest("a")).toBeNull();
    expect(mock.start).not.toHaveBeenCalled();
    expect(props.onUseAsSource).not.toHaveBeenCalled();
    fireEvent.click(screen.getByRole("button", {name:startLabel}));
    fireEvent.click(screen.getByRole("button", {name:startLabel}));
    await waitFor(() => expect(mock.publicStatus).toHaveBeenLastCalledWith({ scopeKey: "fixture-actor", auditId: 91 }, expect.anything()));
    expect(mock.start.mock.calls).toEqual([[{link:saved.link}]]);
  });

  it("withdraws confirmation when the supplied link changes", () => {
    render(<ChannelAuditEntry {...props} />);
    paste(saved.link);
    preview();
    expect(screen.getByRole("button", {name:startLabel})).toBeTruthy();
    paste("t.me/another_example");
    expect(screen.queryByRole("button", {name:startLabel})).toBeNull();
    expect(mock.start).not.toHaveBeenCalled();
  });

  it.each([
    ["https://t.me/+Fixture-invite",copy.privateLink], ["https://t.me/joinchat/fixtureInvite",copy.privateLink],
    ["https://t.me/arabic_example/77",copy.messageLink], ["https://t.me/s/arabic_example/77",copy.messageLink],
    ["https://elsewhere.test/arabic_example",copy.invalidLink],
  ])("does not expand or open %s", (link, label) => {
    render(<ChannelAuditEntry {...props} />);
    paste(link);
    preview();
    expect(screen.getByText(label)).toBeTruthy();
    expect(screen.queryByRole("button", {name:startLabel})).toBeNull();
    expect(mock.start).not.toHaveBeenCalled();
    expect(props.onReadDelivery).not.toHaveBeenCalled();
    expect(props.onUseAsSource).not.toHaveBeenCalled();
  });

  it.each(["closed", "unknown"] as const)("keeps the preview local and mounts no audit RPC when %s", availability => {
    render(<ChannelAuditEntry {...props} availability={availability}/>);
    paste(saved.link);
    preview();
    expect(screen.getByText(copy.linkShapeOnly.detail)).toBeTruthy();
    expect(screen.queryByRole("button", {name:startLabel})).toBeNull();
    expect(screen.queryByRole("button", {name:"إعادة توجيه مثبتة"})).toBeNull();
    for (const fn of [mock.start, mock.publicStatus, mock.forwardList, mock.forwardStatus, props.onReadDelivery]) expect(fn).not.toHaveBeenCalled();
  });

  it("does not start even after preview when authorization cannot load the held result", () => {
    mock.publicStatus.mockReturnValue({isError:true, data:{audit:saved}, refetch:mock.refresh});
    render(<ChannelAuditEntry {...props}/>);
    paste(saved.link);
    preview();
    const start = screen.getByRole("button", {name:startLabel}) as HTMLButtonElement;
    expect(start.disabled).toBe(true);
    expect(screen.queryByRole("region", {name:"نتيجة العينة"})).toBeNull();
    expect(mock.start).not.toHaveBeenCalled();
  });

  it.each([{id:92,link:"https://t.me/another_example"}, {id:91,link:saved.link}])(
    "keeps the saved result distinct and binds the reply to both the requested id and link (%j)", async mismatch => {
    mock.publicStatus.mockImplementation(({auditId}: {auditId?:number}) => response(auditId ? {...saved,...mismatch} : saved));
    render(<ChannelAuditEntry {...props} />);
    paste("t.me/another_example");
    preview();
    expect(screen.getByText(/وليست نتيجة الرابط الذي تعاينه/)).toBeTruthy();
    await act(async () => fireEvent.click(screen.getByRole("button", {name:startLabel})));
    expect(screen.queryByRole("region", {name:"نتيجة العينة"})).toBeNull();
    expect(screen.getByText(/لا تعرض الصفحة نتيجة بديلة/)).toBeTruthy();
  });

  it("shows read progress without publishing unstaged counts", () => {
    mock.publicStatus.mockReturnValue(response({ ...saved, phase: "READING", observed: 20, pages: 1 }));
    render(<ChannelAuditEntry {...props} />);
    expect(screen.getByText(/شوهد 20/)).toBeTruthy();
    expect(screen.queryByText("المقام بعد الاستبعادات")).toBeNull();
    expect(screen.queryByRole("heading", {name: "نتيجة العينة"})).toBeNull();
  });

  it("shows stored progress counts and does not call an excluded item processed", () => {
    mock.publicStatus.mockReturnValue(response({ ...saved, phase: "PROCESSING", report: {...saved.report,
      pending: 45, non_auditable: 0, non_auditable_reasons: {} } }));
    render(<ChannelAuditEntry {...props} />);
    const result = within(screen.getByRole("region", {name:"نتيجة العينة"}));
    expect(result.getByText("محاكاة مكتملة").nextElementSibling?.textContent).toBe("8");
    expect(result.getByText("قيد المعالجة").nextElementSibling?.textContent).toBe("45");
    expect(result.queryByText(/عولج 15/)).toBeNull();
    paste(saved.link);
    preview();
    expect((screen.getByRole("button", {name:startLabel}) as HTMLButtonElement).disabled).toBe(true);
  });

  it("shows reported age without treating the job as interrupted or allowing another start", () => {
    mock.publicStatus.mockReturnValue(response({ ...saved, phase: "PROCESSING", age_seconds: 1260, age_warning: true }));
    const { rerender } = render(<ChannelAuditEntry {...props} />);
    expect(screen.getByText(/مضى 1260 ثانية/).textContent).toContain("الحجز ما زال قائماً");
    expect(screen.getByText(/جارٍ استخراج التوصيات/)).toBeTruthy();
    expect(screen.queryByText(/توقف التدقيق/)).toBeNull();
    paste(saved.link);
    preview();
    expect((screen.getByRole("button", {name:startLabel}) as HTMLButtonElement).disabled).toBe(true);
    mock.publicStatus.mockReturnValue(response({ ...saved, age_seconds: 1260, age_warning: false }));
    rerender(<ChannelAuditEntry {...props} />);
    expect(screen.queryByText(/الحجز ما زال قائماً/)).toBeNull();
  });

  it("restores Core's actual denominator, basis and no-verdict state", () => {
    mock.publicStatus.mockReturnValue(response(saved));
    render(<ChannelAuditEntry {...props} />);
    const result = within(screen.getByRole("region", {name: "نتيجة العينة"}));
    expect(result.getByText("المقام بعد الاستبعادات").nextElementSibling?.textContent).toBe("53");
    expect(result.getByText("تغطية المحاكاة").nextElementSibling?.textContent).toBe("8 من 53");
    expect(result.getByText(/معاينة عامة غير موثقة/)).toBeTruthy();
    expect(result.getByText(/أساس العينة: النص المتاح/)).toBeTruthy();
    expect(result.getByText(/لا يظهر ملخص أداء/)).toBeTruthy();
    expect(result.getByText("مصدر اختبار")).toBeTruthy();
    expect(result.queryByText(/أُغلقت عند/)).toBeNull();
  });

  it.each([[29, false], [30, true], [31, true]] as const)("shows Core's %i completed count and only an admitted tally", (completed, qualified) => {
    mock.publicStatus.mockReturnValue(response({ ...saved, observed: completed, report: {
      observed: completed, denominator: completed, excluded: 0, non_auditable: 0, fully_replayed: completed, pending: 0,
      coverage: {numerator: completed, denominator: completed}, exclusion_reasons: {}, non_auditable_reasons: {},
      sample_outcomes: qualified ? { CLOSED_TARGETS: completed } : null,
    }}));
    render(<ChannelAuditEntry {...props} />);
    const result = within(screen.getByRole("region", {name:"نتيجة العينة"}));
    expect(result.getByText("تغطية المحاكاة").nextElementSibling?.textContent).toBe(`${completed} من ${completed}`);
    if (qualified) {
      expect(result.getByText("نتائج المحاكاة المكتملة في هذه العينة فقط")).toBeTruthy();
    } else {
      expect(result.queryByText("نتائج المحاكاة المكتملة في هذه العينة فقط")).toBeNull();
      expect(result.getByText(/30 محاكاة كاملة على الأقل/)).toBeTruthy();
    }
  });

  it.each([
    ["SOURCE_TIMEOUT", "انتهت المهلة قبل أن تكتمل استجابة معاينة Telegram العامة"],
    ["SOURCE_ACCESS_REFUSED", "رفض مصدر المعاينة إتاحة الصفحة العامة لهذا الطلب"],
    ["SOURCE_PREVIEW_MISSING", "لم يُرجع Telegram قسم معاينة منشورات يمكن التحقق منه"],
    ["SOURCE_NO_VISIBLE_POSTS", "لم تتضمن المعاينة المستلمة منشورات ظاهرة يمكن التحقق منها"],
    [null, "لم يسجّل القارئ سبب تعذّر القراءة"],
  ])("rejects a zero-post %s without presenting a measured sample", (failure, arabic) => {
    mock.publicStatus.mockReturnValue(response({ ...saved, phase: "SOURCE_INCOMPLETE", failure,
      observed: 0, pages: 0, limit_reached: false, scope_complete: false, scope_start: null, scope_end: null,
      report: { observed: 0, denominator: 0, excluded: 0, non_auditable: 0, fully_replayed: 0, pending: 0,
        coverage: { numerator: 0, denominator: 0 }, exclusion_reasons: {}, non_auditable_reasons: {}, sample_outcomes: null }, price_sources: [] }));
    render(<ChannelAuditEntry {...props} />);
    const result = within(screen.getByRole("region", {name:"عينة التدقيق غير متاحة"}));
    expect(result.getByRole("status").textContent).toContain(arabic);
    expect(result.getByRole("status").textContent).toContain("لا مقام ولا تغطية ولا حكم");
    expect(result.queryByText("المقام بعد الاستبعادات")).toBeNull();
    expect(result.queryByText(/شوهد 0/)).toBeNull();
    expect(result.queryByText(/من تاريخ/)).toBeNull();
  });

  it("retains only the stored denominator and tells why a later page failed", () => {
    mock.publicStatus.mockReturnValue(response({ ...saved, phase: "SOURCE_INCOMPLETE", failure: "SOURCE_RATE_LIMITED",
      pages: 2, scope_complete: false, limit_reached: false }));
    render(<ChannelAuditEntry {...props} />);
    const result = within(screen.getByRole("region", {name:"نتيجة العينة"}));
    expect(result.getByText(/فرض Telegram حدّاً على عدد الطلبات/)).toBeTruthy();
    expect(result.getByText("تغطية المحاكاة").nextElementSibling?.textContent).toBe("8 من 53");
    expect(result.getByText(/لا حكم على العينة أو القناة/)).toBeTruthy();
    expect(result.queryByText(/نتائج المحاكاة المكتملة في هذه العينة فقط/)).toBeNull();
  });

  it("lists proven forwards privately without transferring a link or starting a public audit", () => {
    mock.forwardList.mockReturnValue({ data: { forwards: [{ id: 22, published_at: "2026-12-16T10:00:00Z" }] } });
    render(<ChannelAuditEntry {...props} />);
    fireEvent.click(screen.getByRole("button", {name:"إعادة توجيه مثبتة"}));
    expect(screen.queryByRole("textbox")).toBeNull();
    fireEvent.change(screen.getByRole("combobox", {name: "رسالة محفوظة"}), { target: {value: "22"} });
    expect(mock.forwardStatus).toHaveBeenLastCalledWith({ scopeKey: "fixture-actor", receiptId: 22 }, expect.objectContaining({enabled: true}));
    expect(mock.start).not.toHaveBeenCalled();
  });
});
