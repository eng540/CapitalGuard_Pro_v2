import { useEffect, useMemo, useRef, useState } from "react";
import DashboardLayout from "@/components/DashboardLayout";
import { Button } from "@/components/ui/button";
import { Input } from "@/components/ui/input";
import { Textarea } from "@/components/ui/textarea";
import { normalizeFinancialNumber, normalizeSymbol } from "@/lib/financial-input";
import { analystConfirmRejectionReason, analystValidationMessage } from "@/lib/analyst-validation-message";
import { analystMarketQuoteRefreshDelay, analystVenueView, exactMarketPriceDelta, getAnalystTradeFlow, signedMarketReviewProblem, validMarketEntryBand, type AnalystMarket, type AnalystOrderType, type AnalystSide } from "@/lib/analyst-trade-flow";
import { trpc } from "@/lib/trpc";
import type { CoreAnalystRecommendationConfirmation, CoreAnalystRecommendationInput, CoreAnalystRecommendationPreview } from "../../../server/core-adapter";
type ConfirmRequest = Omit<CoreAnalystRecommendationInput, "actorTelegramId"> & { previewToken: string };

type Target = { price: string; percent: string };
type PublicationState = "QUEUED" | "PUBLISHING" | "DELIVERED" | "RETRYING" | "FAILED" | "SAVED";

const publicationCopy: Record<PublicationState, { label: string; className: string }> = {
  SAVED: { label: "محفوظة من دون قنوات", className: "text-slate-200" },
  QUEUED: { label: "في انتظار Outbox", className: "text-cyan-200" },
  PUBLISHING: { label: "جارٍ التسليم", className: "text-cyan-200" },
  DELIVERED: { label: "تم التسليم", className: "text-emerald-200" },
  RETRYING: { label: "إعادة محاولة مجدولة", className: "text-amber-200" },
  FAILED: { label: "تعذر التسليم", className: "text-rose-200" },
};

function ChoiceCard<T extends string>({ value, selected, title, detail, onSelect }: { value: T; selected: boolean; title: string; detail: string; onSelect: (value: T) => void }) {
  return <button type="button" onClick={() => onSelect(value)} className={`rounded-2xl border p-4 text-right transition ${selected ? "border-cyan-300 bg-cyan-300/10 shadow-[0_0_0_1px_rgba(103,232,249,.15)]" : "border-white/10 bg-white/[.02] hover:border-white/25"}`}><p className="font-semibold">{title}</p><p className="mt-1 text-xs text-muted-foreground">{detail}</p></button>;
}

function ComposerError({ error }: { error: { message: string; data?: unknown } | null | undefined }) {
  if (!error) return null;
  const data = error.data;
  const reason = data && typeof data === "object" && "analystPreviewReason" in data ? data.analystPreviewReason : undefined;
  const validation = analystValidationMessage(analystConfirmRejectionReason(data) ?? (typeof reason === "string" ? reason : error.message));
  return <div className="rounded-2xl border border-rose-400/20 bg-rose-500/10 p-4 text-sm text-rose-100"><p className="font-semibold">تحقق حقل: {validation.title}</p><p className="mt-1">{validation.message}</p></div>;
}

export default function AnalystWorkspace() {
  const [market, setMarket] = useState<AnalystMarket>("Futures");
  const [side, setSide] = useState<AnalystSide>("LONG");
  const [orderType, setOrderType] = useState<AnalystOrderType>("LIMIT");
  const [asset, setAsset] = useState("BTCUSDT");
  const [entry, setEntry] = useState("");
  const [marketMin, setMarketMin] = useState("");
  const [marketMax, setMarketMax] = useState("");
  const [previewIndicative, setPreviewIndicative] = useState<string | null>(null);
  const [stopLoss, setStopLoss] = useState("");
  const [notes, setNotes] = useState("");
  const [leverage, setLeverage] = useState("");
  const [targets, setTargets] = useState<Target[]>([{ price: "", percent: "100" }]);
  const [preview, setPreview] = useState<CoreAnalystRecommendationPreview | null>(null);
  const [success, setSuccess] = useState<CoreAnalystRecommendationConfirmation | null>(null);
  const [attemptRef, setAttemptRef] = useState<string | null>(null);
  const [recoveryInitialized, setRecoveryInitialized] = useState(false);
  const [savedInput, setSavedInput] = useState("");
  const [pendingConfirm, setPendingConfirm] = useState<ConfirmRequest | null>(null);
  const busy = useRef(false);
  const channelsInitialized = useRef(false);
  const [reviewInput, setReviewInput] = useState("");
  const [selectedChannelIds, setSelectedChannelIds] = useState<number[]>([]);

  const symbol = normalizeSymbol(asset);
  const tradeFlow = getAnalystTradeFlow(market, orderType);
  const isMarket = !tradeFlow.manualEntryRequired;
  const dashboard = trpc.capitalguard.analyst.dashboard.useQuery(undefined, { refetchInterval: 30_000, refetchOnWindowFocus: true });
  const assets = trpc.capitalguard.analyst.assets.useQuery({ market });
  const channels = trpc.capitalguard.analyst.publicationChannels.useQuery();
  const price = trpc.capitalguard.core.price.useQuery({ symbol, market }, {
    enabled: symbol.length >= 3,
    refetchInterval: isMarket
      ? query => analystMarketQuoteRefreshDelay(query.state.data, symbol, market, query.state.dataUpdatedAt, Date.now())
      : 15_000,
    refetchIntervalInBackground: false,
    // Handle visibility once for MARKET, including Telegram frames; do not duplicate it through the query focus manager.
    refetchOnWindowFocus: isMarket ? false : undefined,
    retry: isMarket ? false : undefined,
  });
  const refetchQuote = price.refetch;
  useEffect(() => {
    if (!isMarket || symbol.length < 3) return;
    const onVisible = () => {
      if (document.visibilityState === "visible") void refetchQuote({ cancelRefetch: false });
    };
    document.addEventListener("visibilitychange", onVisible);
    return () => document.removeEventListener("visibilitychange", onVisible);
  }, [isMarket, market, symbol, refetchQuote]);
  const { data: identity } = trpc.auth.me.useQuery();
  const recoveryKey = identity?.openId ? `cg-create-outcome:${identity.openId}` : null;
  useEffect(() => {
    if (!recoveryKey) return;
    try {
      const saved = window.sessionStorage.getItem(recoveryKey);
      setAttemptRef(saved && /^preview-v1-[a-f0-9]{64}$/.test(saved) ? saved : null);
    } catch { setAttemptRef(null); }
    setRecoveryInitialized(true);
  }, [recoveryKey]);
  const recovery = trpc.capitalguard.analyst.recommendationAttempt.useQuery(
    { attemptRef: attemptRef ?? "" }, { enabled: Boolean(attemptRef && !pendingConfirm), retry: false, refetchOnWindowFocus: false },
  );
  useEffect(() => {
    if (recovery.data?.state === "SAVED") setSuccess(recovery.data.confirmation);
  }, [recovery.data]);
  const recoveryBlocked = !recoveryInitialized || Boolean(attemptRef && !pendingConfirm &&
    (recovery.isFetching || recovery.isError || !recovery.data || recovery.data.state === "IN_PROGRESS"));
  const rememberAttempt = (value: string) => {
    if (recoveryKey) { try { window.sessionStorage.setItem(recoveryKey, value); } catch { /* Core still deduplicates if storage is unavailable. */ } }
    setAttemptRef(value);
  };
  const previewMutation = trpc.capitalguard.analyst.previewRecommendation.useMutation({
    onSuccess: (result, input) => { setPreview(result); setReviewInput(JSON.stringify(input)); },
    onSettled: () => { busy.current = false; },
  });
  const confirmMutation = trpc.capitalguard.analyst.confirmRecommendation.useMutation({
    onSuccess: (result, submitted) => {
      const { previewToken: _token, reviewedMarketEntry: _entry, ...values } = submitted;
      setSavedInput(JSON.stringify(values));
      setPreview(null); setPendingConfirm(null); setSuccess(result);
    },
    onError: error => {
      if (analystConfirmRejectionReason(error.data)) {
        // Keep the attempt reference so Core can prove whether a previous use saved a row.
        setPreview(null);
        setPendingConfirm(null);
      }
    },
    onSettled: () => { busy.current = false; },
  });
  const confirmedPublicRef = success?.public_ref;
  const publicationStatus = trpc.capitalguard.analyst.recommendationPublication.useQuery(
    { publicRef: confirmedPublicRef ?? "pending" },
    {
      enabled: Boolean(confirmedPublicRef),
      refetchInterval: query => {
        const state = query.state.data?.publication.state;
        return state === "QUEUED" || state === "PUBLISHING" || state === "RETRYING" ? 5_000 : false;
      },
    },
  );

  const availableChannels = channels.data ?? [];
  const assetSuggestions = assets.data?.map(item => item.symbol) ?? [];
  const [, tickQuoteClock] = useState(0);
  const priceView = analystVenueView(price.data, symbol, market, price.dataUpdatedAt, Date.now());
  useEffect(() => {
    if (!priceView) return;
    const id = window.setTimeout(() => tickQuoteClock(value => value + 1), Math.max(0, priceView.expires - Date.now()));
    return () => window.clearTimeout(id);
  }, [priceView?.expires]);
  useEffect(() => {
    const expires = Date.parse(preview?.preview_expires_at ?? preview?.market_review_expires_at ?? "");
    if (!Number.isFinite(expires)) return;
    const id = window.setTimeout(() => tickQuoteClock(value => value + 1), Math.max(0, expires - Date.now()));
    return () => window.clearTimeout(id);
  }, [preview?.market_review_expires_at, preview?.preview_expires_at]);
  const marketQuoteIsUsable = () => !isMarket || analystVenueView(price.data, symbol, market, price.dataUpdatedAt, Date.now())?.timed === true;
  const priceText = priceView ? (priceView.timed ? (priceView.exact ?? "الدقة غير متاحة") :
    `${priceView.value.toLocaleString()} · عرض فقط، وقت الاستلام ${new Date(priceView.stamp).toISOString().slice(11,19)} UTC`)
    : price.isLoading ? "جارٍ التحميل…" : "غير متاح";
  const parsedTargets = useMemo(() => targets.map(target => ({ price: normalizeFinancialNumber(target.price), percent: normalizeFinancialNumber(target.percent) })), [targets]);
  const targetTotal = parsedTargets.reduce((sum, target) => sum + (Number.isFinite(target.percent) ? target.percent : 0), 0);
  const publication = publicationStatus.data?.publication;
  const publicationState = publication?.state ?? success?.publication.state;
  const publicationTone = publicationState ? publicationCopy[publicationState as PublicationState] : null;

  useEffect(() => { if (!tradeFlow.allowedSides.includes(side)) setSide("LONG"); }, [side, tradeFlow.allowedSides]);
  useEffect(() => { if (channels.data && !channelsInitialized.current) {
    channelsInitialized.current = true;
    setSelectedChannelIds(channels.data.map(channel => channel.id));
  } }, [channels.data]);
  useEffect(() => { if (assets.data?.length && !assets.data.some(item => item.symbol === symbol)) setAsset(assets.data[0].symbol); }, [assets.data, symbol]);

  const updateTarget = (index: number, key: keyof Target, value: string) => setTargets(items => items.map((item, itemIndex) => itemIndex === index ? { ...item, [key]: value } : item));
  const marketBandValid = validMarketEntryBand(marketMin.trim(), marketMax.trim());
  const payload = () => ({ ...(isMarket ? {marketEntryBand:{min:marketMin.trim(),max:marketMax.trim()}} : {}), asset: symbol, side, market, orderType, entry: isMarket ? 0 : normalizeFinancialNumber(entry), stopLoss: normalizeFinancialNumber(stopLoss), targetsRaw: parsedTargets.map(target => `${target.price}@${target.percent}`).join(" "), notes, ...(market === "Futures" && leverage.trim() ? { leverage: leverage.trim() } : {}), channelIds: selectedChannelIds });
  const entryIsValid = isMarket ? priceView?.timed === true && marketBandValid : (Number.isFinite(normalizeFinancialNumber(entry)) && normalizeFinancialNumber(entry) > 0);
  const canPreview = symbol.length >= 3 && entryIsValid && Number.isFinite(normalizeFinancialNumber(stopLoss)) && normalizeFinancialNumber(stopLoss) > 0 && parsedTargets.length > 0 && parsedTargets.every(target => target.price > 0 && target.percent >= 0 && Number.isFinite(target.price) && Number.isFinite(target.percent)) && Math.abs(targetTotal - 100) < 0.001;

  const alreadySaved = Boolean(success) && savedInput === JSON.stringify(payload());
  const matchingPreview = Boolean(preview?.preview_token) && reviewInput === JSON.stringify(payload());
  const marketReviewProblem = isMarket && preview ? signedMarketReviewProblem(preview, payload(), Date.now()) : null;
  const limitReviewExpiry = preview?.order_type === "LIMIT" ? Date.parse(preview.preview_expires_at ?? "") : NaN;
  const limitReviewExpired = Number.isFinite(limitReviewExpiry) && Date.now() >= limitReviewExpiry;
  const pendingMarketExpired = pendingConfirm?.orderType === "MARKET" &&
    !(Date.parse(preview?.market_review_expires_at ?? "") > Date.now());
  const delta = preview?.order_type === "MARKET" ? exactMarketPriceDelta(preview.entry, previewIndicative) : null;


  return <DashboardLayout><main dir="rtl" className="mx-auto max-w-5xl space-y-6"><header><p className="text-xs font-semibold uppercase tracking-[.2em] text-cyan-300">Analyst Desk · Guided Flow</p><h1 className="mt-2 text-3xl font-semibold">إنشاء توصية بخطوات واضحة</h1><p className="mt-2 max-w-2xl text-sm leading-6 text-muted-foreground">اتبع التسلسل من السوق إلى الأمر؛ Core هو مصدر السعر والتحقق والنشر.</p></header>
    <section className="rounded-3xl border border-violet-300/15 bg-violet-300/[.04] p-5"><div className="flex flex-wrap items-center justify-between gap-3"><div><p className="text-xs font-semibold uppercase tracking-[.16em] text-violet-200">Signal Health</p><h2 className="mt-1 font-semibold">صحة السجل المنشور</h2></div>{dashboard.data?.health.eligible_for_ranking ? <span className="rounded-full bg-emerald-300/10 px-3 py-1 text-xs text-emerald-200">مؤهل للترتيب</span> : <span className="rounded-full bg-amber-300/10 px-3 py-1 text-xs text-amber-200">عينة غير كافية</span>}</div>{dashboard.isLoading ? <p className="mt-3 text-sm text-muted-foreground">جارٍ تحميل مؤشرات Core…</p> : dashboard.isError ? <p className="mt-3 text-sm text-amber-100">تعذر تحميل مؤشرات الصحة؛ لا تؤثر على إنشاء المعاينة.</p> : dashboard.data ? <div className="mt-4 grid gap-3 sm:grid-cols-3 lg:grid-cols-6"><HealthMetric label="Sample" value={String(dashboard.data.health.sample_size)}/><HealthMetric label="Win Rate" value={`${dashboard.data.health.win_rate_pct.toFixed(1)}%`}/><HealthMetric label="PnL" value={`${dashboard.data.health.total_pnl_pct.toFixed(2)}%`}/><HealthMetric label="PF" value={dashboard.data.health.profit_factor_infinite ? "∞" : dashboard.data.health.profit_factor?.toFixed(2) ?? "—"}/><HealthMetric label="Drawdown" value={`${dashboard.data.health.max_drawdown_pct.toFixed(2)}%`}/><HealthMetric label="Exposure" value={`${dashboard.data.health.risk_exposure_pct.toFixed(2)}%`}/><HealthMetric label="Avg TP1" value={dashboard.data.health.signal_health.avg_minutes_to_first_target == null ? "—" : `${dashboard.data.health.signal_health.avg_minutes_to_first_target.toFixed(0)}m`}/><HealthMetric label="Reversed" value={String(dashboard.data.health.signal_health.reversed_before_entry_count)}/></div> : null}</section>
    <section className="space-y-6 rounded-3xl border border-white/10 bg-card/70 p-5"><Step title="١. السوق"><div className="grid gap-3 sm:grid-cols-2"><ChoiceCard value="Spot" selected={market === "Spot"} onSelect={setMarket} title="Spot" detail="شراء Long فقط؛ لا يوجد Short."/><ChoiceCard value="Futures" selected={market === "Futures"} onSelect={setMarket} title="Futures" detail="يمكن اختيار Long أو Short."/></div></Step><Step title="٢. الاتجاه"><div className="grid gap-3 sm:grid-cols-2"><ChoiceCard value="LONG" selected={side === "LONG"} onSelect={setSide} title="LONG" detail="الاستفادة من صعود السعر."/>{market === "Futures" ? <ChoiceCard value="SHORT" selected={side === "SHORT"} onSelect={setSide} title="SHORT" detail="الاستفادة من هبوط السعر."/> : null}</div></Step><Step title="٣. الأصل"><div className="grid gap-3 sm:grid-cols-[1fr_200px]"><div><Input list="asset-suggestions" value={asset} onChange={event => setAsset(event.target.value)} onBlur={() => setAsset(symbol)} placeholder="مثال BTCUSDT"/><datalist id="asset-suggestions">{assetSuggestions.map(item => <option key={item} value={item}/>)}</datalist><p className="mt-2 text-xs text-muted-foreground">{assets.isLoading ? "جارٍ تحميل اقتراحات Core…" : assets.isError ? "تعذر تحميل الاقتراحات؛ أدخل رمزاً صحيحاً يدوياً." : `اقتراحات Core لـ${market}: ${assetSuggestions.join(" · ")}`}</p></div><Metric label={priceView && !priceView.timed ? "رصد السعر" : "سعر المنصة المؤرّخ"} value={priceText}/></div></Step><Step title="٤. نوع الأمر"><div className="grid gap-3 sm:grid-cols-3"><ChoiceCard value="MARKET" selected={orderType === "MARKET"} onSelect={setOrderType} title="Market" detail="يحتاج سعراً حديثاً بطابع وقت من المنصة."/><ChoiceCard value="LIMIT" selected={orderType === "LIMIT"} onSelect={setOrderType} title="Limit" detail="أدخل السعر المطلوب لتنفيذ الطلب."/><ChoiceCard value="STOP_MARKET" selected={orderType === "STOP_MARKET"} onSelect={setOrderType} title="Stop Market" detail="أدخل سعر التفعيل؛ ينفذ كسوق عند تحققه."/></div></Step></section>
    <section className="grid gap-4 rounded-3xl border border-white/10 bg-card/70 p-5 md:grid-cols-2">{isMarket ? <div className="rounded-2xl border border-dashed border-white/10 bg-white/[.02] p-4"><p className="font-medium">سعر الدخول تلقائي</p><p className="mt-1 text-xs text-muted-foreground">يتحقق Core من وقت دخول المعاينة الموقعة ونطاقها قبل التأكيد.</p><div className="mt-3 grid gap-2 sm:grid-cols-2"><label className="space-y-1"><span>أدنى دخول MARKET</span><Input inputMode="decimal" value={marketMin} onChange={event => setMarketMin(event.target.value)}/></label><label className="space-y-1"><span>أعلى دخول MARKET</span><Input inputMode="decimal" value={marketMax} onChange={event => setMarketMax(event.target.value)}/></label></div></div> : <label className="space-y-2 text-sm"><span>{orderType === "STOP_MARKET" ? "سعر التفعيل" : "سعر الدخول"}</span><Input inputMode="decimal" value={entry} onChange={event => setEntry(event.target.value)} placeholder="مثال 77K أو ٧٧٠٠٠"/></label>}<label className="space-y-2 text-sm"><span>وقف الخسارة</span><Input inputMode="decimal" value={stopLoss} onChange={event => setStopLoss(event.target.value)} placeholder="مثال 75K أو ٧٥٠٠٠"/></label></section>
    <section className="rounded-3xl border border-white/10 bg-card/70 p-5"><div className="flex items-center justify-between"><div><p className="text-xs font-semibold text-cyan-300">٥. إدارة الخروج</p><h2 className="mt-1 font-semibold">الأهداف ونسب الإغلاق</h2></div><Button size="sm" variant="outline" onClick={() => setTargets([...targets, { price: "", percent: "" }])}>إضافة هدف</Button></div><div className="mt-4 space-y-2">{targets.map((target, index) => <div key={index} className="grid grid-cols-[1fr_110px_38px] gap-2"><Input inputMode="decimal" value={target.price} placeholder={`هدف ${index + 1}`} onChange={event => updateTarget(index, "price", event.target.value)}/><Input inputMode="decimal" value={target.percent} placeholder="نسبة %" onChange={event => updateTarget(index, "percent", event.target.value)}/><Button size="icon" variant="ghost" disabled={targets.length === 1} onClick={() => setTargets(targets.filter((_, itemIndex) => itemIndex !== index))}>×</Button></div>)}</div><p className={Math.abs(targetTotal - 100) < 0.001 ? "mt-3 text-xs text-emerald-300" : "mt-3 text-xs text-amber-200"}>مجموع نسب الإغلاق: {Number.isFinite(targetTotal) ? targetTotal : 0}%</p></section>
    <section className="rounded-3xl border border-white/10 bg-card/70 p-5"><div className="flex flex-wrap justify-between gap-3"><div><p className="text-xs font-semibold text-cyan-300">٦. النشر</p><h2 className="mt-1 font-semibold">اختر القنوات</h2></div><div className="flex gap-2"><Button size="sm" variant="outline" onClick={() => setSelectedChannelIds(availableChannels.map(channel => channel.id))}>تحديد الكل</Button><Button size="sm" variant="ghost" onClick={() => setSelectedChannelIds([])}>استبعاد الكل</Button></div></div><div className="mt-3 space-y-2">{availableChannels.map(channel => <label key={channel.id} className="flex cursor-pointer items-center justify-between rounded-2xl border border-white/8 bg-white/[.025] p-3 text-sm"><span>{channel.title}{channel.username ? <span className="mr-2 text-xs text-muted-foreground">@{channel.username}</span> : null}</span><input type="checkbox" checked={selectedChannelIds.includes(channel.id)} onChange={() => setSelectedChannelIds(current => current.includes(channel.id) ? current.filter(id => id !== channel.id) : [...current, channel.id])} className="h-4 w-4 accent-cyan-400" /></label>)}</div></section>
    <section className="rounded-3xl border border-white/10 bg-card/70 p-5">{market === "Futures" ? <label className="mb-4 block space-y-2 text-sm"><span>الرافعة (اختيارية، عدد صحيح من 1 إلى 125)</span><Input inputMode="numeric" value={leverage} onChange={event => setLeverage(event.target.value)} placeholder="اتركها فارغة إن لم تحدد رافعة"/><span className="block text-xs text-muted-foreground">لا تُضاف رافعة تلقائية. السوق الفوري (Spot) بلا رافعة.</span></label> : null}<label className="space-y-2 text-sm"><span>ملاحظة اختيارية</span><Textarea value={notes} onChange={event => setNotes(event.target.value)} /></label><div className="mt-5 flex flex-wrap gap-3"><Button onClick={() => {
      if (!busy.current && !pendingConfirm && !alreadySaved && !recoveryBlocked && canPreview && marketQuoteIsUsable()) {
        busy.current = true;
        setPreview(null);
        setPreviewIndicative(isMarket ? priceView?.exact ?? null : null);
        previewMutation.mutate(payload());
      }
    }} disabled={!canPreview || alreadySaved || recoveryBlocked || Boolean(pendingConfirm) || previewMutation.isPending}>{previewMutation.isPending ? "جارٍ التحقق…" : alreadySaved ? "حُفظت هذه القيم" : "معاينة آمنة"}</Button><Button variant="outline" disabled={pendingMarketExpired || (!pendingConfirm && (recoveryBlocked || !matchingPreview || (isMarket ? Boolean(marketReviewProblem) : !canPreview || limitReviewExpired))) || confirmMutation.isPending || previewMutation.isPending} onClick={() => {
      if (busy.current || pendingMarketExpired || (recoveryBlocked && !pendingConfirm)) return;
      const reviewed = pendingConfirm ?? (preview && matchingPreview &&
        (isMarket ? !signedMarketReviewProblem(preview, payload(), Date.now()) : canPreview && !(Date.now() >= limitReviewExpiry))
        ? { ...payload(), previewToken: preview.preview_token, ...(isMarket ? { reviewedMarketEntry: preview.entry } : {}) } : null);
      if (!reviewed) return;
      busy.current = true;
      if (!pendingConfirm && preview) rememberAttempt(preview.attempt_ref);
      setPendingConfirm(reviewed);
      confirmMutation.mutate(reviewed);
    }}>{confirmMutation.isPending ? "جارٍ التأكيد…" : pendingConfirm ? "أعد المحاولة بنفس التأكيد" : "تأكيد وإنشاء"}</Button></div>{!canPreview ? <p className="mt-3 text-xs text-amber-200">{isMarket && !priceView?.timed ? "لا تتوفر لقطة منصة مؤرّخة؛ لا يمكن طلب معاينة جديدة." : isMarket && !marketBandValid ? "أدخل حدود دخول MARKET المعتمدة بالضبط." : "أكمل الحقول المطلوبة واجعل نسب الأهداف 100% قبل المعاينة."}</p> : null}</section>
    {attemptRef && !pendingConfirm && (recoveryBlocked || recovery.data?.state === "NOT_RECORDED") ? <div role="status" className="rounded-lg border p-4 text-sm">
      {recovery.data?.state === "NOT_RECORDED" ? "لا يظهر تأكيد محفوظ لهذه المحاولة في Core." : "جارٍ التحقق من نتيجة محاولة التأكيد السابقة قبل السماح بمعاينة أخرى."}
      {recovery.isError || recovery.data?.state === "IN_PROGRESS" ? <Button variant="outline" size="sm" onClick={() => void recovery.refetch()}>تحقق من النتيجة مجدداً</Button> : null}
    </div> : null}
    {pendingMarketExpired && !confirmMutation.isPending ? <Button variant="outline" onClick={() => setPendingConfirm(null)}>تحقق من نتيجة التأكيد السابق</Button> : null}<ComposerError error={previewMutation.error}/>{pendingConfirm && confirmMutation.error ? <p role="status" className="text-sm text-amber-200">لم يصل رد مؤكد. أعد المحاولة بنفس التأكيد؛ لن تُرسل القيم المعدّلة.</p> : <ComposerError error={confirmMutation.error}/>}{preview && !pendingConfirm && (!matchingPreview || marketReviewProblem || limitReviewExpired) ? <p role="status" className="text-sm text-amber-200">{!matchingPreview || marketReviewProblem === "TERMS" ? "أعد المعاينة: اختلفت الشروط أو القنوات." : marketReviewProblem === "OUTSIDE" ? "دخول المعاينة الموقعة خارج النطاق المعتمد؛ التأكيد معطّل." : "انتهت صلاحية المعاينة الموقعة؛ التأكيد معطّل."}</p> : null}{preview ? <section aria-label="تفاصيل معاينة Core" className="rounded-3xl border border-cyan-300/20 bg-cyan-300/[.04] p-5 text-sm"><p className="font-semibold text-cyan-200">المعاينة لا تحفظ توصية</p><p className="mt-2">{preview.asset} · {preview.market} · {preview.side} · {preview.order_type}</p><p className="mt-2">الدخول: {preview.entry} · الوقف: {preview.stop_loss} · الرافعة: {preview.leverage_x ?? "غير محددة"}</p>{preview.order_type === "LIMIT" ? <><p>{preview.initial_lifecycle_status === "PENDING" ? "حالة البدء المتوقعة بعد التأكيد: معلّقة (PENDING)" : "حالة البدء المتوقعة بعد التأكيد غير متاحة."}</p><p>انتهاء المعاينة (UTC): {Number.isFinite(limitReviewExpiry) ? <time dateTime={new Date(limitReviewExpiry).toISOString()} dir="ltr">{new Date(limitReviewExpiry).toISOString()}</time> : "غير متاح"}</p></> : null}{preview.order_type === "MARKET" ? <><p>دخول المعاينة الموقع هو السعر الذي سيُسجّل: <bdi>{preview.entry}</bdi></p><p>{previewIndicative ? <>آخر سعر مُعلن عند طلب المعاينة: <bdi>{previewIndicative}</bdi> · الفرق: <bdi>{delta ?? "غير متاح"}</bdi></> : "فرق السعر غير متاح."}</p><p>النطاق المعتمد: <bdi>{preview.market_entry_band?.min ?? "—"}</bdi> إلى <bdi>{preview.market_entry_band?.max ?? "—"}</bdi> (العرض <bdi>{preview.market_entry_band_width_pct ?? "—"}%</bdi>)</p></> : null}<ol className="mt-2 list-inside list-decimal">{preview.targets.map((row, index) => <li key={index}>{row.price} ({row.close_percent}%)</li>)}</ol><p className="mt-2">القنوات المؤهلة ({preview.publication.eligible_channel_count}): {preview.publication.channels?.map(channel => channel.title).join("، ") || "لا توجد"}</p>{preview.notes ? <p className="mt-2 break-words">الملاحظة: {preview.notes}</p> : null}</section> : null}
    {success ? <section aria-live="polite" className="rounded-3xl border border-emerald-300/20 bg-emerald-300/[.04] p-5 text-sm"><p className="font-semibold text-emerald-200">تم التأكيد: {success.public_ref}</p><p className="mt-2 text-muted-foreground">حالة الإنشاء: {success.publication.state} · تسليمات Outbox: {success.publication.queued_delivery_count}</p>{success.market_confirmation ? <p>الدخول المراجع المسجّل: <bdi>{success.market_confirmation.reviewed_entry}</bdi> · سعر المنصة عند التأكيد: <bdi>{success.market_confirmation.venue_price}</bdi> · الفرق: <bdi>{success.market_confirmation.delta_from_reviewed_entry}</bdi></p> : null}<PublicationPanel publication={publication} state={publicationState} tone={publicationTone} isLoading={publicationStatus.isLoading} isError={publicationStatus.isError} onRetry={() => publicationStatus.refetch()}/></section> : null}
  </main></DashboardLayout>;
}

function Step({ title, children }: { title: string; children: React.ReactNode }) { return <div><p className="mb-3 text-xs font-semibold text-cyan-300">{title}</p>{children}</div>; }
function Metric({ label, value }: { label: string; value: string }) { return <div className="rounded-2xl border border-cyan-300/15 bg-cyan-300/[.04] p-3"><p className="text-xs text-muted-foreground">{label}</p><p className="mt-1 font-mono text-lg text-cyan-200">{value}</p></div>; }
function HealthMetric({ label, value }: { label: string; value: string }) { return <div className="rounded-xl border border-white/8 bg-white/[.04] p-3"><p className="text-[10px] text-muted-foreground">{label}</p><p className="mt-1 font-mono text-sm text-violet-100">{value}</p></div>; }
function PublicationPanel({ publication, state, tone, isLoading, isError, onRetry }: { publication: any; state: string | undefined; tone: { label: string; className: string } | null; isLoading: boolean; isError: boolean; onRetry: () => void }) {
  if (!state) return null;
  if (isLoading && !publication) return <p className="mt-4 text-xs text-cyan-100">جارٍ جلب حالة التسليم من Outbox…</p>;
  if (isError) return <div className="mt-4 rounded-2xl border border-amber-300/20 bg-amber-300/5 p-3"><p className="text-xs text-amber-100">تعذر تحديث حالة التسليم الآن. لم نعتبر النشر ناجحاً.</p><Button className="mt-2" size="sm" variant="outline" onClick={onRetry}>تحديث الحالة</Button></div>;
  return <div className="mt-4 rounded-2xl border border-white/10 bg-slate-950/30 p-4"><div className="flex items-center justify-between gap-4"><p className="font-medium">متابعة التسليم لكل قناة</p><p className={`text-xs font-semibold ${tone?.className ?? "text-muted-foreground"}`}>{tone?.label ?? state}</p></div><p className="mt-1 text-xs text-muted-foreground">تتحدث الحالة تلقائياً كل 5 ثوانٍ فقط أثناء وجود تسليم قيد التنفيذ أو إعادة محاولة.</p><div className="mt-3 space-y-2">{publication?.channels?.map((channel: any) => { const channelTone = publicationCopy[channel.state as PublicationState]; const retryScheduled = channel.state === "RETRYING" && Boolean(channel.next_attempt_at); return <div key={channel.channel_id} className="flex items-center justify-between rounded-xl border border-white/8 bg-white/[.025] px-3 py-2"><div><p className="text-sm">{channel.channel_title}</p><p className="text-[11px] text-muted-foreground">محاولات: {channel.attempts}{retryScheduled ? " · إعادة محاولة مجدولة" : ""}</p></div><span className={`text-xs font-medium ${channelTone?.className ?? "text-muted-foreground"}`}>{channelTone?.label ?? channel.state}</span></div>; })}</div>{publication?.failed_count ? <p className="mt-3 text-xs text-rose-100">فشل تسليم قناة واحدة أو أكثر. تحقق من عضوية البوت وصلاحية النشر في القناة، ثم راقب حالة إعادة المحاولة؛ لا تعِد إنشاء التوصية.</p> : null}<Button className="mt-3" size="sm" variant="outline" onClick={onRetry}>تحديث الحالة</Button></div>;
}
