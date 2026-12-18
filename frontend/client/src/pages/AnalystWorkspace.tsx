import { RecommendationChart } from "@/components/RecommendationChart";
import { useEffect, useLayoutEffect, useMemo, useRef, useState } from "react";
import { WorkspaceReadState } from "@/components/WorkspaceReadState";
import DashboardLayout from "@/components/DashboardLayout";
import { AnalystCreationLevelInput, AnalystCreationTemplate, exitSharePresets, type CreationSeed } from "@/components/AnalystCreationInputs";
import { AnalystHealthSummary } from "@/components/AnalystHealthSummary";
import { analystDashboardCopy } from "@shared/arabic-user-copy.generated";
import { Button } from "@/components/ui/button";
import { Input } from "@/components/ui/input";
import { Textarea } from "@/components/ui/textarea";
import { normalizeFinancialNumber, normalizeSymbol } from "@/lib/financial-input";
import { analystConfirmRejectionReason, analystValidationMessage } from "@/lib/analyst-validation-message";
import { analystMarketQuoteRefreshDelay, analystVenueView, exactMarketPriceDelta, getAnalystTradeFlow, signedMarketReviewProblem, defaultSlippagePct, indicativeSlippageBand, priceInsideSlippageBand, validSlippagePct, type AnalystMarket, type AnalystOrderType, type AnalystSide } from "@/lib/analyst-trade-flow";
import { trpc } from "@/lib/trpc";
import type { CoreAnalystPublicationStatus, CoreAnalystRecommendationConfirmation, CoreAnalystRecommendationInput, CoreAnalystRecommendationPreview } from "../../../server/core-adapter";
type ConfirmRequest = Omit<CoreAnalystRecommendationInput, "actorTelegramId"> & { previewToken: string };

type Target = { price: string; percent: string };
const orderTitle: Record<AnalystOrderType, string> = { MARKET: "بسعر السوق", LIMIT: "بسعر محدد", STOP_MARKET: "وقف بسعر السوق" };
const marketTitle: Record<AnalystMarket, string> = { Spot: "فوري", Futures: "عقود آجلة" };
const sideTitle: Record<AnalystSide, string> = { LONG: "شراء", SHORT: "بيع" };

function marketDisplayLabel(market: string) {
  return market === "Spot" || market === "Futures" ? marketTitle[market] : "غير متاح";
}
type PublicationState = CoreAnalystPublicationStatus["publication"]["state"];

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
  const message = analystConfirmRejectionReason(data) === "MARKET_REVIEW_CHANGED" && error.message.startsWith("لم تُنشأ توصية: سعر المعاينة ") ? error.message : validation.message;
  return <div className="rounded-2xl border border-rose-400/20 bg-rose-500/10 p-4 text-sm text-rose-100"><p className="font-semibold">تحقق حقل: {validation.title}</p><p className="mt-1">{message}</p></div>;
}

export default function AnalystWorkspace() {
  const launch = new URLSearchParams(typeof location !== 'undefined' ? location.search : '');
  const [market, setMarket] = useState<AnalystMarket>(launch.get('market') === 'Spot' ? 'Spot' : 'Futures');
  const [side, setSide] = useState<AnalystSide>(launch.get('market') === 'Futures' && launch.get('side') === 'SHORT' ? 'SHORT' : 'LONG');
  const [orderType, setOrderType] = useState<AnalystOrderType>("MARKET");
  const [asset, setAsset] = useState(/^[A-Z0-9]{3,24}$/.test(launch.get('asset') ?? '') ? launch.get('asset')! : 'BTCUSDT');
  const [entry, setEntry] = useState("");
  const [slippage, setSlippage] = useState(defaultSlippagePct);
  const [stopLoss, setStopLoss] = useState("");
  const [notes, setNotes] = useState("");
  const [leverage, setLeverage] = useState("");
  const [targets, setTargets] = useState<Target[]>([{ price: "", percent: "100" }]);
  const [recentAsset, setRecentAsset] = useState<{market:AnalystMarket;symbol:string} | null>(null);
  const [lastPreviewSeed, setLastPreviewSeed] = useState<{market:AnalystMarket;seed:CreationSeed} | null>(null);
  const applyCreationSeed = (seed: CreationSeed) => {
    setAsset(seed.asset); setSide(seed.side); setOrderType(seed.orderType); setEntry(seed.entry);
    setStopLoss(seed.stop); setTargets(seed.targets.map(target=>({...target})));
  };
  const [preview, setPreview] = useState<CoreAnalystRecommendationPreview | null>(null);
  const reviewHeading = useRef<HTMLHeadingElement>(null);
  const publicationChannels = useRef<HTMLElement>(null);
  const publicationHeading = useRef<HTMLHeadingElement>(null);
  const focusPublicationChannels = () => {
    const target = publicationChannels.current?.querySelector<HTMLInputElement>('input[type="checkbox"]:not(:disabled)')
      ?? publicationHeading.current;
    target?.focus({preventScroll: true});
    target?.scrollIntoView?.({block: "center"});
  };
  const [success, setSuccess] = useState<CoreAnalystRecommendationConfirmation | null>(null);
  const [attemptRef, setAttemptRef] = useState<string | null>(null);
  const [recoveryInitialized, setRecoveryInitialized] = useState(false);
  const [savedInput, setSavedInput] = useState("");
  const [pendingConfirm, setPendingConfirm] = useState<ConfirmRequest | null>(null);
  const busy = useRef(false);
  const channelsInitialized = useRef(false);
  const [reviewInput, setReviewInput] = useState("");
  const [reviewInvalidated, setReviewInvalidated] = useState(false);
  const currentInput = useRef({ key: "", revision: 0 });
  const previewRequestedAt = useRef(0);
  const confirmRequestedAt = useRef(0);
  const [selectedChannelIds, setSelectedChannelIds] = useState<number[]>([]);

  const symbol = normalizeSymbol(asset);
  const tradeFlow = getAnalystTradeFlow(market, orderType);
  const isMarket = !tradeFlow.manualEntryRequired;
  const dashboard = trpc.capitalguard.analyst.dashboard.useQuery(undefined, { refetchInterval: 30_000, refetchOnWindowFocus: true });
  const healthRead = dashboard.isError || dashboard.fetchStatus === "paused" ? undefined : dashboard.data?.health;
  const health = healthRead && Number.isSafeInteger(healthRead.sample_size) && healthRead.sample_size >= 0 ? healthRead : undefined;
  const closedSample = health ? `عدد التوصيات المقاسة: ${health.sample_size}` : undefined;
  // The dashboard returns no activated, valid-entry count. A zero sum alone does not establish a measured exposure.
  const stopExposure = health && Number.isFinite(health.risk_exposure_pct) && health.risk_exposure_pct > 0
    ? `${health.risk_exposure_pct.toFixed(2)}%` : null;
  const assets = trpc.capitalguard.analyst.assets.useQuery({ market });
  const channels = trpc.capitalguard.analyst.publicationChannels.useQuery();
  const price = trpc.capitalguard.core.price.useQuery({ symbol, market }, {
    enabled: symbol.length >= 3,
    // Do not make the fresh venue quote wait for the dashboard read batch.
    trpc: { context: { authorMarketQuote: isMarket } },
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
  const preferencesKey = identity?.openId ? `cg-analyst-create-preferences:${identity.openId}` : null;
  useEffect(() => {
    setLastPreviewSeed(null);
    setRecentAsset(null);
    if (!preferencesKey) return;
    try {
      const saved = JSON.parse(localStorage.getItem(preferencesKey) ?? 'null');
      setRecentAsset(saved?.recentAsset && (saved.recentAsset.market === 'Spot' || saved.recentAsset.market === 'Futures') &&
        typeof saved.recentAsset.symbol === 'string' && /^[A-Z0-9]{3,24}$/.test(saved.recentAsset.symbol) ? saved.recentAsset : null);
      if (!saved) return;
      if (!new URLSearchParams(location.search).has('market') && (saved.market === 'Spot' || saved.market === 'Futures')) setMarket(saved.market);
      if (typeof saved.slippage === 'string' && validSlippagePct(saved.slippage)) setSlippage(saved.slippage);
      if (Array.isArray(saved.shares) && saved.shares.length >= 1 && saved.shares.length <= 12 &&
          saved.shares.every((value: unknown) => typeof value === 'string' && /^\d{1,3}(?:\.\d{1,6})?$/.test(value) && Number(value) <= 100) &&
          Math.abs(saved.shares.reduce((sum: number, val: string) => sum + Number(val), 0) - 100) < .001) {
        setTargets(saved.shares.map((percent: string) => ({ price: '', percent })));
      }
    } catch { /* Storage not available: show the explicit defaults. */ }
  }, [preferencesKey]);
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
    onSuccess: (result, input) => {
      const requestedInput = JSON.stringify(input);
      if (previewRequestedAt.current !== currentInput.current.revision || requestedInput !== currentInput.current.key) {
        setReviewInvalidated(true);
        return;
      }
      setPreview(result); setReviewInput(requestedInput); setReviewInvalidated(false);
      const resultMarket = input.market === "Spot" ? "Spot" : "Futures";
      const nextRecent: {market:AnalystMarket;symbol:string} = {market:resultMarket,symbol:input.asset};
      setRecentAsset(nextRecent);
      setLastPreviewSeed({market:resultMarket,seed:{asset:input.asset,side:input.side,orderType:input.orderType,
        entry:input.orderType === "MARKET" ? "" : String(input.entry),stop:String(input.stopLoss),targets:targets.map(target=>({...target}))}});
      if (preferencesKey) try { localStorage.setItem(preferencesKey, JSON.stringify({market: input.market,
        slippage: input.marketSlippagePct ?? slippage, shares: targets.map(x => x.percent.trim()), channelIds: input.channelIds, recentAsset:nextRecent})); } catch { /* optional */ }
    },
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
    onSettled: () => {
      busy.current = false;
      if (confirmRequestedAt.current !== currentInput.current.revision) setPendingConfirm(null);
    },
  });
  const confirmedPublicRef = success?.public_ref;
  const publicationStatus = trpc.capitalguard.analyst.recommendationPublication.useQuery(
    { publicRef: confirmedPublicRef ?? "pending" },
    {
      enabled: Boolean(confirmedPublicRef),
      refetchInterval: query => {
        const status = query.state.data;
        if (!status || status.public_ref !== confirmedPublicRef) return false;
        // Core's aggregate FAILED can coexist with another channel still in progress.
        return status.publication.channels.some(({ state }) =>
          state === "QUEUED" || state === "PUBLISHING" || state === "RETRYING") ? 5_000 : false;
      },
    },
  );

  const channelList = channels.isError ? undefined : channels.data;
  const availableChannels = channelList ?? [];
  const hasUnavailableSelectedChannels = channelList !== undefined &&
    selectedChannelIds.some(id => !channelList.some(channel => channel.id === id));
  const channelListPending = channels.isLoading || (!channelList && channels.isFetching);
  // Suggestions are a shortcut, not a replacement for the draft or a venue check.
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
  const publicationResponse = publicationStatus.data;
  const publicationMismatch = Boolean(publicationResponse && publicationResponse.public_ref !== confirmedPublicRef);
  const publication = publicationMismatch ? undefined : publicationResponse?.publication;
  const publicationState = publication?.state;
  const publicationTone = publicationState ? publicationCopy[publicationState] : null;

  useEffect(() => { if (!tradeFlow.allowedSides.includes(side)) setSide("LONG"); }, [side, tradeFlow.allowedSides]);
  useEffect(() => {
    if (preferencesKey && channelList && !channelsInitialized.current) {
      channelsInitialized.current = true;
      const available = channelList.map(channel => channel.id);
      let ids: number[] = [];
      try {
        const saved = JSON.parse(localStorage.getItem(preferencesKey) ?? 'null');
        if (Array.isArray(saved?.channelIds) && saved.channelIds.every((id: unknown) => typeof id === 'number' && available.includes(id))) ids = saved.channelIds;
      } catch { /* Optional device-local preferences. */ }
      setSelectedChannelIds(ids);
    }
  }, [channelList, preferencesKey]);

  const updateTarget = (index: number, key: keyof Target, value: string) => setTargets(items => items.map((item, itemIndex) => itemIndex === index ? { ...item, [key]: value } : item));
  const slippageValid = validSlippagePct(slippage.trim());
  const liveExact = priceView?.timed ? priceView.exact : null;
  const estimate = indicativeSlippageBand(liveExact ?? null, slippage.trim());
  const stopValue = normalizeFinancialNumber(stopLoss);
  const reference = isMarket ? Number(side === 'LONG' ? estimate?.min : estimate?.max) : normalizeFinancialNumber(entry);
  const stopInvalid = stopLoss !== '' && (!Number.isFinite(stopValue) || stopValue <= 0 || (Number.isFinite(reference) &&
    (side === 'LONG' ? stopValue >= reference : stopValue <= reference)));
  const targetReference = isMarket ? Number(side === 'LONG' ? estimate?.max : estimate?.min) : normalizeFinancialNumber(entry);
  const targetError = (index: number) => {
    const value = parsedTargets[index];
    if (targets[index].price && (!Number.isFinite(value.price) || value.price <= 0 ||
        (Number.isFinite(targetReference) && (side === 'LONG' ? value.price <= targetReference : value.price >= targetReference))))
      return `هدف ${index + 1}: أدخل سعراً موجباً ${side === 'LONG' ? 'فوق' : 'تحت'} ${isMarket ? 'نطاق الانزلاق' : 'الدخول'}.`;
    if (targets[index].percent && (!Number.isFinite(value.percent) || value.percent < 0 || value.percent > 100))
      return `حصة هدف ${index + 1}: أدخل نسبة من 0 إلى 100%.`;
    return null;
  };
  const payload = () => ({ ...(isMarket ? {marketSlippagePct:slippage.trim()} : {}), asset: symbol, side, market, orderType, entry: isMarket ? 0 : normalizeFinancialNumber(entry), stopLoss: normalizeFinancialNumber(stopLoss), targetsRaw: parsedTargets.map(target => `${target.price}@${target.percent}`).join(" "), notes, ...(market === "Futures" && leverage.trim() ? { leverage: leverage.trim() } : {}), channelIds: selectedChannelIds });
  const entryIsValid = isMarket ? Boolean(liveExact) && slippageValid : (Number.isFinite(normalizeFinancialNumber(entry)) && normalizeFinancialNumber(entry) > 0);
  const canPreview = symbol.length >= 3 && entryIsValid && !stopInvalid && Number.isFinite(stopValue) && stopValue > 0 && !targets.some((_, i) => targetError(i)) && parsedTargets.length > 0 && parsedTargets.every(target => target.price > 0 && target.percent >= 0 && Number.isFinite(target.price) && Number.isFinite(target.percent)) && Math.abs(targetTotal - 100) < 0.001;

  const inputKey = JSON.stringify(payload());
  useLayoutEffect(() => {
    if (currentInput.current.key === inputKey) return;
    currentInput.current = { key: inputKey, revision: currentInput.current.revision + 1 };
    if (preview) {
      setPreview(null);
      setReviewInput("");
      setReviewInvalidated(true);
    }
    // Once sent, an attempt must be recovered by reference, not resubmitted with a
    // discarded review. An in-flight request still gets its original response.
    if (pendingConfirm && !busy.current) setPendingConfirm(null);
  }, [inputKey, preview, pendingConfirm]);
  const alreadySaved = Boolean(success) && savedInput === inputKey;
  const noPublicationChannel = selectedChannelIds.length === 0;
  const matchingPreview = Boolean(preview?.preview_token) && reviewInput === inputKey;
  useEffect(() => {
    if (!matchingPreview || !reviewHeading.current) return;
    reviewHeading.current.focus({ preventScroll: true });
    reviewHeading.current.scrollIntoView?.({ block: "start" });
  }, [matchingPreview, preview]);
  const marketReviewProblem = isMarket && preview ? signedMarketReviewProblem(preview, payload(), Date.now()) : null;
  const fixedReviewExpiry = Date.parse(preview?.preview_expires_at ?? "");
  const fixedReviewExpired = !isMarket && !(fixedReviewExpiry > Date.now());
  const pendingReviewExpiry = Date.parse(preview?.market_review_expires_at ?? preview?.preview_expires_at ?? "");
  const pendingReviewUnavailable = Boolean(pendingConfirm && (!matchingPreview || !(pendingReviewExpiry > Date.now())));
  const marketReviewExpiry = Date.parse(preview?.market_review_expires_at ?? '');
  const liveOutside = Boolean(isMarket && preview && liveExact && !priceInsideSlippageBand(liveExact, preview.market_entry_band));
  const delta = preview?.order_type === "MARKET" ? exactMarketPriceDelta(preview.entry, liveExact ?? null) : null;


  return <DashboardLayout><main dir="rtl" className={isMarket
    ? "mx-auto max-w-5xl space-y-6 max-md:space-y-1.5 max-md:pb-[calc(5rem+max(var(--tma-safe-bottom,0px),env(safe-area-inset-bottom,0px)))]"
    : "mx-auto max-w-5xl space-y-6 max-md:pb-[calc(5rem+max(var(--tma-safe-bottom,0px),env(safe-area-inset-bottom,0px)))]"}><header><p className="text-xs font-semibold uppercase tracking-[.2em] text-cyan-300">مساحة عمل المحلل · إنشاء موجّه</p><h1 className={isMarket ? "mt-2 text-3xl font-semibold max-md:mt-1 max-md:text-xl" : "mt-2 text-3xl font-semibold"}>إنشاء توصية بخطوات واضحة</h1><p className={isMarket ? "mt-2 max-w-2xl text-sm leading-6 text-muted-foreground max-md:mt-1 max-md:text-xs max-md:leading-4" : "mt-2 max-w-2xl text-sm leading-6 text-muted-foreground"}>اتبع التسلسل من السوق إلى الأمر؛ Core هو مصدر السعر والتحقق والنشر.</p></header>
    <details className={`rounded-3xl border border-violet-300/15 bg-violet-300/[.04] p-5 ${isMarket ? "max-md:px-3 max-md:py-1.5" : ""}`}>
      <summary className="cursor-pointer font-semibold text-violet-100">{analystDashboardCopy.heading}</summary>
      {dashboard.isLoading || (!health && dashboard.isFetching) ?
        <WorkspaceReadState state="loading" className="mt-3" message="جارٍ تحميل أداء سجل توصياتك…" /> : !health ?
        <WorkspaceReadState state="failure" className="mt-3" message="تعذّر تحميل أداء سجل توصياتك. يمكنك متابعة إنشاء التوصية."
          onRetry={dashboard.fetchStatus === "idle" ? () => { void dashboard.refetch({ cancelRefetch: false }); } : undefined} /> : <>
        {health.sample_size === 0 ? <WorkspaceReadState state="empty" className="mt-3" message="لا نتائج أداء مقاسة. عدد التوصيات المغلقة ذات النتيجة المقاسة: 0." /> : <>
          <div className="mt-3 flex flex-wrap items-center justify-between gap-3">
            {health.eligible_for_ranking ? <span className="rounded-full bg-emerald-300/10 px-3 py-1 text-xs text-emerald-200">مؤهل للترتيب</span> : <span className="rounded-full bg-amber-300/10 px-3 py-1 text-xs text-amber-200">عينة غير كافية</span>}
          </div>
          <AnalystHealthSummary report={health.signal_health} />
          <div className="mt-4 grid grid-cols-2 gap-3 sm:grid-cols-3 lg:grid-cols-5">
            <HealthMetric label="التوصيات المغلقة المقاسة" value={String(health.sample_size)}/>
            <HealthMetric label="نسبة التوصيات الرابحة" value={`${health.win_rate_pct.toFixed(1)}%`} detail={closedSample}/>
            <HealthMetric label="مجموع نسب العائد السعري" value={`${health.total_pnl_pct.toFixed(2)}%`} detail={`${closedSample} · مجموع عوائد السعر، لا عائد رأس المال.`}/>
            <HealthMetric label="معامل الربح" value={health.profit_factor_infinite ? "∞" : health.profit_factor?.toFixed(2) ?? "غير متاح"}/>
            <HealthMetric label="أقصى تراجع تراكمي" value={`${health.max_drawdown_pct.toFixed(2)}%`} detail={`${closedSample} · محسوب من مجموع عوائد السعر، لا من رأس المال.`}/>
          </div>
        </>}
        <p className="mt-4 text-xs font-semibold text-muted-foreground">مؤشرات خارج عينة الأداء المقاسة</p>
        <div className="mt-2 grid grid-cols-2 gap-3">
          <HealthMetric label="مجموع نسب المسافة إلى الوقف للتوصيات المفعّلة" value={stopExposure ?? "غير متاح"} detail={stopExposure ? "كل مسافة نسبة إلى سعر الدخول الفعلي لتوصيتها؛ ليست نسبة من رأس المال." : "لا عدد موثّق للتوصيات المفعّلة ذات سعر دخول صالح في هذه القراءة."}/>
          <HealthMetric label="إبطال أو انعكاس قبل الدخول" value={String(health.signal_health.reversed_before_entry_count)}/>
        </div>
      </>}
    </details>
    <section className={`space-y-4 rounded-3xl border border-white/10 bg-card/70 p-5 ${isMarket ? "max-md:space-y-1.5 max-md:p-2.5" : ""}`}><div className={`grid gap-2 sm:grid-cols-2 ${isMarket ? "max-md:grid-cols-[1.65fr_1fr]" : ""}`}><Metric compact={isMarket} label="الأصل · السوق · الاتجاه · نوع الأمر" value={`${symbol} · ${marketTitle[market]} · ${sideTitle[side]} · ${orderTitle[orderType]}`}/><Metric compact={isMarket} label={priceView && !priceView.timed ? "عرض فقط، ليس بسعر سوق موثّق" : "سعر السوق الحي"} value={priceText}/></div><div className="grid grid-cols-2 gap-2 text-xs">
      <label className="flex flex-wrap items-center gap-1"><span>الاتجاه</span><select aria-label="تبديل الاتجاه" value={side} onChange={event=>setSide(event.target.value as AnalystSide)} className="min-h-9 rounded-lg border border-white/10 bg-background px-2"><option value="LONG">شراء</option>{market === "Futures" ? <option value="SHORT">بيع</option> : null}</select></label>
      <label className="flex flex-wrap items-center gap-1"><span>نوع الدخول</span><select aria-label="تبديل نوع الدخول" value={orderType} onChange={event=>setOrderType(event.target.value as AnalystOrderType)} className="min-h-9 rounded-lg border border-white/10 bg-background px-2"><option value="MARKET">بسعر السوق</option><option value="LIMIT">بسعر محدد</option><option value="STOP_MARKET">وقف بسعر السوق</option></select></label>
    </div>{recentAsset?.market === market && recentAsset.symbol !== symbol ? <Button size="sm" variant="outline" onClick={()=>setAsset(recentAsset.symbol)}>آخر أصل عاينته: <bdi>{recentAsset.symbol}</bdi></Button> : null}<details><summary className="cursor-pointer text-sm text-cyan-200">تغيير الأصل أو السوق أو الاتجاه أو نوع الأمر</summary><div className="mt-3 space-y-4"><Step title="١. السوق"><div className="grid gap-3 sm:grid-cols-2"><ChoiceCard value="Spot" selected={market === "Spot"} onSelect={setMarket} title={marketTitle.Spot} detail="شراء فقط؛ اتجاه البيع غير متاح."/><ChoiceCard value="Futures" selected={market === "Futures"} onSelect={setMarket} title={marketTitle.Futures} detail="يمكن اختيار الشراء أو البيع."/></div></Step><Step title="٢. الاتجاه"><div className="grid gap-3 sm:grid-cols-2"><ChoiceCard value="LONG" selected={side === "LONG"} onSelect={setSide} title={sideTitle.LONG} detail="الاستفادة من صعود السعر."/>{market === "Futures" ? <ChoiceCard value="SHORT" selected={side === "SHORT"} onSelect={setSide} title={sideTitle.SHORT} detail="الاستفادة من هبوط السعر."/> : null}</div></Step><Step title="٣. الأصل"><div className="grid gap-3 sm:grid-cols-[1fr_200px]"><div><Input list="asset-suggestions" value={asset} onChange={event => setAsset(event.target.value)} onBlur={() => setAsset(symbol)} placeholder="مثال BTCUSDT"/><datalist id="asset-suggestions">{assetSuggestions.map(item => <option key={item} value={item}/>)}</datalist><p className="mt-2 text-xs text-muted-foreground">{assets.isLoading ? "جارٍ تحميل اقتراحات Core…" : assets.isError ? "تعذر تحميل الاقتراحات؛ أدخل رمزاً صحيحاً يدوياً." : `اقتراحات Core للسوق ${marketTitle[market]}: ${assetSuggestions.join(" · ")}`}</p></div></div></Step><Step title="٤. نوع الأمر"><div className="grid gap-3 sm:grid-cols-3"><ChoiceCard value="MARKET" selected={orderType === "MARKET"} onSelect={setOrderType} title={orderTitle.MARKET} detail="يحتاج سعراً حديثاً بطابع وقت من المنصة."/><ChoiceCard value="LIMIT" selected={orderType === "LIMIT"} onSelect={setOrderType} title={orderTitle.LIMIT} detail="أدخل السعر المطلوب لتنفيذ الطلب."/><ChoiceCard value="STOP_MARKET" selected={orderType === "STOP_MARKET"} onSelect={setOrderType} title={orderTitle.STOP_MARKET} detail="أدخل سعر التفعيل؛ يبقى معلّقاً حتى يتحقق."/></div></Step></div></details></section>
    <section className={`grid gap-4 rounded-3xl border border-white/10 bg-card/70 p-5 md:grid-cols-2 ${isMarket ? "max-md:gap-2 max-md:p-3" : ""}`}>{isMarket ? <div className="rounded-2xl border border-dashed border-white/10 bg-white/[.02] p-4 max-md:p-2"><p className="font-medium">سعر الدخول من السوق عند التأكيد</p><label className="mt-3 block space-y-1 max-md:mt-1 max-md:grid max-md:grid-cols-[1fr_5rem] max-md:items-center max-md:gap-2 max-md:space-y-0 max-md:text-sm"><span>الانزلاق المسموح (%)</span><Input inputMode="decimal" value={slippage} onChange={event => setSlippage(event.target.value)} aria-invalid={!slippageValid}/></label>{!slippageValid ? <p role="status" className="text-xs text-rose-300">الانزلاق المسموح: أدخل نسبة بين 0.01% و1.00%، شاملة الطرفين، حتى ست منازل عشرية.</p> : null}<p className="mt-2 text-xs text-muted-foreground max-md:mt-1">نطاق قبول تقديري حسب السعر الحي: {estimate ? <><bdi>{estimate.min}</bdi> إلى <bdi>{estimate.max}</bdi></> : 'غير متاح'}. Core يثبّت النطاق عند المعاينة.</p></div> : <label className="space-y-2 text-sm"><span>{orderType === "STOP_MARKET" ? "سعر التفعيل" : "سعر الدخول"}</span><Input inputMode="decimal" value={entry} onChange={event => setEntry(event.target.value)} placeholder="مثال 77K أو ٧٧٠٠٠"/></label>}<label className="space-y-2 text-sm"><span>وقف الخسارة</span><Input inputMode="decimal" value={stopLoss} onChange={event => setStopLoss(event.target.value)} placeholder="مثال 75K أو ٧٥٠٠٠" aria-invalid={stopInvalid}/>{stopInvalid ? <span role="status" className="block text-xs text-rose-300">وقف الخسارة: أدخل سعراً موجباً {side === "LONG" ? "تحت" : "فوق"} {isMarket ? "نطاق الانزلاق" : "الدخول"}.</span> : null}</label></section>
    <section className={`rounded-3xl border border-white/10 bg-card/70 p-5 ${isMarket ? "max-md:p-3" : ""}`}><div className="flex items-center justify-between"><div><p className="text-xs font-semibold text-cyan-300">٥. إدارة الخروج</p><h2 className="mt-1 font-semibold">الأهداف ونسب الإغلاق</h2></div><Button size="sm" variant="outline" onClick={() => setTargets([...targets, { price: "", percent: "" }])}>إضافة هدف</Button></div><div className={isMarket ? "mt-4 space-y-2 max-md:mt-2" : "mt-4 space-y-2"}>{targets.map((target, index) => <div key={index} className="grid grid-cols-[1fr_110px_38px] gap-2"><Input inputMode="decimal" value={target.price} placeholder={`هدف ${index + 1}`} onChange={event => updateTarget(index, "price", event.target.value)}/><Input inputMode="decimal" value={target.percent} placeholder="نسبة %" onChange={event => updateTarget(index, "percent", event.target.value)}/><Button size="icon" variant="ghost" disabled={targets.length === 1} onClick={() => setTargets(targets.filter((_, itemIndex) => itemIndex !== index))}>×</Button>{targetError(index) ? <p role="status" className="col-span-3 text-xs text-rose-300">{targetError(index)}</p> : null}</div>)}</div><p className={Math.abs(targetTotal - 100) < 0.001 ? "mt-3 text-xs text-emerald-300" : "mt-3 text-xs text-amber-200"}>مجموع نسب الإغلاق: {Number.isFinite(targetTotal) ? targetTotal : 0}%</p></section>
    <section aria-label="اختصارات التعبئة" className="space-y-2 rounded-3xl border border-white/10 bg-card/70 p-3">
      <AnalystCreationTemplate market={market} duplicate={lastPreviewSeed?.market === market ? lastPreviewSeed.seed : null} apply={applyCreationSeed}/>
      <details className="rounded-xl border border-white/10 p-2 text-sm"><summary className="cursor-pointer text-cyan-200">الوقف والأهداف بالنسبة أو المخاطرة</summary>
        <p className="my-2 text-xs text-muted-foreground">تعبئة تقديرية لقيمة قابلة للتعديل يدوياً. لا تعيد حساب الحقول تلقائياً. يتحقق Core من القيم في المعاينة.</p>
        <div className="space-y-2"><AnalystCreationLevelInput label="نسبة الوقف (%)" reference={reference} kind="stop-percent" side={side} apply={setStopLoss}/>
        {targets.map((_,i)=><div key={i} className="space-y-1 rounded-lg border border-white/10 p-2">
          <AnalystCreationLevelInput label={`نسبة الهدف ${i+1} (%)`} reference={targetReference} kind="target-percent" side={side} apply={price=>updateTarget(i,"price",price)}/>
          <AnalystCreationLevelInput label={`مضاعف المخاطرة للهدف ${i+1}`} reference={isMarket ? NaN : targetReference} kind="target-risk" side={side} stop={stopValue} apply={price=>updateTarget(i,"price",price)}/>
        </div>)}</div>{isMarket ? <p className="mt-2 text-xs text-muted-foreground">مضاعف المخاطرة للتعبئة يتطلب دخولاً ثابتاً؛ يعرض Core نتيجة مراجعة أمر السوق.</p> : null}
      </details>
      <details className="rounded-xl border border-white/10 p-2 text-sm"><summary className="cursor-pointer text-cyan-200">حصص إغلاق جاهزة</summary>
        <p className="my-2 text-xs text-muted-foreground">اختر توزيعاً بعدد الأهداف المناسب. تبقى أسعار الأهداف الموجودة، ويمكن تعديل الحصص.</p>
        <div className="flex flex-wrap gap-2">{exitSharePresets.filter(shares=>shares.length>=targets.length).map(shares=><Button key={shares.join(":")} size="sm" variant="outline" onClick={()=>setTargets(shares.map((percent,i)=>({price:targets[i]?.price ?? "",percent})))}>{shares.join(" / ")}%</Button>)}</div>
      </details>
    </section>
    <section id="cg-publication-channels" ref={publicationChannels} className="rounded-3xl border border-white/10 bg-card/70 p-5">
      <div className="flex flex-wrap justify-between gap-3"><div><p className="text-xs font-semibold text-cyan-300">٦. النشر</p><h2 ref={publicationHeading} tabIndex={-1} className="mt-1 font-semibold">اختر القنوات</h2></div>
        <div className="flex gap-2"><Button size="sm" variant="outline" disabled={!availableChannels.length} onClick={() => setSelectedChannelIds(availableChannels.map(channel => channel.id))}>تحديد الكل</Button><Button size="sm" variant="ghost" disabled={!availableChannels.length} onClick={() => setSelectedChannelIds([])}>استبعاد الكل</Button></div>
      </div>
      {channelListPending ? <WorkspaceReadState state="loading" className="mt-3" message="جارٍ تحميل قنوات النشر…" /> : !channelList ?
        <WorkspaceReadState state="failure" className="mt-3" message="تعذر تحميل قنوات النشر. اختيارات المسودة لم تتغير." onRetry={() => { void channels.refetch({cancelRefetch:false}); }} /> : channelList.length === 0 ?
        <WorkspaceReadState state="empty" className="mt-3" message="لا توجد قنوات نشر متاحة لهذا الحساب." /> :
        <div className="mt-3 space-y-2">{channelList.map(channel => <label key={channel.id} className="flex cursor-pointer items-center justify-between rounded-2xl border border-white/8 bg-white/[.025] p-3 text-sm"><span>{channel.title}{channel.username ? <span className="mr-2 text-xs text-muted-foreground">@{channel.username}</span> : null}</span><input type="checkbox" checked={selectedChannelIds.includes(channel.id)} onChange={() => setSelectedChannelIds(current => current.includes(channel.id) ? current.filter(id => id !== channel.id) : [...current, channel.id])} className="h-4 w-4 accent-cyan-400" /></label>)}</div>}
      {hasUnavailableSelectedChannels ? <div className="mt-3 space-y-2 text-sm text-amber-200">
        <p role="status">بعض القنوات المختارة لم تعد متاحة للنشر. لم تتغير اختيارات المسودة. استبعد القنوات غير المتاحة ثم اطلب معاينة جديدة.</p>
        <Button type="button" size="sm" variant="outline" onClick={() => {
          setSelectedChannelIds(current => current.filter(id => availableChannels.some(channel => channel.id === id)));
        }}>استبعاد القنوات غير المتاحة</Button>
      </div> : null}
    </section>
    <section className="rounded-3xl border border-white/10 bg-card/70 p-5">{market === "Futures" ? <label className="mb-4 block space-y-2 text-sm"><span>الرافعة (اختيارية، عدد صحيح من 1 إلى 125)</span><Input inputMode="numeric" value={leverage} onChange={event => setLeverage(event.target.value)} placeholder="اتركها فارغة إن لم تحدد رافعة"/><span className="block text-xs text-muted-foreground">لا تُضاف رافعة تلقائية. السوق الفوري (Spot) بلا رافعة.</span></label> : null}<label className="space-y-2 text-sm"><span>ملاحظة اختيارية</span><Textarea value={notes} onChange={event => setNotes(event.target.value)} /></label><div className="mt-5 flex flex-wrap items-center gap-2 max-md:fixed max-md:inset-x-0 max-md:bottom-0 max-md:z-40 max-md:mt-0 max-md:border-t max-md:border-white/10 max-md:bg-background max-md:px-4 max-md:pt-2 max-md:pb-[calc(0.5rem+max(var(--tma-safe-bottom,0px),env(safe-area-inset-bottom,0px)))]"><Button className="max-md:min-h-11" onClick={() => {
      if (!busy.current && !pendingConfirm && !recoveryBlocked && !hasUnavailableSelectedChannels && canPreview && marketQuoteIsUsable()) {
        busy.current = true;
        previewRequestedAt.current = currentInput.current.revision;
        setPreview(null);
        setReviewInput("");
        previewMutation.mutate(payload());
      }
    }} disabled={!canPreview || recoveryBlocked || hasUnavailableSelectedChannels || Boolean(pendingConfirm) || previewMutation.isPending}>{previewMutation.isPending ? "جارٍ التحقق…" : alreadySaved ? "معاينة جديدة بالقيم نفسها" : "معاينة آمنة"}</Button>{preview && matchingPreview ? <Button size="sm" variant="outline" onClick={()=>{reviewHeading.current?.scrollIntoView?.({block:"center"});reviewHeading.current?.focus({preventScroll:true});}}>عرض مراجعة Core</Button> : null}</div>{!canPreview ? <p className="mt-3 text-xs text-amber-200">{isMarket && !priceView?.timed ? "لا تتوفر لقطة منصة مؤرّخة؛ لا يمكن طلب معاينة جديدة." : isMarket && !slippageValid ? "عدّل نسبة الانزلاق المسموح." : "أكمل الحقول المطلوبة واجعل نسب الأهداف 100% قبل المعاينة."}</p> : null}</section>
    {attemptRef && !pendingConfirm && (recoveryBlocked || recovery.data?.state === "NOT_RECORDED") ? <div role="status" className="rounded-lg border p-4 text-sm">
      {recovery.data?.state === "NOT_RECORDED" ? "لا يظهر تأكيد محفوظ لهذه المحاولة في Core." : "جارٍ التحقق من نتيجة محاولة التأكيد السابقة قبل السماح بمعاينة أخرى."}
      {recovery.isError || recovery.data?.state === "IN_PROGRESS" ? <Button variant="outline" size="sm" onClick={() => void recovery.refetch()}>تحقق من النتيجة مجدداً</Button> : null}
    </div> : null}
    {noPublicationChannel && preview && matchingPreview ? <p role="status" className="text-sm text-amber-200">لم يتم اختيار أي قنوات. اختر قناة ثم اطلب معاينة جديدة؛ لا يمكن التأكيد دون قناة.</p> : null}
    {reviewInvalidated ? <p role="status" className="text-sm text-amber-200">أُلغيت المعاينة بعد تغيير المدخلات. اطلب معاينة جديدة قبل التأكيد.</p> : null}
    {pendingReviewUnavailable && !confirmMutation.isPending ? <Button variant="outline" onClick={() => setPendingConfirm(null)}>تحقق من نتيجة التأكيد السابق</Button> : null}<ComposerError error={previewMutation.error}/>{pendingConfirm && confirmMutation.error ? <p role="status" className="text-sm text-amber-200">لم يصل رد مؤكد. أعد المحاولة بنفس التأكيد؛ لن تُرسل القيم المعدّلة.</p> : <ComposerError error={confirmMutation.error}/>}{preview && !pendingConfirm && (!matchingPreview || marketReviewProblem || fixedReviewExpired) ? <p role="status" className="text-sm text-amber-200">{!matchingPreview || marketReviewProblem === "TERMS" ? "أعد المعاينة: اختلفت الشروط أو القنوات." : "انتهت صلاحية المعاينة الموقعة؛ التأكيد معطّل."}</p> : null}{preview && matchingPreview ? <section aria-label="تفاصيل معاينة Core" className="rounded-3xl border border-cyan-300/20 bg-cyan-300/[.04] p-5 text-sm"><h2 ref={reviewHeading} tabIndex={-1} className="scroll-mt-6 font-semibold text-cyan-200">المعاينة لا تحفظ توصية</h2><p className="mt-2">{preview.asset} · {marketDisplayLabel(preview.market)} · {sideTitle[preview.side] ?? "غير متاح"} · {orderTitle[preview.order_type] ?? "غير متاح"}</p><p className="mt-2">الدخول: {preview.entry} · الوقف: {preview.stop_loss} · الرافعة: {preview.leverage_x ?? "غير محددة"}</p>{preview.order_type !== "MARKET" ? <><p>{preview.initial_lifecycle_status === "PENDING" ? "حالة البدء المتوقعة بعد التأكيد: معلّقة" : "حالة البدء المتوقعة بعد التأكيد غير متاحة."}</p><p>انتهاء المعاينة (UTC): {Number.isFinite(fixedReviewExpiry) ? <time dateTime={new Date(fixedReviewExpiry).toISOString()} dir="ltr">{new Date(fixedReviewExpiry).toISOString()}</time> : "غير متاح"}</p></> : null}{preview.order_type === "MARKET" ? <><p>سعر المعاينة الموقّع: <bdi>{preview.entry}</bdi> · <time dateTime={preview.market_review_observed_at}>{preview.market_review_observed_at}</time></p><p>سعر السوق الحي: <bdi>{liveExact ?? 'غير متاح'}</bdi> · الفرق عن المعاينة: <bdi>{delta ?? "غير متاح"}</bdi></p><p>الانزلاق المسموح: <bdi>{preview.market_slippage_pct}%</bdi> · نطاق القبول (الطرفان مشمولان): <bdi>{preview.market_entry_band?.min ?? "—"}</bdi> إلى <bdi>{preview.market_entry_band?.max ?? "—"}</bdi></p><p>العائد إلى المخاطرة عند أسوأ دخول مقبول (أقرب هدف): <bdi>{preview.worst_case_reward_risk_ratio ?? 'غير متاح'}</bdi></p><p>تنتهي المعاينة: <time dateTime={preview.market_review_expires_at}>{Number.isFinite(marketReviewExpiry) ? new Date(marketReviewExpiry).toISOString() : 'غير متاح'}</time></p><p>الحالة المتوقعة: مفعّلة فوراً بسعر السوق الموثّق وقت التأكيد، بدون تنفيذ تداول.</p>{liveOutside ? <p role="status" className="text-rose-300">السعر الحالي خارج الانزلاق المسموح. اطلب معاينة جديدة؛ لم تُنشأ توصية.</p> : null}</> : null}<ol className="mt-2 list-inside list-decimal">{preview.targets.map((row, index) => <li key={index}>{row.price} ({row.close_percent}%)</li>)}</ol><p className="mt-2">القنوات المؤهلة ({preview.publication.eligible_channel_count}): {preview.publication.channels?.map(channel => channel.title).join("، ") || "لا توجد"} <button type="button" className="text-cyan-200 underline" onClick={focusPublicationChannels}>تغيير القنوات</button></p>{preview.notes ? <p className="mt-2 whitespace-pre-wrap break-words">الملاحظة: {preview.notes}</p> : null}</section> : null}
    {preview && matchingPreview && preview.chart ? <RecommendationChart asset={preview.asset} market={preview.market} plan={preview.chart}/> : null}
    <div><Button variant="outline" disabled={pendingReviewUnavailable || (!pendingConfirm && (noPublicationChannel || hasUnavailableSelectedChannels || recoveryBlocked || !matchingPreview || (isMarket ? Boolean(marketReviewProblem) || !liveExact || liveOutside : !canPreview || fixedReviewExpired))) || confirmMutation.isPending || previewMutation.isPending} onClick={() => {
      if (busy.current || !matchingPreview || (pendingConfirm && !(pendingReviewExpiry > Date.now())) || ((noPublicationChannel || hasUnavailableSelectedChannels || recoveryBlocked) && !pendingConfirm)) return;
      const reviewed = pendingConfirm ?? (preview && matchingPreview &&
        (isMarket ? marketQuoteIsUsable() && !liveOutside && !signedMarketReviewProblem(preview, payload(), Date.now()) : canPreview && fixedReviewExpiry > Date.now())
        ? { ...payload(), previewToken: preview.preview_token, ...(isMarket ? { reviewedMarketEntry: preview.entry } : {}) } : null);
      if (!reviewed) return;
      busy.current = true;
      confirmRequestedAt.current = currentInput.current.revision;
      if (!pendingConfirm && preview) rememberAttempt(preview.attempt_ref);
      setPendingConfirm(reviewed);
      confirmMutation.mutate(reviewed);
    }}>{confirmMutation.isPending ? "جارٍ التأكيد…" : pendingConfirm ? "أعد المحاولة بنفس التأكيد" : "تأكيد وإنشاء"}</Button></div>
    {success ? <section aria-live="polite" className="rounded-3xl border border-emerald-300/20 bg-emerald-300/[.04] p-5 text-sm"><p className="font-semibold text-emerald-200">تم التأكيد: {success.public_ref}</p><p className="mt-2 text-muted-foreground">حالة الإنشاء: {success.publication.state} · تسليمات Outbox: {success.publication.queued_delivery_count}</p>{success.market_confirmation ? <p>سعر المعاينة: <bdi>{success.market_confirmation.reviewed_entry}</bdi> · سعر الدخول الفعلي المسجّل: <bdi>{success.market_confirmation.venue_price}</bdi> · الفرق: <bdi>{success.market_confirmation.delta_from_reviewed_entry}</bdi></p> : null}<PublicationPanel publication={publication} state={publicationState} tone={publicationTone} isPaused={publicationStatus.fetchStatus === "paused"} isLoading={publicationStatus.isLoading || publicationStatus.isFetching} isError={publicationStatus.isError || publicationMismatch} onRetry={() => { void publicationStatus.refetch({ cancelRefetch: false }); }}/></section> : null}
  </main></DashboardLayout>;
}

function Step({ title, children }: { title: string; children: React.ReactNode }) { return <div><p className="mb-3 text-xs font-semibold text-cyan-300">{title}</p>{children}</div>; }
function Metric({ label, value, compact }: { label: string; value: string; compact?: boolean }) { return <div className={`rounded-2xl border border-cyan-300/15 bg-cyan-300/[.04] p-3 ${compact ? "max-md:p-2" : ""}`}><p className="text-xs text-muted-foreground">{label}</p><p className={`mt-1 font-mono text-lg text-cyan-200 ${compact ? "max-md:break-words max-md:text-sm" : ""}`}>{value}</p></div>; }
function HealthMetric({ label, value, detail }: { label: string; value: string; detail?: string }) { return <div className="rounded-xl border border-white/8 bg-white/[.04] p-3"><p className="text-xs text-muted-foreground">{label}</p><p className="mt-1 font-mono text-sm text-violet-100"><bdi>{value}</bdi></p>{detail ? <p className="mt-1 text-xs text-muted-foreground">{detail}</p> : null}</div>; }
function PublicationPanel({ publication, state, tone, isPaused, isLoading, isError, onRetry }: { publication: CoreAnalystPublicationStatus["publication"] | undefined; state: PublicationState | undefined; tone: { label: string; className: string } | null; isPaused: boolean; isLoading: boolean; isError: boolean; onRetry: () => void }) {
  if (isPaused) return <p role="status" className="mt-4 text-xs text-amber-100">قراءة حالة التسليم متوقفة مؤقتاً. ستستأنف عند عودة الاتصال.</p>;
  if (isLoading) return <p role="status" className="mt-4 text-xs text-cyan-100">جارٍ جلب حالة التسليم من Outbox…</p>;
  if (isError || !state) return <div className="mt-4 rounded-2xl border border-amber-300/20 bg-amber-300/5 p-3"><p className="text-xs text-amber-100">تعذر تحديث حالة التسليم الآن. لم نعتبر النشر ناجحاً.</p><Button className="mt-2" size="sm" variant="outline" onClick={onRetry}>تحديث الحالة</Button></div>;
  return <div className="mt-4 rounded-2xl border border-white/10 bg-slate-950/30 p-4"><div className="flex items-center justify-between gap-4"><p className="font-medium">متابعة التسليم لكل قناة</p><p className={`text-xs font-semibold ${tone?.className ?? "text-muted-foreground"}`}>{tone?.label ?? state}</p></div><p className="mt-1 text-xs text-muted-foreground">تتحدث الحالة تلقائياً كل 5 ثوانٍ فقط أثناء وجود تسليم قيد التنفيذ أو إعادة محاولة.</p><div className="mt-3 space-y-2">{publication?.channels?.map(channel => { const channelTone = publicationCopy[channel.state]; const retryScheduled = channel.state === "RETRYING" && Boolean(channel.next_attempt_at); return <div key={channel.channel_id} className="flex items-center justify-between rounded-xl border border-white/8 bg-white/[.025] px-3 py-2"><div><p className="text-sm">{channel.channel_title}</p><p className="text-[11px] text-muted-foreground">محاولات: {channel.attempts}{retryScheduled ? " · إعادة محاولة مجدولة" : ""}</p></div><span className={`text-xs font-medium ${channelTone?.className ?? "text-muted-foreground"}`}>{channelTone?.label ?? channel.state}</span></div>; })}</div>{publication?.failed_count ? <p className="mt-3 text-xs text-rose-100">فشل تسليم قناة واحدة أو أكثر. تحقق من عضوية البوت وصلاحية النشر في القناة، ثم راقب حالة إعادة المحاولة؛ لا تعِد إنشاء التوصية.</p> : null}<Button className="mt-3" size="sm" variant="outline" onClick={onRetry}>تحديث الحالة</Button></div>;
}
