import React from "react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { act, cleanup, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { channelAuditCopy as copy } from "@shared/arabic-user-copy.generated";
import { channelAuditScopeLimits, channelAuditSimulationWindows } from "@shared/channel-audit-limits.generated";
import type { PublicChannelAudit } from "../../../server/channel-audit";

const mock = vi.hoisted(() => ({
  start: vi.fn(), publicStatus: vi.fn(), publicHistory: vi.fn(), forwardList: vi.fn(), forwardStatus: vi.fn(), refresh: vi.fn(),
}));
vi.mock("@/lib/trpc", () => ({ trpc: { capitalguard: { channelAudit: {
  start: { useMutation: () => ({ mutateAsync: mock.start, isPending: false }) },
  publicStatus: { useQuery: mock.publicStatus }, publicHistory: { useQuery: mock.publicHistory }, forwardList: { useQuery: mock.forwardList },
  forwardStatus: { useQuery: mock.forwardStatus },
} } } }));
import { ChannelAuditEntry, ChannelAuditResult, comparableAuditPair } from "./ChannelAuditEntry";

const saved: PublicChannelAudit = {
  id: 91, link: "https://t.me/arabic_example", kind: "PUBLIC_CHANNEL_PREVIEW", phase: "FINISHED",
  failure: null, pages: 3, max_pages: 3, max_posts: 60, read_budget_seconds: 12, observed: 60,
  observed_at: "2026-12-18T10:00:00Z", scope_start: "2026-10-17T10:00:00Z", scope_end: "2026-12-16T10:00:00Z",
  limit_reached: true, scope_complete: true, window_hours: 24, relative_window_minutes: 1000, min_sample: 30, min_coverage_percent: 80,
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
  mock.publicHistory.mockReturnValue({isPending: true});
  mock.forwardList.mockReturnValue({ data: { forwards: [] } });
  mock.forwardStatus.mockReturnValue({});
  mock.start.mockResolvedValue({ id: 91 });
});
afterEach(() => { cleanup(); window.history.replaceState(null, "", "/historical"); });

describe("saved public audit receipt navigation", () => {
  const old = { ...saved, id: 70, link: "https://t.me/saved_example" };
  const unavailable = "لم يُعثر على نتيجة التدقيق المطلوبة لهذا الحساب.";
  it("reopens only the requested audit on a fresh visit, not the account latest", () => {
    window.history.replaceState(null, "", "/historical?audit=70");
    mock.publicStatus.mockImplementation(({auditId}: {auditId?:number}) => response(auditId === 70 ? old : saved));
    render(<ChannelAuditEntry {...props} />);
    expect(screen.getByText(old.link)).toBeTruthy();
    expect(screen.queryByText(saved.link)).toBeNull();
    expect(mock.publicStatus.mock.calls.map(([input]) => input)).toEqual([{scopeKey: props.scopeKey, auditId: 70}]);
    expect(screen.getByRole("link", {name: "رابط هذه النتيجة المحفوظة"}).getAttribute("href")).toBe("/historical?audit=70#public-audit-result");
    expect(screen.queryByRole("button", {name: startLabel})).toBeNull();
    expect(mock.start).not.toHaveBeenCalled();
  });

  it.each(["unknown", "different account"])("does not reveal or substitute data for %s", () => {
    window.history.replaceState(null, "", "/historical?audit=70");
    mock.publicStatus.mockImplementation(({auditId}: {auditId?:number}) => auditId === 70
      ? {isError: true, error: {data: {code: "NOT_FOUND"}}, refetch: mock.refresh} : response(saved));
    render(<ChannelAuditEntry {...props} />);
    expect(screen.getByText(unavailable)).toBeTruthy();
    expect(screen.queryByText(saved.link)).toBeNull();
    expect(screen.queryByRole("region", {name: "نتيجة العينة"})).toBeNull();
    expect(mock.publicStatus.mock.calls.every(([input]) => input.auditId === 70)).toBe(true);
  });

  it("does not display another receipt or error payload on an exact-route service mismatch", () => {
    window.history.replaceState(null, "", "/historical?audit=70");
    mock.publicStatus.mockReturnValue(response(saved));
    render(<ChannelAuditEntry {...props} />);
    expect(screen.getByText(/تعذرت قراءة نتيجة التدقيق المحددة/)).toBeTruthy();
    expect(screen.queryByText(saved.link)).toBeNull();
  });

  it("reads again under the new account and drops the previously visible receipt", () => {
    window.history.replaceState(null, "", "/historical?audit=70");
    mock.publicStatus.mockImplementation(({scopeKey}: {scopeKey:string}) => scopeKey === props.scopeKey ? response(old)
      : {isError: true, error: {data: {code: "NOT_FOUND"}}, refetch: mock.refresh});
    const {rerender} = render(<ChannelAuditEntry {...props} />);
    expect(screen.getByText(old.link)).toBeTruthy();
    rerender(<ChannelAuditEntry {...props} scopeKey="another-fixture-actor" />);
    expect(screen.queryByText(old.link)).toBeNull();
    expect(screen.getByText(unavailable)).toBeTruthy();
    expect(mock.publicStatus).toHaveBeenLastCalledWith({scopeKey: "another-fixture-actor", auditId: 70}, expect.anything());
  });

  it.each(["", "0", "12e3", "9007199254740992", "70&audit=91"])("does not treat an invalid explicit selector (%s) as latest", raw => {
    window.history.replaceState(null, "", `/historical?audit=${raw}`);
    mock.publicStatus.mockReturnValue(response(saved));
    render(<ChannelAuditEntry {...props} />);
    expect(screen.getByText(unavailable)).toBeTruthy();
    expect(screen.queryByText(saved.link)).toBeNull();
    expect(mock.publicStatus).not.toHaveBeenCalled();
  });

  it("keeps the latest path and existing start controls when there is no receipt id", () => {
    mock.publicStatus.mockReturnValue(response(saved));
    render(<ChannelAuditEntry {...props} />);
    expect(screen.getByText(saved.link)).toBeTruthy();
    expect(mock.publicStatus).toHaveBeenCalledWith({scopeKey: props.scopeKey, auditId: undefined}, expect.anything());
    paste(saved.link);
    preview();
    expect((screen.getByRole("button", {name: startLabel}) as HTMLButtonElement).disabled).toBe(false);
  });
});

describe("owned saved audit history", () => {
  const open = () => fireEvent.click(screen.getByRole("button", {name: "سجل تدقيقاتي المحفوظة"}));
  const audited = {id: 70, link: "https://t.me/saved_example", phase: "FINISHED", observed_at: saved.observed_at,
    coverage_denominator: 53, coverage: {numerator: 8, denominator: 53}};
  const queued = {id: 73, link: "https://t.me/queued_example", phase: "QUEUED", observed_at: null,
    coverage_denominator: null, coverage: null};
  const page = (audits: unknown[], next_before_id: number | null = null) => ({data: {audits, limit: 20, next_before_id}, refetch: mock.refresh});
  it("reads on open, renders stored numbers and exact receipt links, and never starts an audit", () => {
    mock.publicHistory.mockReturnValue(page([queued, audited]));
    render(<ChannelAuditEntry {...props} />);
    expect(mock.publicHistory).not.toHaveBeenCalled();
    open();
    expect(mock.publicHistory).toHaveBeenCalledWith({scopeKey: props.scopeKey, beforeId: undefined}, expect.anything());
    const row = screen.getByText(audited.link).closest("li")!;
    expect(within(row).getByText("8 من 53")).toBeTruthy();
    expect(within(row).getByText("53")).toBeTruthy();
    expect(within(row).getByRole("link", {name: "فتح إيصال التدقيق 70"}).getAttribute("href")).toBe("/historical?audit=70#public-audit-result");
    const waiting = screen.getByText(queued.link).closest("li")!;
    expect(within(waiting).getByText("لم يُسجّل وقت القراءة بعد.")).toBeTruthy();
    expect(within(waiting).getByText("لم يُسجّل مقام أو تغطية لهذه المحاولة.")).toBeTruthy();
    expect(mock.start).not.toHaveBeenCalled();
  });
  it("distinguishes an empty account from an unavailable read", () => {
    mock.publicHistory.mockReturnValue(page([]));
    const {rerender}=render(<ChannelAuditEntry {...props} />);
    open();
    expect(screen.getByText("لا توجد تدقيقات لقنوات عامة محفوظة لهذا الحساب.")).toBeTruthy();
    mock.publicHistory.mockReturnValue({...page([audited]), isError: true});
    rerender(<ChannelAuditEntry {...props} />);
    expect(screen.getByText(/تعذرت قراءة سجل التدقيق/)).toBeTruthy();
    expect(screen.queryByText(audited.link)).toBeNull();
    expect(screen.queryByText(/لا توجد تدقيقات/)).toBeNull();
  });
  it("drops displayed history on account switch and opens only the new account's list", () => {
    mock.publicHistory.mockImplementation(({scopeKey}: {scopeKey:string}) => scopeKey === props.scopeKey ? page([audited]) : page([]));
    const {rerender}=render(<ChannelAuditEntry {...props} />);
    open();
    expect(screen.getByText(audited.link)).toBeTruthy();
    rerender(<ChannelAuditEntry {...props} scopeKey="another-fixture-actor" />);
    expect(screen.queryByText(audited.link)).toBeNull();
    open();
    expect(mock.publicHistory).toHaveBeenLastCalledWith({scopeKey: "another-fixture-actor", beforeId: undefined}, expect.anything());
    expect(screen.getByText(/لا توجد تدقيقات/)).toBeTruthy();
  });
  it("requests an older bounded page with Core’s cursor and can return to the latest page", () => {
    mock.publicHistory.mockImplementation(({beforeId}: {beforeId?:number}) => beforeId === 73 ? page([audited]) : page([queued], 73));
    render(<ChannelAuditEntry {...props} />);
    open();
    fireEvent.click(screen.getByRole("button", {name: "عرض التدقيقات الأقدم"}));
    expect(mock.publicHistory).toHaveBeenLastCalledWith({scopeKey: props.scopeKey, beforeId: 73}, expect.anything());
    expect(screen.queryByText(queued.link)).toBeNull();
    expect(screen.getByText(audited.link)).toBeTruthy();
    fireEvent.click(screen.getByRole("button", {name: "العودة إلى الصفحة السابقة"}));
    expect(screen.getByText(queued.link)).toBeTruthy();
  });
});

describe("same-account round trip from audit history to a receipt", () => {
  const historyButton = "سجل تدقيقاتي المحفوظة";
  const returnLabel = "العودة إلى سجل تدقيقاتي";
  const rowLink = (id:number) => screen.getByRole("link", {name: `فتح إيصال التدقيق ${id}`});
  const row = (id:number) => ({id, link: `https://t.me/fixture_${id}`, observed_at: null, phase: "FINISHED" as const,
    coverage_denominator: 2, coverage: {numerator: 1, denominator: 2}});
  const page = (ids:number[], next_before_id:number | null) => ({data:{audits: ids.map(row), limit:20, next_before_id}, refetch: mock.refresh});
  const openList = () => fireEvent.click(screen.getByRole("button",{name:historyButton}));
  const older = () => fireEvent.click(screen.getByRole("button",{name:"عرض التدقيقات الأقدم"}));
  const findReturn = () => screen.getByRole("link", {name:returnLabel});
  function fixture() {
    mock.publicHistory.mockImplementation(({beforeId}: {beforeId?:number}) => beforeId === 80 ? page([79,78],null) : beforeId === 90 ? page([89,80],80) : page([92,90],90));
    mock.publicStatus.mockImplementation(({auditId}: {auditId?:number}) => response({...saved, ...row(auditId ?? 92)}));
  }
  it("returns to the open older page with the whole cursor chain, focuses the row, and opens the next receipt", () => {
    fixture(); render(<ChannelAuditEntry {...props} />); openList(); older(); older();
    expect(rowLink(79).getAttribute("href")).toBe("/historical?audit=79#public-audit-result");
    const listReads = mock.publicHistory.mock.calls.length;
    fireEvent.click(rowLink(79));
    expect(location.search).toBe("?audit=79");
    expect(screen.getByText("https://t.me/fixture_79")).toBeTruthy();
    expect(mock.publicHistory).toHaveBeenCalledTimes(listReads);
    fireEvent.click(findReturn());
    expect(mock.publicHistory).toHaveBeenLastCalledWith({scopeKey: props.scopeKey, beforeId: 80}, expect.anything());
    expect(document.activeElement).toBe(rowLink(79));
    fireEvent.click(rowLink(78));
    expect(location.search).toBe("?audit=78");
    fireEvent.click(findReturn());
    fireEvent.click(screen.getByRole("button", {name:"العودة إلى الصفحة السابقة"}));
    expect(mock.publicHistory).toHaveBeenLastCalledWith({scopeKey: props.scopeKey, beforeId: 90}, expect.anything());
    expect(rowLink(89)).toBeTruthy();
    expect(mock.start).not.toHaveBeenCalled();
  });
  it("returns to the newest page still open and does not invent a previous cursor", () => {
    fixture(); render(<ChannelAuditEntry {...props} />); openList(); fireEvent.click(rowLink(92)); fireEvent.click(findReturn());
    expect(document.activeElement).toBe(rowLink(92));
    expect(mock.publicHistory).toHaveBeenLastCalledWith({scopeKey: props.scopeKey, beforeId: undefined}, expect.anything());
    expect(screen.queryByRole("button", {name:"العودة إلى الصفحة السابقة"})).toBeNull();
  });
  it("discards the return position and list on an account change", () => {
    fixture(); const {rerender}=render(<ChannelAuditEntry {...props} />); openList(); older(); fireEvent.click(rowLink(89));
    expect(findReturn()).toBeTruthy();
    rerender(<ChannelAuditEntry {...props} scopeKey="fixture-other" />);
    expect(screen.queryByRole("link",{name:returnLabel})).toBeNull();
    expect(screen.queryByRole("link",{name:"فتح إيصال التدقيق 89"})).toBeNull();
    expect(mock.publicStatus).toHaveBeenLastCalledWith({scopeKey:"fixture-other",auditId:89},expect.anything());
    rerender(<ChannelAuditEntry {...props} />);
    expect(screen.queryByRole("link",{name:returnLabel})).toBeNull();
  });
  it("discards return state when identity/availability fails and stays discarded after recovery", () => {
    fixture(); const {rerender}=render(<ChannelAuditEntry {...props} />); openList(); fireEvent.click(rowLink(92));
    expect(findReturn()).toBeTruthy();
    rerender(<ChannelAuditEntry {...props} scopeKey={undefined} availability="unknown" />);
    expect(screen.queryByRole("link",{name:returnLabel})).toBeNull();
    expect(screen.queryByText("https://t.me/fixture_92")).toBeNull();
    rerender(<ChannelAuditEntry {...props} />);
    expect(screen.queryByRole("link",{name:returnLabel})).toBeNull();
  });
  it("a direct entry has the existing latest return path and does not auto-read history", () => {
    fixture(); window.history.replaceState(null,"","/historical?audit=79#public-audit-result");
    render(<ChannelAuditEntry {...props} />);
    expect(screen.queryByRole("link", {name:returnLabel})).toBeNull();
    expect(screen.getByRole("link", {name:"العودة إلى أحدث تدقيق للحساب"}).getAttribute("href")).toBe("/historical");
    expect(mock.publicHistory).not.toHaveBeenCalled();
  });
  it("falls back to the list heading if the originating row no longer exists", () => {
    fixture(); render(<ChannelAuditEntry {...props} />); openList(); older(); fireEvent.click(rowLink(89));
    mock.publicHistory.mockReturnValue(page([],null)); fireEvent.click(findReturn());
    expect(screen.getByText("لا توجد تدقيقات أقدم متاحة في هذه الصفحة.")).toBeTruthy();
    expect(document.activeElement).toBe(screen.getByRole("heading",{name:historyButton}));
  });
  it("clears return context after an authenticated receipt permission refusal even if page availability was cached", async () => {
    fixture(); render(<ChannelAuditEntry {...props} />); openList();
    mock.publicStatus.mockReturnValue({isError:true,error:{data:{code:"UNAUTHORIZED"}},refetch:mock.refresh});
    fireEvent.click(rowLink(92));
    expect(location.search).toBe("?audit=92");
    await waitFor(() => expect(screen.queryByRole("link",{name:returnLabel})).toBeNull());
    expect(screen.queryByText("https://t.me/fixture_92")).toBeNull();
  });
});

describe("one paste, scope and evidence journey", () => {
  it("starts the exact reviewed public scope once, only after a separate confirmation", async () => {
    render(<ChannelAuditEntry {...props} />);
    expect(screen.getAllByRole("textbox", {name: copy.inputLabel})).toHaveLength(1);
    expect(screen.queryByRole("button", {name:startLabel})).toBeNull();
    paste("t.me/s/Arabic_Example");
    preview();
    // The promise announces the generated mirror of the reader's own limits.
    expect(channelAuditScopeLimits).toEqual({maxPosts: 200, maxPages: 10, readBudgetSeconds: 45});
    expect(channelAuditSimulationWindows).toEqual({windowHours: 24, relativeWindowMinutes: 1000});
    expect(screen.getByRole("region", {name: previewLabel}).textContent)
      .toMatch(new RegExp(`${channelAuditScopeLimits.maxPosts} منشوراً ظاهراً عبر ${channelAuditScopeLimits.maxPages} صفحات خلال مهلة قراءة ${channelAuditScopeLimits.readBudgetSeconds} ثانية.*24 ساعة.*1000 دقيقة.*لا 24 ساعة`));
    expect(screen.getByText(saved.link).closest("a")).toBeNull();
    expect(mock.start).not.toHaveBeenCalled();
    expect(props.onUseAsSource).not.toHaveBeenCalled();
    fireEvent.click(screen.getByRole("button", {name:startLabel}));
    fireEvent.click(screen.getByRole("button", {name:startLabel}));
    await waitFor(() => expect(mock.publicStatus).toHaveBeenLastCalledWith({ scopeKey: "fixture-actor", auditId: 91 }, expect.anything()));
    expect(mock.start.mock.calls).toEqual([[{link:saved.link, scopeLimits: channelAuditScopeLimits}]]);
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

  it("shows the owner declared reason when restriction lands on an open screen", async () => {
    const reason = "أوقف المالك التدقيق مؤقتاً لصيانة معلنة";
    mock.start.mockRejectedValue(Object.assign(new Error(reason), {data:{code:"FORBIDDEN"}}));
    render(<ChannelAuditEntry {...props}/>);
    paste(saved.link);
    preview();
    await act(async () => fireEvent.click(screen.getByRole("button", {name:startLabel})));
    expect(screen.getByRole("alert").textContent).toBe(reason);
  });

  it("shows the owner declared reason when status polling is refused on an open screen", () => {
    const reason = "أوقف المالك التدقيق مؤقتاً لصيانة معلنة";
    mock.publicStatus.mockReturnValue({isError:true, error:Object.assign(new Error(reason), {data:{code:"FORBIDDEN"}}), refetch:mock.refresh});
    const {container} = render(<ChannelAuditEntry {...props}/>);
    expect(container.textContent).toContain(`السبب المعلن: ${reason}`);
    expect(container.textContent).not.toContain("نتيجة عينة القناة غير متاحة حالياً");
    expect(mock.start).not.toHaveBeenCalled();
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


const claimHeading = "مقارنة الادعاءات بالأصل";
const observedHit = "2026-12-16T08:01:00Z";
const original = { message_id: "70", state: "FULL_REPLAY", reason: "REPLAY_MEASURED", classification: "COMPLETE", source_uri: `${saved.link}/70`, published_at: "2026-12-16T08:00:00Z" };
const claim = { message_id: "71", state: "EXCLUDED", reason: "SUCCESS_CLAIM", classification: "SUCCESS_CLAIM", linked_message_id: "70", source_uri: `${saved.link}/71`, published_at: "2026-12-16T10:00:00Z" };
const resultWith = (items: PublicChannelAudit["items"], phase = saved.phase) => ({ ...saved, phase, items });

function showComparisons(items: PublicChannelAudit["items"]) {
  mock.publicStatus.mockReturnValue(response(resultWith(items)));
  render(<ChannelAuditEntry {...props} />);
  return within(screen.getByRole("region", { name: claimHeading }));
}

describe("per-post claim evidence in the public audit result", () => {
  it("shows every saved claim including an unlinked item with a named reason, without changing coverage", () => {
    const list = showComparisons([original,
      {...claim, linked_message_id:undefined, claim_vs_replay:"ORIGINAL_NOT_VERIFIED", claim_unresolved_reason:"ORIGINAL_REPLY_NOT_OBSERVED"},
      {...claim, message_id:"72", source_uri:`${saved.link}/72`, claim_vs_replay:"ORIGINAL_NOT_VERIFIED", claim_unresolved_reason:"ORIGINAL_TERMS_NOT_PROVEN"},
    ] as PublicChannelAudit["items"]);
    const rows = list.getAllByRole("listitem").map(row => within(row));
    expect(rows).toHaveLength(2);
    expect(rows[0].getByRole("link", {name:"منشور الادعاء 71"})).toBeTruthy();
    expect(rows[0].queryByText(/المنشور الأصلي/)).toBeNull();
    expect(rows[0].getByText("لم يظهر رد صريح يربط هذا الادعاء بمنشور أصلي.")).toBeTruthy();
    expect(rows[1].getByText("المنشور المشار إليه لا يحتوي شروط توصية مثبتة للمقارنة.")).toBeTruthy();
    expect(screen.getByText("تغطية المحاكاة").nextElementSibling?.textContent).toBe("8 من 53");
  });

  it("distinguishes a legacy receipt with no claim classification from a saved result with no claims", () => {
    const list = showComparisons([{message_id:"70",state:"NON_AUDITABLE",reason:"EXTRACTION_UNAVAILABLE"}]);
    expect(list.getByText("لا تتوفر بيانات تصنيف الادعاءات المحفوظة لهذه العينة.")).toBeTruthy();
    expect(list.queryByRole("listitem")).toBeNull();
  });

  it("shows every linked claim separately, including the confirmed hit time, without changing the sample figures", () => {
    const list = showComparisons([original, { ...claim, claimed_target_index: 1, claim_vs_replay: "ORIGINAL_REPLAY_TP1_HIT", claim_target_hit_at: observedHit },
      { ...claim, message_id: "72", source_uri: `${saved.link}/72`, claimed_target_index: 2, claim_vs_replay: "ORIGINAL_REPLAY_CLAIM_NOT_SUPPORTED" }]);
    const rows = list.getAllByRole("listitem").map(row => within(row));
    expect(rows).toHaveLength(2);
    expect(rows[0].getByText("ادعاء بلوغ الهدف 1")).toBeTruthy();
    expect(rows[0].getByRole("link", { name: "منشور الادعاء 71" }).getAttribute("href")).toBe(`${saved.link}/71`);
    expect(rows[0].getByRole("link", { name: "المنشور الأصلي 70" }).getAttribute("href")).toBe(`${saved.link}/70`);
    expect(rows[0].getByText("مدعوم")).toBeTruthy();
    expect(rows[0].getByText("سجّلت المحاكاة إصابة الهدف 1 بحلول وقت نشر الادعاء.")).toBeTruthy();
    expect(rows[0].getByText("وقت الإصابة المسجّل:").querySelector("time")?.dateTime).toBe(observedHit);
    expect(rows[1].getByText("ادعاء بلوغ الهدف 2")).toBeTruthy();
    expect(rows[1].getByText("غير مدعوم")).toBeTruthy();
    expect(rows[1].getByText("لم تثبت المحاكاة إصابة الهدف المذكور بحلول وقت نشر الادعاء.")).toBeTruthy();
    expect(rows[1].queryByText("وقت الإصابة المسجّل:")).toBeNull();
    expect(screen.getByText("المقام بعد الاستبعادات").nextElementSibling?.textContent).toBe("53");
    expect(screen.getByText("تغطية المحاكاة").nextElementSibling?.textContent).toBe("8 من 53");
    expect(mock.start).not.toHaveBeenCalled();
  });

  it.each([
    ["ORIGINAL_REPLAY_CLAIM_NOT_SUPPORTED_NO_FILL_PROVEN", "غير مدعوم", "لم يثبت تفعّل دخول التوصية الأصلية."],
    ["ORIGINAL_REPLAY_CLAIM_NOT_SUPPORTED_NO_TARGET_HIT_BEFORE_CLAIM", "غير مدعوم", "لم تثبت إصابة أي هدف بحلول وقت نشر الادعاء."],
    ["ORIGINAL_NOT_VERIFIED", "لا حكم مؤكد", "لم تُثبت المحاكاة نتيجة يمكن مقارنتها بالادعاء."],
    ["PRIVATE_TECHNICAL_CODE", "لا حكم مؤكد", "لم تُسجّل نتيجة مقارنة معروفة لهذا المنشور."],
  ])("uses an honest Arabic reason for recorded code %s and never echoes it", (code, label, reason) => {
    const list = showComparisons([original, { ...claim, claim_vs_replay: code, claim_target_hit_at: observedHit }]);
    expect(list.getByText(label)).toBeTruthy();
    expect(list.getByText(reason)).toBeTruthy();
    expect(list.queryByText(code)).toBeNull();
    expect(list.queryByText("وقت الإصابة المسجّل:")).toBeNull();
  });

  it.each([
    ["ORIGINAL_REPLAY_INTRACANDLE_ORDER_NOT_PROVEN", "لم يثبت ترتيب تعبئة الدخول وإصابة الهدف داخل الشمعة نفسها."],
    ["CLAIM_DUPLICATE_TEXT", "نص الادعاء مكرر في هذه العينة ولا يُعد دليلاً مستقلاً."],
  ] as const)("shows the named uncertainty %s without a supported hit or a hit time", (code, reason) => {
    const list = showComparisons([original, { ...claim, claimed_target_index: 1,
      linked_message_id: code === "CLAIM_DUPLICATE_TEXT" ? undefined : original.message_id,
      claim_vs_replay: "ORIGINAL_NOT_VERIFIED", claim_unresolved_reason: code, claim_target_hit_at: observedHit }]);
    expect(list.getByText("لا حكم مؤكد")).toBeTruthy();
    expect(list.getByText(reason)).toBeTruthy();
    expect(list.queryByText("وقت الإصابة المسجّل:")).toBeNull();
    expect(list.queryByText(code)).toBeNull();
  });

  it("does not infer a hit time from the claim's publication or another target and does not invent source links", () => {
    const list = showComparisons([original, { ...claim, source_uri: "https://elsewhere.test/fake", claimed_target_index: 1,
      claim_vs_replay: "ORIGINAL_REPLAY_TP1_HIT", claim_target_hit_at: "invalid-date" },
      { ...claim, message_id: "75", source_uri: undefined, claimed_target_index: 1, claim_vs_replay: "ORIGINAL_REPLAY_TP2_HIT", claim_target_hit_at: observedHit }]);
    expect(list.getByText("مدعوم")).toBeTruthy();
    expect(list.getByText("لا حكم مؤكد")).toBeTruthy();
    expect(list.queryByText("وقت الإصابة المسجّل:")).toBeNull();
    expect(list.queryByRole("link", { name: "منشور الادعاء 71" })).toBeNull();
    expect(list.queryByRole("link", { name: "منشور الادعاء 75" })).toBeNull();
    expect(list.queryByText("ORIGINAL_REPLAY_TP2_HIT")).toBeNull();
  });

  it("does not display a stored success when the exact referenced item is missing", () => {
    const list = showComparisons([{ ...claim, claim_vs_replay:"ORIGINAL_REPLAY_TP1_HIT", claim_target_hit_at:observedHit }]);
    expect(list.getByText("لا حكم مؤكد")).toBeTruthy();
    expect(list.getByText("المنشور المشار إليه غير موجود ضمن هذه العينة المحفوظة.")).toBeTruthy();
    expect(list.queryByText("مدعوم")).toBeNull();
    expect(list.queryByText("وقت الإصابة المسجّل:")).toBeNull();
  });

  it("preserves a linked update without treating the original's lifecycle as a claim verdict", () => {
    const list = showComparisons([original, { ...claim, classification: "UPDATE", claim_vs_replay: "ORIGINAL_REPLAY_CLOSED_STOP" }]);
    expect(list.getByText("تحديث مرتبط بالأصل")).toBeTruthy();
    expect(list.getByText("لا حكم مؤكد")).toBeTruthy();
    expect(list.queryByText("مدعوم")).toBeNull();
    expect(list.queryByText("غير مدعوم")).toBeNull();
  });

  it("withholds comparisons while the public audit is still processing or the status read is unavailable", () => {
    const items = [original, { ...claim, claim_vs_replay: "ORIGINAL_REPLAY_TP1_HIT", claim_target_hit_at: observedHit }];
    mock.publicStatus.mockReturnValue(response(resultWith(items, "PROCESSING")));
    const view = render(<ChannelAuditEntry {...props} />);
    expect(screen.queryByRole("region", { name: claimHeading })).toBeNull();
    mock.publicStatus.mockReturnValue({ ...response(resultWith(items)), isError: true });
    view.rerender(<ChannelAuditEntry {...props} />);
    expect(screen.queryByRole("region", { name: claimHeading })).toBeNull();
    expect(mock.start).not.toHaveBeenCalled();
  });

  it.each([
    [undefined, "تفاصيل المقارنة لكل منشور غير متاحة لهذه النتيجة."],
    [[original], "لا توجد ادعاءات محفوظة قابلة للعرض في هذه النتيجة."],
  ] as const)("does not manufacture a match from missing or unlinked data", (items, message) => {
    const list = showComparisons(items ? [...items] : undefined);
    expect(list.getByText(message)).toBeTruthy();
    expect(list.queryByRole("listitem")).toBeNull();
  });
});

describe("stored profile with Telegram handle casing", () => {
  const mixed = "https://t.me/CryptoBTCTestLab";
  it("links both exact stored mixed-case post URLs without treating differently cased source_uri as an exact match", () => {
    mock.publicStatus.mockReturnValue(response({ ...saved, link: mixed, items: [
      { ...original, source_uri: `${mixed}/70` },
      { ...claim, source_uri: `${mixed}/71`, claim_vs_replay: "ORIGINAL_REPLAY_TP1_HIT" },
      { ...claim, message_id: "72", source_uri: "https://t.me/cryptobtctestlab/72", claim_vs_replay: "ORIGINAL_REPLAY_CLAIM_NOT_SUPPORTED" },
    ] }));
    render(<ChannelAuditEntry {...props} />);
    const rows = within(screen.getByRole("region", { name: claimHeading })).getAllByRole("listitem").map(row => within(row));
    expect(rows[1].queryByRole("link", { name: "منشور الادعاء 72" })).toBeNull();
    expect(rows[0].getByRole("link", { name: "منشور الادعاء 71" }).getAttribute("href")).toBe(`${mixed}/71`);
    expect(rows[0].getByRole("link", { name: "المنشور الأصلي 70" }).getAttribute("href")).toBe(`${mixed}/70`);
  });
});

const itemEvidenceHeading = "كشف عناصر عينة التدقيق وأدلتها";
const detailStart = "2026-12-16T08:00:00Z";
const detailEnd = "2026-12-16T09:00:00Z";
const mixedAudit: PublicChannelAudit = {
  ...saved, phase: "SOURCE_INCOMPLETE", scope_complete: false, observed: 4,
  report: { ...saved.report, observed: 4, denominator: 3, coverage_denominator: 3, excluded: 1, non_auditable: 1, fully_replayed: 1, pending: 1,
    coverage: { numerator: 1, denominator: 3 }, exclusion_reasons: { SUCCESS_CLAIM: 1 }, non_auditable_reasons: { REPLAY_NOT_FULLY_RESOLVED: 1 } },
  items: [
    { ...original, published_at: detailStart, replay_activated_at: detailStart, target_count: 2,
      replay_target_hits: [{ index: 1, at: observedHit }], price_source: { name: "مزود تجريبي", status: "UNVERIFIABLE", as_of: detailEnd } },
    { ...claim, claimed_target_index: 1, claim_vs_replay: "ORIGINAL_REPLAY_TP1_HIT", claim_target_hit_at: observedHit },
    { message_id: "72", state: "NON_AUDITABLE", reason: "REPLAY_NOT_FULLY_RESOLVED", source_uri: `${saved.link}/72`,
      market_coverage: { status: "GAPPED", ratio: 0.25, start: detailStart, end: detailEnd },
      entry_zone: { first: "100", middle: "102", last: "104" }, asset: "BTCUSDT", side: "LONG", risk: "STOP_STATED" },
    { message_id: "73", state: "PENDING", reason: "WAITING" },
  ],
};

describe("per-post evidence from the existing saved sample", () => {
  it("opens each original group on demand and explains denominator membership without touching the overall counts", () => {
    mock.publicStatus.mockReturnValue(response(mixedAudit));
    render(<ChannelAuditEntry {...props} />);
    const ledger = within(screen.getByRole("region", { name: itemEvidenceHeading }));
    expect(ledger.getByText(/نطاق القراءة غير مكتمل/)).toBeTruthy();
    const expected = [
      ["مستبعد", "71", "خارج مقام التغطية", "منشور يروي نتيجة سابقة"],
      ["غير قابل للتدقيق", "72", "داخل مقام التغطية", "بيانات أو نتيجة المحاكاة غير مكتملة"],
      ["قيد المعالجة", "73", "داخل مقام التغطية", "بانتظار المعالجة"],
      ["محاكاة مكتملة", "70", "داخل مقام التغطية", "اكتملت المحاكاة المسجّلة"],
    ];
    for (const [label, id, denominator, reason] of expected) {
      const group = ledger.getByText(`${label}: 1`).closest("details")!;
      fireEvent.click(ledger.getByText(`${label}: 1`));
      expect(group.open).toBe(true);
      const row = group.querySelector<HTMLLIElement>(`#audit-91-post-${id}`)!;
      expect(row).toBeTruthy();
      expect(within(row).getByText(denominator)).toBeTruthy();
      expect(within(row).getByText(reason)).toBeTruthy();
    }
    expect(screen.getByText("المقام بعد الاستبعادات").nextElementSibling?.textContent).toBe("3");
    expect(screen.getByText("تغطية المحاكاة").nextElementSibling?.textContent).toBe("1 من 3");
    expect(mock.start).not.toHaveBeenCalled();
  });

  it("opens the same original evidence row from a claim and only shows its recorded timestamps and price source", () => {
    mock.publicStatus.mockReturnValue(response(mixedAudit));
    render(<ChannelAuditEntry {...props} />);
    const claimPanel = within(screen.getByRole("region", { name: claimHeading }));
    const evidence = claimPanel.getByRole("link", { name: "عرض دليل المنشور الأصلي 70 في العينة" });
    const href = evidence.getAttribute("href")!;
    expect(href).toBe("/historical?audit=91#audit-91-post-70");
    expect(claimPanel.getByRole("link", { name: "عرض دليل المنشور 71 في العينة" }).getAttribute("href")).toBe("/historical?audit=91#audit-91-post-71");
    cleanup();
    window.history.replaceState(null, "", href);
    render(<ChannelAuditEntry {...props} />);
    expect(mock.publicStatus).toHaveBeenLastCalledWith({scopeKey: props.scopeKey, auditId: 91}, expect.anything());
    const row = document.getElementById("audit-91-post-70")!;
    expect(row.closest("details")?.open).toBe(true);
    expect(row.querySelector("details")?.open).toBe(true);
    const content = within(row);
    expect(content.getByText("مزود تجريبي")).toBeTruthy();
    expect(content.getByText("غير متحقق زمنياً")).toBeTruthy();
    expect(content.getByText("تفعّل الدخول المسجّل:").querySelector("time")?.dateTime).toBe(detailStart);
    expect(content.getByText("إصابة الهدف 1:").querySelector("time")?.dateTime).toBe(observedHit);
    expect(content.queryByText("إصابة الهدف 2:")).toBeNull();
    expect(content.getByRole("link", { name: "المنشور 70" }).getAttribute("href")).toBe(`${saved.link}/70`);
  });

  it("distinguishes recorded market coverage and entry-zone bounds from sample coverage and entry fills", () => {
    mock.publicStatus.mockReturnValue(response(mixedAudit));
    render(<ChannelAuditEntry {...props} />);
    const ledger = within(screen.getByRole("region", { name: itemEvidenceHeading }));
    const group = ledger.getByText("غير قابل للتدقيق: 1");
    fireEvent.click(group);
    const row = within(group.closest("details")!).getByRole("link", { name: "المنشور 72" }).closest("li")!;
    fireEvent.click(within(row).getByText("الدليل المسجّل"));
    const evidence = within(row);
    expect(evidence.getByText("توجد فترات بلا بيانات أسعار")).toBeTruthy();
    expect(evidence.getByRole("meter").getAttribute("aria-valuetext")).toBe("25%");
    expect(evidence.getByText("بداية تغطية الأسعار:").querySelector("time")?.dateTime).toBe(detailStart);
    expect(evidence.getByText("نهاية تغطية الأسعار:").querySelector("time")?.dateTime).toBe(detailEnd);
    expect(evidence.getByText(/الحدود المكتوبة لمنطقة الدخول/)).toBeTruthy();
    expect(evidence.getByText("102")).toBeTruthy();
    expect(evidence.getByText("BTCUSDT")).toBeTruthy();
    expect(evidence.getByText(/LONG|شراء/)).toBeTruthy();
    expect(evidence.queryByText("تفعّل الدخول المسجّل:")).toBeNull();
    expect(screen.getByText("تغطية المحاكاة").nextElementSibling?.textContent).toBe("1 من 3");
  });

  it("does not invent details, links or denominator membership for missing and unknown records", () => {
    mock.publicStatus.mockReturnValue(response({ ...mixedAudit, items: undefined }));
    const view = render(<ChannelAuditEntry {...props} />);
    const ledger = () => within(screen.getByRole("region", { name: itemEvidenceHeading }));
    expect(ledger().getByText("لم تُعد تفاصيل المنشورات لهذه العينة.")).toBeTruthy();
    expect(ledger().queryByRole("listitem")).toBeNull();
    mock.publicStatus.mockReturnValue(response({ ...mixedAudit, items: [{ message_id: "73", state: "NEW_STATE", reason: "INTERNAL_DIAGNOSTIC", source_uri: "https://t.me/another_example/73" }] }));
    view.rerender(<ChannelAuditEntry {...props} />);
    fireEvent.click(ledger().getByText("حالة غير معروفة"));
    const row = document.getElementById("audit-91-post-73")!;
    expect(within(row).getByText("دخوله في مقام التغطية غير مؤكد")).toBeTruthy();
    expect(within(row).getByText("سبب آخر مسجل")).toBeTruthy();
    expect(within(row).queryByRole("link")).toBeNull();
    expect(ledger().queryByText(/INTERNAL_DIAGNOSTIC|NEW_STATE/)).toBeNull();
  });
});

it("explains why an item has no verdict without guessing a failure for older receipts", () => {
  mock.publicStatus.mockReturnValue(response(resultWith([
    { message_id: "61", state: "NON_AUDITABLE", reason: "EXTRACTION_UNAVAILABLE", audit_detail: "READER_OUTPUT_UNUSABLE" },
    { message_id: "62", state: "NON_AUDITABLE", reason: "EXTRACTION_UNAVAILABLE", audit_detail: "READ_SKIPPED_UNAVAILABLE" },
    { message_id: "63", state: "NON_AUDITABLE", reason: "TEXT_OR_TIMESTAMP_UNAVAILABLE", audit_detail: "PUBLIC_TEXT_MISSING" },
    { message_id: "64", state: "NON_AUDITABLE", reason: "EXTRACTION_UNAVAILABLE" },
    { message_id: "65", state: "NON_AUDITABLE", reason: "STANDALONE_LEVELS_NOT_PROVEN" },
    { message_id: "66", state: "NON_AUDITABLE", reason: "EXTRACTION_UNAVAILABLE", audit_detail: "READER_TIMED_OUT" },
  ])));
  render(<ChannelAuditEntry {...props} />);
  const ledger = within(screen.getByRole("region", { name: itemEvidenceHeading }));
  const row = (id: string) => within(document.getElementById(`audit-${saved.id}-post-${id}`)!);
  for (const id of ["61", "62", "64", "66"]) {
    expect(row(id).getByText("لم تتوفر نتيجة قراءة")).toBeTruthy();
    expect(row(id).queryByText("القارئ غير متاح")).toBeNull();
  }
  expect(row("66").getByText(/انتهت مهلة قراءة المنشور قبل الحصول على نتيجة/)).toBeTruthy();
  expect(row("61").getByText(/وصل رد لا يصلح لإثبات شروط الصفقة/)).toBeTruthy();
  expect(row("62").getByText(/لم يُرسل هذا المنشور للقراءة/)).toBeTruthy();
  expect(row("63").getByText(/لم يظهر نص المنشور في المعاينة العامة/)).toBeTruthy();
  expect(row("64").getByText(/لم يحفظ هذا الإيصال سبب التعذّر بالتفصيل/)).toBeTruthy();
  expect(row("65").getByText(/الأصل والاتجاه والدخول والوقف والأهداف/)).toBeTruthy();
  expect(ledger.queryByText(/READER_OUTPUT_UNUSABLE|READ_SKIPPED_UNAVAILABLE|PUBLIC_TEXT_MISSING/)).toBeNull();
});

describe("recorded receipt scope limits", () => {
  it("shows the limits recorded on the receipt, not today's window", () => {
    render(<ChannelAuditResult result={saved} />);
    expect(screen.getByText(/حدود عينة هذا الإيصال المنفّذة فعلاً: حتى 60 منشوراً عبر 3 صفحات خلال مهلة قراءة 12 ثانية/)).toBeTruthy();
  });
  it("announces the legacy cap when the request carried no confirmed limits", () => {
    render(<ChannelAuditResult result={{...saved, read_budget_seconds: 12,
      scope_limits_source: "LEGACY_LINK_ONLY"}} />);
    expect(screen.getByText(/اقتصر على النطاق القديم المعلن ولم يتسع لحدود اليوم.*المقام والتغطية على هذا الأساس/)).toBeTruthy();
  });
  it("shows unknown for a receipt created before limits were recorded", () => {
    render(<ChannelAuditResult result={{...saved, max_posts: null, max_pages: null, read_budget_seconds: null}} />);
    expect(screen.getByText(/حدود عينة هذا الإيصال: غير معروفة/)).toBeTruthy();
    expect(screen.queryByText(/حتى 200 منشوراً عبر 10 صفحات/)).toBeNull();
  });
});


describe("recorded frame comparison requires all three limits", () => {
  const eligible = (limits: Partial<PublicChannelAudit>): PublicChannelAudit => ({
    ...saved, limit_reached: false, max_posts: 200, max_pages: 10, read_budget_seconds: 45,
    report: {...saved.report, sample_outcomes: {CLOSED_TARGETS: 8}}, ...limits,
  });
  it("matches only when posts, pages and budget are all known and equal", () => {
    expect(comparableAuditPair(eligible({}), eligible({id: 92}))).toMatch(/تطابق الإطار المسجّل/);
  });
  it("never matches when either budget is unknown", () => {
    expect(comparableAuditPair(eligible({read_budget_seconds: null}), eligible({id: 92})))
      .toMatch(/حدود عينة أحد الإيصالين غير معروفة/);
    expect(comparableAuditPair(eligible({}), eligible({id: 92, read_budget_seconds: undefined})))
      .not.toMatch(/تطابق الإطار المسجّل/);
  });
  it("never matches when budgets differ", () => {
    expect(comparableAuditPair(eligible({}), eligible({id: 92, read_budget_seconds: 12})))
      .toMatch(/تختلف حدود العينتين/);
  });
});

describe("saved failure stage breakdown", () => {
  const breakdown: NonNullable<PublicChannelAudit["report"]["failure_breakdown"]> = {
    total: 45,
    stages: {
      READER: { count: 10, reasons: { EXTRACTION_UNAVAILABLE: 10 } },
      SOURCE_OR_TERMS: { count: 4, reasons: { EDIT_MARKER_VISIBLE: 4 } },
      REPLAY: { count: 20, reasons: { REPLAY_NOT_FULLY_RESOLVED: 20 } },
      BUDGET: { count: 11, reasons: { AUDIT_TIME_BUDGET: 11 }, budget_evidence: {
        NO_SEND_PROVEN: 3, SAVED_RESPONSE: 5, SENT_NO_SAVED_RESPONSE: 2, EVIDENCE_INSUFFICIENT: 1 } },
      OTHER_OR_UNKNOWN: { count: 0, reasons: {} },
    },
  };
  const staged: PublicChannelAudit = { ...saved,
    report: { ...saved.report, failure_breakdown: breakdown },
    items: [
      { message_id: "61", state: "NON_AUDITABLE", reason: "AUDIT_TIME_BUDGET",
        failure_stage: "BUDGET", budget_evidence: "SAVED_RESPONSE" },
      { message_id: "62", state: "NON_AUDITABLE", reason: "EXTRACTION_UNAVAILABLE", failure_stage: "READER" },
    ] };
  const stageHeadings = ["مرحلة قراءة الذكاء: 10", "نص المنشور أو شروطه غير المثبتة: 4",
    "المحاكاة أو شروط بدئها وبياناتها: 20", "مهلة التدقيق: 11"];

  it("shows_saved_reason_stages_on_web_and_telegram_without_resubmitting", () => {
    // One component serves Web and the Telegram Mini App, so both surfaces
    // render these same sections from the saved receipt.
    const direct = render(<ChannelAuditResult result={staged} />);
    for (const heading of stageHeadings) expect(screen.getByText(heading)).toBeTruthy();
    direct.unmount();

    mock.publicHistory.mockReturnValue({ data: { limit: 20, next_before_id: null, audits: [
      { id: 91, link: saved.link, phase: "FINISHED", observed_at: saved.observed_at,
        coverage_denominator: 53, coverage: { numerator: 8, denominator: 53 }, failure_breakdown: breakdown },
    ] }, refetch: mock.refresh });
    mock.publicStatus.mockImplementation(({ auditId }: { auditId?: number }) =>
      response(auditId === 91 ? staged : null));
    render(<ChannelAuditEntry {...props} />);
    fireEvent.click(screen.getByRole("button", { name: "سجل تدقيقاتي المحفوظة" }));
    const row = screen.getByText(saved.link).closest("li")!;
    expect(within(row).getByText(/تعذر التدقيق حسب المرحلة: مرحلة قراءة الذكاء: 10/)).toBeTruthy();
    expect(within(row).getByText(/مهلة التدقيق: 11/)).toBeTruthy();
    expect(within(row).queryByText(/مرحلة غير مثبتة من الإيصال/)).toBeNull();

    fireEvent.click(within(row).getByRole("link", { name: "فتح إيصال التدقيق 91" }));
    // Opening the saved receipt is the existing read only: no start, no resubmit.
    expect(mock.start).not.toHaveBeenCalled();
    expect(screen.queryByRole("button", { name: startLabel })).toBeNull();
    expect(mock.publicStatus).toHaveBeenLastCalledWith({ scopeKey: props.scopeKey, auditId: 91 }, expect.anything());

    expect(screen.getByText("لماذا تعذر التدقيق؟")).toBeTruthy();
    for (const heading of stageHeadings) expect(screen.getByText(heading)).toBeTruthy();
    expect(screen.queryByText(/مرحلة غير مثبتة من الإيصال/)).toBeNull();
    expect(screen.getByText("لم تتوفر نتيجة قراءة: 10")).toBeTruthy();
    expect(screen.getByText("تعديل ظاهر في Telegram: 4")).toBeTruthy();
    expect(screen.getByText("بيانات أو نتيجة المحاكاة غير مكتملة: 20")).toBeTruthy();
    expect(screen.getByText("انتهت مهلة التدقيق: 11")).toBeTruthy();
    expect(screen.getByText("انتهت المهلة قبل أي إرسال مثبت إلى القارئ: 3")).toBeTruthy();
    expect(screen.getByText("انتهت المهلة بعد رد قراءة محفوظ، ولا يثبت ذلك اكتمال المحاكاة: 5")).toBeTruthy();
    expect(screen.getByText("أُرسل إلى القارئ دون رد محفوظ، ولا يثبت ذلك اكتمال القراءة: 2")).toBeTruthy();
    expect(screen.getByText("دليل الإرسال والرد غير كافٍ لتحديد موضع انتهاء المهلة: 1")).toBeTruthy();
    expect(screen.queryByText(/READER|SOURCE_OR_TERMS|REPLAY|BUDGET|OTHER_OR_UNKNOWN|NO_SEND_PROVEN|SAVED_RESPONSE/)).toBeNull();

    const budgetRow = within(document.getElementById("audit-91-post-61")!);
    expect(budgetRow.getByText("مرحلة تعذر التدقيق: مهلة التدقيق")).toBeTruthy();
    expect(budgetRow.getByText("انتهت المهلة بعد رد قراءة محفوظ، ولا يثبت ذلك اكتمال المحاكاة")).toBeTruthy();
    const readerRow = within(document.getElementById("audit-91-post-62")!);
    expect(readerRow.getByText("مرحلة تعذر التدقيق: مرحلة قراءة الذكاء")).toBeTruthy();
    expect(mock.start).not.toHaveBeenCalled();
  });

  it("keeps_legacy_reason_details_when_stage_breakdown_is_missing", () => {
    const zeroStage = { count: 0, reasons: {} };
    const emptyBreakdown = { total: 0, stages: { READER: zeroStage, SOURCE_OR_TERMS: zeroStage,
      REPLAY: zeroStage, OTHER_OR_UNKNOWN: zeroStage,
      BUDGET: { ...zeroStage, budget_evidence: { NO_SEND_PROVEN: 0, SAVED_RESPONSE: 0,
        SENT_NO_SAVED_RESPONSE: 0, EVIDENCE_INSUFFICIENT: 0 } } } };
    const historyRow = (id: number, extra: object) => ({ id, link: `https://t.me/fixture_${id}`,
      phase: "FINISHED", observed_at: saved.observed_at, coverage_denominator: 53,
      coverage: { numerator: 8, denominator: 53 }, ...extra });
    mock.publicHistory.mockReturnValue({ data: { limit: 20, next_before_id: null, audits: [
      historyRow(70, { failure_breakdown: null }),
      historyRow(71, {}),
      historyRow(72, { failure_breakdown: emptyBreakdown }),
    ] }, refetch: mock.refresh });
    mock.publicStatus.mockReturnValue(response({ ...saved, items: [
      { message_id: "61", state: "NON_AUDITABLE", reason: "EXTRACTION_UNAVAILABLE" },
      { message_id: "62", state: "PENDING", reason: "WAITING" },
    ] }));
    const { container } = render(<ChannelAuditEntry {...props} />);

    expect(screen.getByText("لماذا تعذر التدقيق؟")).toBeTruthy();
    expect(screen.getByText("لا يتوفر تفصيل المرحلة لهذا الإيصال.")).toBeTruthy();
    expect(screen.getByText("تعديل ظاهر في Telegram: 4")).toBeTruthy();
    expect(screen.getByText("تعذر إثبات مستويات توصية مستقلة: 41")).toBeTruthy();
    for (const label of ["مرحلة قراءة الذكاء", "نص المنشور أو شروطه غير المثبتة",
      "المحاكاة أو شروط بدئها وبياناتها", "مهلة التدقيق", "مرحلة غير مثبتة من الإيصال"]) {
      expect(screen.queryByText(new RegExp(label))).toBeNull();
    }
    expect(container.textContent).not.toContain("غير مقروء");

    fireEvent.click(screen.getByRole("button", { name: "سجل تدقيقاتي المحفوظة" }));
    // Null and absent both declare the missing detail; neither invents a split.
    expect(screen.getAllByText("لا يتوفر تفصيل المرحلة")).toHaveLength(2);
    expect(screen.getByText("لا بنود تعذر تدقيق في هذا الإيصال.")).toBeTruthy();
    expect(container.textContent).not.toContain("غير مقروء");
    expect(mock.start).not.toHaveBeenCalled();
  });

  it("shows_distinct_saved_partial_term_reasons_in_stage_and_receipt_rows", () => {
    const zeroStage = { count: 0, reasons: {} };
    const partial: PublicChannelAudit = { ...saved,
      report: { ...saved.report, observed: 2, denominator: 2, excluded: 0,
        non_auditable: 2, fully_replayed: 0, coverage: { numerator: 0, denominator: 2 },
        exclusion_reasons: {},
        non_auditable_reasons: { DIRECTION_MISSING: 1, TARGET_PRICE_MISSING: 1 },
        failure_breakdown: { total: 2, stages: {
          READER: zeroStage, REPLAY: zeroStage, OTHER_OR_UNKNOWN: zeroStage,
          BUDGET: { ...zeroStage, budget_evidence: { NO_SEND_PROVEN: 0, SAVED_RESPONSE: 0,
            SENT_NO_SAVED_RESPONSE: 0, EVIDENCE_INSUFFICIENT: 0 } },
          SOURCE_OR_TERMS: { count: 2, reasons: { DIRECTION_MISSING: 1, TARGET_PRICE_MISSING: 1 } },
        } } },
      items: [
        { message_id: "61", state: "NON_AUDITABLE", reason: "DIRECTION_MISSING", failure_stage: "SOURCE_OR_TERMS" },
        { message_id: "62", state: "NON_AUDITABLE", reason: "TARGET_PRICE_MISSING", failure_stage: "SOURCE_OR_TERMS" },
      ] };
    const { container } = render(<ChannelAuditResult result={partial} />);
    // Both proven partial-term reasons are named distinctly under one stage,
    // never collapsed into the unknown fallback.
    expect(screen.getByText("نص المنشور أو شروطه غير المثبتة: 2")).toBeTruthy();
    expect(screen.getByText("لم يُذكر اتجاه الصفقة في المنشور: 1")).toBeTruthy();
    expect(screen.getByText("هدف مذكور بلا سعر: 1")).toBeTruthy();
    expect(container.textContent).not.toContain("سبب آخر مسجل");
    const directionRow = within(document.getElementById("audit-91-post-61")!);
    expect(directionRow.getByText("لم يُذكر اتجاه الصفقة في المنشور")).toBeTruthy();
    expect(directionRow.getByText("مرحلة تعذر التدقيق: نص المنشور أو شروطه غير المثبتة")).toBeTruthy();
    const targetRow = within(document.getElementById("audit-91-post-62")!);
    expect(targetRow.getByText("هدف مذكور بلا سعر")).toBeTruthy();
    expect(mock.start).not.toHaveBeenCalled();
  });

  it("owner_pause_names_only_the_current_attempt_not_the_posts_history", () => {
    // A pause can land between sends with the counter already at 1, so the
    // copy must not claim the post was never read before this attempt.
    render(<ChannelAuditResult result={{ ...saved, items: [
      { message_id: "63", state: "NON_AUDITABLE", reason: "EXTRACTION_UNAVAILABLE",
        audit_detail: "OWNER_PAUSED", failure_stage: "OTHER_OR_UNKNOWN" },
    ] }} />);
    const row = within(document.getElementById("audit-91-post-63")!);
    expect(row.getByText("توقفت محاولة القراءة هذه بسبب إيقاف المالك للتدقيق. لا يبيّن هذا السبب ما حدث في المحاولات السابقة، ولا حكم على محتوى المنشور.")).toBeTruthy();
    expect(row.queryByText(/قبل قراءة هذا المنشور/)).toBeNull();
    expect(mock.start).not.toHaveBeenCalled();
  });
});
