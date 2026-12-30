import "./analyst-creation-face.css";
import ExitScenarios from "@/components/ExitScenarios";
import { recordedDecimal, recordedPrice } from "@/lib/recommendation-chart-values";
import { RecommendationChart } from "@/components/RecommendationChart";
import { useEffect, useLayoutEffect, useRef, useState } from "react";
import { WorkspaceReadState } from "@/components/WorkspaceReadState";
import DashboardLayout from "@/components/DashboardLayout";
import { AnalystCreationTemplate, cleanPercentText, freezePendingRelativeLevel, freezeRelativeLevel, moveRelativeLevel, rebasePercentTarget, rebaseRelativeLevel, snapshotEnteredAmounts, exitSharePresets, type CreationSeed, type EnteredAmounts, type FrozenRelativeLevel } from "@/components/AnalystCreationInputs";
import { AnalystCreationReview, marketTitle, orderTitle, reviewDisplayIssues, sideTitle } from "@/components/AnalystCreationReview";
import { AnalystHealthSummary } from "@/components/AnalystHealthSummary";
import { analystDashboardCopy } from "@shared/arabic-user-copy.generated";
import { Dialog, DialogContent, DialogDescription, DialogTitle, DialogTrigger } from "@/components/ui/dialog";
import { Button } from "@/components/ui/button";
import { Input } from "@/components/ui/input";
import { Textarea } from "@/components/ui/textarea";
import { normalizeFinancialNumber, normalizeSymbol, declaredRemainderPercent, shareHundredths, shareLiteralIsStorable, canonicalDecimalLiteral, canonicalShareLiteral, compareDecimalLiterals } from "@/lib/financial-input";
import { analystConfirmRejectionReason, analystValidationMessage } from "@/lib/analyst-validation-message";
import { analystMarketQuoteRefreshDelay, analystVenueView, exactMarketPriceDelta, getAnalystTradeFlow, signedMarketReviewProblem, defaultSlippagePct, indicativeSlippageBand, priceInsideSlippageBand, validSlippagePct, type AnalystMarket, type AnalystOrderType, type AnalystSide } from "@/lib/analyst-trade-flow";
import { trpc } from "@/lib/trpc";
import type { CoreAnalystPublicationStatus, CoreAnalystRecommendationConfirmation, CoreAnalystRecommendationInput, CoreAnalystRecommendationPreview } from "../../../server/core-adapter";
type ConfirmRequest = Omit<CoreAnalystRecommendationInput, "actorTelegramId"> & { previewToken: string };

type Target = { price: string; percent: string; relative?: FrozenRelativeLevel & { kind: "percent" | "risk" } };
const draftDisplay = (value: number) => Number.isFinite(value) && value >= 0 ? Number(value.toFixed(4)).toString() : "";
const signedDistance = (value: number, basis: number, side: AnalystSide) => (value - basis) * (side === "LONG" ? 1 : -1);
const usableBasis = (basis: number) => Number.isFinite(basis) && basis > 0;
type PublicationState = CoreAnalystPublicationStatus["publication"]["state"];

const publicationCopy: Record<PublicationState, { label: string; className: string }> = {
  SAVED: { label: "محفوظة من دون قنوات", className: "text-slate-200" },
  QUEUED: { label: "بانتظار الإرسال إلى القناة", className: "text-cyan-200" },
  PUBLISHING: { label: "جارٍ التسليم", className: "text-cyan-200" },
  DELIVERED: { label: "تم التسليم", className: "text-emerald-200" },
  RETRYING: { label: "إعادة محاولة مجدولة", className: "text-amber-200" },
  FAILED: { label: "تعذر التسليم", className: "text-rose-200" },
};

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
  const [entryMode, setEntryMode] = useState<"single" | "zone" | "weighted">("single");
  const [zoneTo, setZoneTo] = useState("");
  const [entryRows, setEntryRows] = useState<Array<{ price: string; share: string }>>([{ price: "", share: "50" }, { price: "", share: "50" }]);
  const [slippage, setSlippage] = useState(defaultSlippagePct);
  const [manualStop, setManualStop] = useState("");
  const [relativeStop, setRelativeStop] = useState<FrozenRelativeLevel | null>(null);
  const [notes, setNotes] = useState("");
  const [leverage, setLeverage] = useState("");
  const [validUntil, setValidUntil] = useState("");
  const [targets, setTargets] = useState<Target[]>([{ price: "", percent: "100" }]);
  const newTargetPrice = useRef<HTMLInputElement>(null);
  const newTargetFocus = useRef<number | null>(null);
  const [healthOpen, setHealthOpen] = useState(false);
  const [recentAsset, setRecentAsset] = useState<{market:AnalystMarket;symbol:string} | null>(null);
  const [lastPreviewSeed, setLastPreviewSeed] = useState<{market:AnalystMarket;seed:CreationSeed} | null>(null);
  const applyCreationSeed = (seed: CreationSeed) => {
    setAsset(seed.asset); setSide(seed.side); setOrderType(seed.orderType); setEntry(seed.entry);
    setManualStop(seed.stop); setRelativeStop(null); setTargets(seed.targets.map(target=>({...target})));
  };
  const [preview, setPreview] = useState<CoreAnalystRecommendationPreview | null>(null);
  // Entered percents captured with the signed preview request; the review
  // card displays this snapshot, never the live draft fields.
  const [previewEntered, setPreviewEntered] = useState<EnteredAmounts | null>(null);
  const pendingPreviewEntered = useRef<EnteredAmounts | null>(null);
  const reviewHeading = useRef<HTMLHeadingElement>(null);
  const exitScenariosPanel = useRef<HTMLDetailsElement>(null);
  const focusExitScenarios = () => {
    const panel = exitScenariosPanel.current;
    if (!panel) return;
    panel.open = true;
    panel.querySelector("summary")?.focus({preventScroll:true});
    panel.scrollIntoView?.({block:"start"});
  };
  const termsHeading = useRef<HTMLHeadingElement>(null);
  const creationPanel = useRef<HTMLElement>(null);
  useEffect(() => {
    const panel = creationPanel.current;
    const viewport = window.visualViewport;
    if (!viewport || !panel) return;
    const resize = () => {
      const inset = Math.abs(viewport.scale - 1) < .01 ? Math.max(0,window.innerHeight - viewport.height - viewport.offsetTop) : 0;
      panel.style.setProperty("--cg-create-keyboard", `${inset}px`);
    };
    resize();
    viewport.addEventListener("resize",resize);
    viewport.addEventListener("scroll",resize);
    window.addEventListener("resize",resize);
    return () => {
      viewport.removeEventListener("resize",resize);
      viewport.removeEventListener("scroll",resize);
      window.removeEventListener("resize",resize);
    };
  }, []);
  const focusTerms = () => {
    termsHeading.current?.focus({ preventScroll: true });
    termsHeading.current?.scrollIntoView?.({ block: "center" });
  };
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
  const dashboard = trpc.capitalguard.analyst.dashboard.useQuery(undefined, { enabled: healthOpen, refetchInterval: 30_000, refetchOnWindowFocus: true });
  const healthRead = dashboard.isError || dashboard.fetchStatus === "paused" ? undefined : dashboard.data?.health;
  const health = healthRead && Number.isSafeInteger(healthRead.sample_size) && healthRead.sample_size >= 0 ? healthRead : undefined;
  const closedSample = health ? `عدد التوصيات المقاسة: ${health.sample_size}` : undefined;
  // The dashboard returns no activated, valid-entry count. A zero sum alone does not establish a measured exposure.
  const stopExposure = health && Number.isFinite(health.risk_exposure_pct) && health.risk_exposure_pct > 0
    ? `${health.risk_exposure_pct.toFixed(2)}%` : null;
  const assets = trpc.capitalguard.analyst.assets.useQuery({ market }, { refetchOnWindowFocus: true });
  const channels = trpc.capitalguard.analyst.publicationChannels.useQuery(undefined, { refetchOnWindowFocus: true });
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
  const { data: identity } = trpc.auth.me.useQuery(undefined, { refetchOnWindowFocus: true });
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
          saved.shares.reduce((sum: number, val: string) => sum + Number(val), 0) <= 100.001) {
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
      setPreview(result); setPreviewEntered(pendingPreviewEntered.current); setReviewInput(requestedInput); setReviewInvalidated(false);
      const resultMarket = input.market === "Spot" ? "Spot" : "Futures";
      const nextRecent: {market:AnalystMarket;symbol:string} = {market:resultMarket,symbol:input.asset};
      setRecentAsset(nextRecent);
      setLastPreviewSeed({market:resultMarket,seed:{asset:input.asset,side:input.side,orderType:input.orderType,
        entry:input.orderType === "MARKET" ? "" : String(input.entry),stop:String(input.stopLoss),targets:parsedTargets.map((target, index)=>({price:String(target.price),percent:targets[index].percent}))}});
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
      refetchOnWindowFocus: true,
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

  const slippageValid = validSlippagePct(slippage.trim());
  const liveExact = priceView?.timed ? priceView.exact : null;
  const estimate = indicativeSlippageBand(liveExact ?? null, slippage.trim());
  // Percent basis is the reference entry price itself at the moment the percent
  // is entered: the live venue price for MARKET, the typed entry for LIMIT and
  // the trigger for STOP_MARKET. The entered percent is frozen into a price
  // then; later quote snapshots never move it. Slippage band edges are
  // validation bounds only, never the percent basis.
  const referencePrice = isMarket ? Number(liveExact) : normalizeFinancialNumber(entry);
  // Zone stop percent is measured from the far edge (LONG: the lower edge,
  // SHORT: the upper edge) so a small percent can never land inside the zone.
  // entryMode survives an order-type switch (returning to LIMIT restores the
  // plan), so every zone wording must re-check LIMIT: MARKET measures from
  // the live price and STOP_MARKET from the trigger, never the far edge.
  const zoneEntryActive = orderType === "LIMIT" && entryMode === "zone";
  const zoneFarEdge = zoneEntryActive
    ? (side === "LONG" ? Math.min(normalizeFinancialNumber(entry), normalizeFinancialNumber(zoneTo))
       : Math.max(normalizeFinancialNumber(entry), normalizeFinancialNumber(zoneTo)))
    : NaN;
  const stopReferencePrice = Number.isFinite(zoneFarEdge) && zoneFarEdge > 0 ? zoneFarEdge : referencePrice;
  const bandEdge = (level: "stop" | "target") => isMarket
    ? Number(level === "stop" ? (side === "LONG" ? estimate?.min : estimate?.max) : (side === "LONG" ? estimate?.max : estimate?.min))
    : referencePrice;
  const reference = bandEdge("stop");
  const targetReference = bandEdge("target");
  const stopLoss = relativeStop ? relativeStop.price : manualStop;
  const stopValue = normalizeFinancialNumber(stopLoss);
  const targetPrice = (target: Target) => target.relative ? target.relative.price : target.price;
  const changeDirection = (next: AnalystSide) => {
    if (next === side) return;
    // Percent levels move to the new direction's side from their frozen basis;
    // R levels keep their frozen price as a plain price. Typed prices stay.
    if (relativeStop) setRelativeStop(moveRelativeLevel(relativeStop, next, "stop-percent"));
    setTargets(items => items.map(item => !item.relative ? item
      : item.relative.kind === "risk" ? {...item, price: item.relative.price, relative: undefined}
      : {...item, relative: {...moveRelativeLevel(item.relative, next, "target-percent"), kind: "percent" as const}}));
    setSide(next);
  };
  // A percent typed before any usable reference freezes once, from the first
  // usable reference; after that snapshots never move it.
  useEffect(() => {
    if (!usableBasis(referencePrice)) return;
    if (relativeStop?.raw && !relativeStop.price && usableBasis(stopReferencePrice)) {
      const frozen = freezePendingRelativeLevel(relativeStop, stopReferencePrice, side, "stop-percent");
      if (frozen !== relativeStop) setRelativeStop(frozen);
    }
    if (targets.some(t => t.relative?.raw && !t.relative.price)) {
      let changed = false;
      const next = targets.map(item => {
        if (!item.relative?.raw || item.relative.price ||
            (item.relative.kind === "risk" && !(Number.isFinite(stopValue) && stopValue > 0))) return item;
        const frozen = freezePendingRelativeLevel(item.relative, referencePrice, side,
          item.relative.kind === "percent" ? "target-percent" : "target-risk", stopValue);
        if (frozen === item.relative) return item;
        changed = true;
        return {...item, relative: {...frozen, kind: item.relative.kind}};
      });
      if (changed) setTargets(next);
    }
  }, [referencePrice, stopReferencePrice, relativeStop, targets, side, stopValue]);
  // Typed-entry orders: percent levels follow the typed entry/trigger.
  // Editing LIMIT entry 100 -> 105 moves a 10% target 110 -> 115.5 and a 5%
  // stop 95 -> 99.75. MARKET keeps its entry-time frozen basis; R levels and
  // typed prices never move on an entry edit.
  useEffect(() => {
    if (isMarket || !usableBasis(referencePrice)) return;
    if (relativeStop?.raw && usableBasis(stopReferencePrice) && relativeStop.basis !== stopReferencePrice) {
      setRelativeStop(rebaseRelativeLevel(relativeStop, stopReferencePrice, side, "stop-percent"));
    }
    if (targets.some(t => t.relative?.kind === "percent" && t.relative.basis !== referencePrice)) {
      setTargets(items => items.map(item => rebasePercentTarget(item, referencePrice, side)));
    }
  }, [isMarket, referencePrice, stopReferencePrice, relativeStop, targets, side]);
  const changeOrderType = (next: AnalystOrderType) => {
    // Switching to MARKET freezes percent levels from the live price now;
    // switching to a typed entry rebases them once that entry is present.
    if (next === "MARKET" && usableBasis(Number(liveExact))) {
      if (relativeStop?.raw) setRelativeStop(rebaseRelativeLevel(relativeStop, Number(liveExact), side, "stop-percent"));
      setTargets(items => items.map(item => rebasePercentTarget(item, Number(liveExact), side)));
    }
    setOrderType(next);
  };
  const targetAmount = (target: Target, kind: "percent" | "risk") => {
    if (target.relative?.kind === kind) return target.relative.raw;
    const basis = !isMarket && usableBasis(referencePrice) ? referencePrice
      : target.relative?.basis ?? referencePrice;
    const distance = signedDistance(normalizeFinancialNumber(targetPrice(target)), basis, side);
    const denominator = kind === "percent" ? basis / 100 : -signedDistance(stopValue, basis, side);
    return usableBasis(denominator) ? draftDisplay(distance / denominator) : "";
  };
  const stopPercentBasis = relativeStop?.basis ?? stopReferencePrice;
  const stopPercent = relativeStop?.raw ?? (usableBasis(stopPercentBasis) ? draftDisplay(-100 * signedDistance(stopValue, stopPercentBasis, side) / stopPercentBasis) : "");
  const parsedTargets = targets.map(target => ({ price: normalizeFinancialNumber(targetPrice(target)), percent: normalizeFinancialNumber(target.percent) }));
  // Exact hundredths from the literal strings: 0.01+64.04+35.95 is 100,
  // never the float 100.00000000000001 that blocked preview silently.
  const targetTotalHundredths = targets.reduce((sum, target) =>
    sum + (shareHundredths(target.percent) ?? 0), 0);
  const targetTotal = targetTotalHundredths / 100;
  const editTarget = (index: number, change: (item: Target) => Target) => setTargets(items => items.map((item, i) => i === index ? change(item) : item));
  const addTarget = () => {
    if (targets.length >= 12) return;
    newTargetFocus.current = targets.length;
    setTargets(items => [...items, { price: "", percent: "" }]);
  };
  useLayoutEffect(() => {
    if (newTargetFocus.current === null || !newTargetPrice.current) return;
    newTargetPrice.current.focus();
    newTargetFocus.current = null;
  }, [targets.length]);
  const planGeometryActive = orderType === "LIMIT" && entryMode !== "single";
  const planLegPrices = !planGeometryActive ? [] : entryMode === "zone"
    ? [canonicalDecimalLiteral(entry), canonicalDecimalLiteral(zoneTo)]
    : entryRows.map(row => canonicalDecimalLiteral(row.price));
  const planLegsExact = planLegPrices.length > 0 && planLegPrices.every((price): price is string => price !== null && price !== "0");
  const exactBeyondLegs = (value: string, direction: "stop" | "target") => {
    if (!planLegsExact) return null;
    const comparisons = planLegPrices.map(leg => compareDecimalLiterals(value, leg!));
    if (comparisons.some(cmp => cmp === null)) return null;
    // LONG stop below every leg, target above every leg; SHORT mirrored.
    const want = (side === "LONG") === (direction === "stop") ? -1 : 1;
    return comparisons.every(cmp => cmp === want);
  };
  const stopInvalid = stopLoss !== '' && (planGeometryActive && canonicalDecimalLiteral(stopLoss) !== null
    ? exactBeyondLegs(stopLoss, "stop") !== true
    : (!Number.isFinite(stopValue) || stopValue <= 0 || (Number.isFinite(reference) &&
      (side === 'LONG' ? stopValue >= reference : stopValue <= reference))));
  const targetError = (index: number) => {
    const value = parsedTargets[index];
    if ((targets[index].relative?.raw ?? targets[index].price) && (planGeometryActive && canonicalDecimalLiteral(targetPrice(targets[index])) !== null
        ? exactBeyondLegs(targetPrice(targets[index]), "target") !== true
        : (!Number.isFinite(value.price) || value.price <= 0 ||
          (Number.isFinite(targetReference) && (side === 'LONG' ? value.price <= targetReference : value.price >= targetReference)))))
      return `هدف ${index + 1}: أدخل سعراً موجباً ${side === 'LONG' ? 'فوق' : 'تحت'} ${isMarket ? 'نطاق الانزلاق' : 'الدخول'}.`;
    if (targets[index].percent && (!Number.isFinite(value.percent) || value.percent < 0 || value.percent > 100))
      return `حصة هدف ${index + 1}: أدخل نسبة من 0 إلى 100%.`;
    if (targets[index].percent && !shareLiteralIsStorable(targets[index].percent))
      return `حصة هدف ${index + 1}: الحصص تُحفظ بدقة 0.01% (خانتان عشريتان كحد أقصى)، مثل 99.95%.`;
    return null;
  };
  const planActive = orderType === "LIMIT" && entryMode !== "single";
  const entryPlan = !planActive ? undefined : entryMode === "zone"
    ? { mode: "zone" as const, price: canonicalDecimalLiteral(entry) ?? "", priceTo: canonicalDecimalLiteral(zoneTo) ?? "" }
    : { mode: "weighted" as const, rows: entryRows.map(row => ({ price: canonicalDecimalLiteral(row.price) ?? "", share: row.share.trim() ? canonicalShareLiteral(row.share) : null })) };
  const entryShareHundredths = entryRows.reduce((sum, row) => sum + (shareHundredths(row.share) ?? 0), 0);
  const planExactStop = planActive ? canonicalDecimalLiteral(stopLoss) : null;
  const planExactTargets = planActive && targets.every(target => canonicalDecimalLiteral(targetPrice(target)) !== null
    && (!target.percent.trim() || canonicalShareLiteral(target.percent) !== null))
    ? targets.map(target => target.percent.trim()
        ? `${canonicalDecimalLiteral(targetPrice(target))}@${canonicalShareLiteral(target.percent)}`
        : `${canonicalDecimalLiteral(targetPrice(target))}`).join(" ")
    : null;
  const payload = () => ({ ...(isMarket ? {marketSlippagePct:slippage.trim()} : {}), ...(entryPlan ? { entryPlan } : {}), ...(planExactStop ? { stopLossExact: planExactStop } : {}), asset: symbol, side, market, orderType, entry: isMarket ? 0 : normalizeFinancialNumber(planActive && entryMode === "weighted" ? entryRows[0]?.price ?? "" : entry), stopLoss: normalizeFinancialNumber(stopLoss), targetsRaw: planExactTargets ?? parsedTargets.map((target, i) => targets[i].percent.trim() ? `${target.price}@${targets[i].percent.trim()}` : `${target.price}`).join(" "), notes, ...(market === "Futures" && leverage.trim() ? { leverage: leverage.trim() } : {}), ...(!isMarket && validUntil ? { validUntil: new Date(validUntil).toISOString() } : {}), channelIds: selectedChannelIds });
  const entryIsValid = isMarket ? Boolean(liveExact) && slippageValid
    : planActive && entryMode === "zone"
      ? [entry, zoneTo].every(value => { const c = canonicalDecimalLiteral(value); return c !== null && c !== "0"; })
        && canonicalDecimalLiteral(entry) !== canonicalDecimalLiteral(zoneTo)
    : planActive
      ? entryRows.length >= 2 && entryRows.every(row => { const c = canonicalDecimalLiteral(row.price); const sh = canonicalShareLiteral(row.share); return c !== null && c !== "0" && sh !== null && sh !== "0"; })
        && entryShareHundredths <= 10000 && entryShareHundredths > 0 && new Set(entryRows.map(row => canonicalDecimalLiteral(row.price))).size === entryRows.length
    : (Number.isFinite(normalizeFinancialNumber(entry)) && normalizeFinancialNumber(entry) > 0);
  const canPreview = symbol.length >= 3 && entryIsValid && (!planActive || (planExactStop !== null && planExactStop !== "0" && planExactTargets !== null)) && !stopInvalid && Number.isFinite(stopValue) && stopValue > 0 && !targets.some((_, i) => targetError(i)) && parsedTargets.length > 0 && parsedTargets.every((target, i) => target.price > 0 && Number.isFinite(target.price) && (!targets[i].percent.trim() || (target.percent >= 0 && Number.isFinite(target.percent)))) && targetTotal <= 100 && (targetTotal > 0 || targets.every(target => !target.percent.trim()));

  // Name the exact missing piece instead of a generic «قيد التحقق» state:
  // the analyst must see whether the blocker is the venue quote, the
  // slippage, a field, or the publication channel selection.
  const stopInsideZone = entryMode === "zone" && planGeometryActive && stopLoss !== ""
    && planLegsExact && exactBeyondLegs(stopLoss, "stop") !== true
    && Number.isFinite(stopValue) && stopValue > 0
    && stopValue >= Math.min(...planLegPrices.map(leg => Number(leg)))
    && stopValue <= Math.max(...planLegPrices.map(leg => Number(leg)));
  const previewBlocker = isMarket && !priceView?.timed
    ? "بانتظار سعر منصة مؤرّخ وحديث"
    : isMarket && !slippageValid
      ? "عدّل نسبة الانزلاق المسموح"
      : symbol.length < 3
        ? "أدخل رمز الأصل"
        : !entryIsValid
          ? zoneEntryActive ? "أدخل حافتي منطقة مختلفتين موجبتين" : orderType === "LIMIT" && entryMode === "weighted" ? "أكمل مستويات الدخول الموزون وحصصها" : "أدخل سعر دخول موجباً"
          : stopInsideZone
            ? "وقف الخسارة داخل منطقة الدخول؛ ضعه خارج الحافة البعيدة للمنطقة"
            : stopInvalid || !(Number.isFinite(stopValue) && stopValue > 0)
              ? `أدخل وقف خسارة موجباً ${side === "LONG" ? "تحت" : "فوق"} ${zoneEntryActive ? "الحافة البعيدة للمنطقة" : "الدخول"}`
              : targets.some((_, i) => targetError(i))
                ? targets.map((_, i) => targetError(i)).find(Boolean) ?? "صحّح الأهداف"
                : targetTotal > 100
                  ? "مجموع حصص الأهداف يتجاوز 100%"
                  : !canPreview
                    ? "أكمل الحقول المطلوبة"
                    : selectedChannelIds.length === 0
                      ? "اختر قناة نشر واحدة على الأقل"
                      : hasUnavailableSelectedChannels
                        ? "قناة مختارة لم تعد متاحة للنشر؛ صحّح الاختيار"
                        : recoveryBlocked
                          ? "تحقق من نتيجة التأكيد السابق قبل معاينة جديدة"
                          : pendingConfirm
                            ? "تأكيد سابق قيد المعالجة"
                            : null;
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
  const reviewIssues = preview && matchingPreview ? reviewDisplayIssues(preview, selectedChannelIds, notes, !isMarket && validUntil ? new Date(validUntil).toISOString() : null) : [];
  const missingReviewTerms = reviewIssues.length > 0;
  const marketReviewProblem = isMarket && preview ? (missingReviewTerms ? "TERMS" : signedMarketReviewProblem(preview, payload(), Date.now())) : null;
  const fixedReviewExpiry = Date.parse(preview?.preview_expires_at ?? "");
  const fixedReviewExpired = !isMarket && !(fixedReviewExpiry > Date.now());
  const pendingReviewExpiry = Date.parse(preview?.market_review_expires_at ?? preview?.preview_expires_at ?? "");
  const pendingReviewUnavailable = Boolean(pendingConfirm && (!matchingPreview || !(pendingReviewExpiry > Date.now())));
  const liveOutside = Boolean(isMarket && preview && liveExact && !priceInsideSlippageBand(liveExact, preview.market_entry_band));
  const delta = preview?.order_type === "MARKET" ? exactMarketPriceDelta(preview.entry, liveExact ?? null) : null;



  const exitDraft = { entry: isMarket ? null : normalizeFinancialNumber(entry), stop: stopValue, targets: parsedTargets };
  const exitDraftProblem = !isMarket && !entryIsValid ? "أدخل سعر دخول أو تفعيل موجباً وصالحاً."
    : !Number.isFinite(stopValue) || stopValue <= 0 || stopInvalid ? "أدخل وقفاً موجباً في الجهة الصحيحة من الدخول، ولا تجعله يساوي الدخول."
    : targets.map((_, index) => targetError(index)).find(Boolean)
      ?? (parsedTargets.some(target => !Number.isFinite(target.price) || target.price <= 0 || !Number.isFinite(target.percent))
        ? "أكمل سعر كل هدف وحصته الصالحة."
        : targetTotal > 100.001 ? "مجموع حصص الأهداف فوق 100%؛ خفّض حصة حتى لا يتجاوز الكلي." : null);
  const exitReview = matchingPreview && !missingReviewTerms && (isMarket ? !marketReviewProblem : !fixedReviewExpired)
    ? preview?.chart : undefined;
  const exitEntryBasis = isMarket ? "الدخول في معاينة السوق، لا سعر تنفيذ"
    : orderType === "STOP_MARKET" ? "سعر التفعيل كدخول افتراضي، لا سعر تنفيذ" : "سعر الدخول المحدد";

  // Show only existing signed metrics. No aggregation or financial estimate is created by the face.
  const currentSummaryPreview = matchingPreview && !missingReviewTerms &&
    (isMarket ? liveExact && !liveOutside && !marketReviewProblem : !fixedReviewExpired) ? preview : null;
  const summaryRatio = currentSummaryPreview?.order_type === "MARKET"
    ? recordedDecimal(currentSummaryPreview.worst_case_reward_risk_ratio) : null;
  const summaryLevels = currentSummaryPreview?.chart?.levels;
  const summaryStopRow = Array.isArray(summaryLevels) ? summaryLevels.find(row=>row?.kind === "stop") : undefined;
  const summaryChartEntry = Array.isArray(summaryLevels) ? summaryLevels.find(row=>row?.kind === "entry") : undefined;
  const summaryStopDistance = recordedPrice(summaryChartEntry?.price) && recordedPrice(summaryStopRow?.price)
    ? recordedDecimal(summaryStopRow?.distance_pct) : null;

  return <DashboardLayout><main ref={creationPanel} dir="rtl" className="cg-create-face">
    <header className="cg-create-heading"><div><h1>إنشاء توصية بخطوات واضحة</h1><p>مساحة عمل المحلل · إنشاء موجّه</p></div>
    <Dialog open={healthOpen} onOpenChange={setHealthOpen} modal={false}>
      <DialogTrigger asChild><Button type="button" size="sm" variant="outline">{analystDashboardCopy.heading}</Button></DialogTrigger>
      <DialogContent dir="rtl" className="max-h-[85dvh] overflow-y-auto sm:max-w-3xl">
        <DialogTitle>{analystDashboardCopy.heading}</DialogTitle>
        <DialogDescription>صحة المحلل وأداء التوصيات، منفصلان عن مسودة الإنشاء.</DialogDescription>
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
      </DialogContent>
    </Dialog></header>
    <div className="cg-create-layout">
    <section aria-labelledby="creation-terms-heading" className="cg-create-card cg-create-asset">
      <header className="cg-create-section-title"><h2 ref={termsHeading} tabIndex={-1} id="creation-terms-heading">الأصل وMarket</h2><bdi dir="ltr" className="cg-create-status">1 / 4</bdi></header>
      <div className="cg-create-pair">
        <label><span className="cg-create-label">الأصل / الرمز</span><Input list="asset-suggestions" dir="ltr" value={asset} onChange={event => setAsset(event.target.value)} onBlur={() => setAsset(symbol)} placeholder="مثال BTCUSDT"/>
          <datalist id="asset-suggestions">{assetSuggestions.map(item => <option key={item} value={item}/>)}</datalist></label>
        <label><span className="cg-create-label">Market</span><select aria-label="تبديل السوق" value={market} onChange={event => {const next=event.target.value as AnalystMarket; if (next === "Spot") changeDirection("LONG"); setMarket(next);}}>
          <option value="Futures">Futures</option><option value="Spot">Spot</option>
        </select></label>
      </div>
      <div className="cg-create-chips" aria-label="اقتراحات الأصل">
        {assets.isLoading ? <p>جارٍ تحميل الاقتراحات…</p> : assets.isError ? <p>تعذر تحميل الاقتراحات؛ أدخل رمزاً صحيحاً يدوياً.</p> : assetSuggestions.slice(0,4).map(item=><Button key={item} type="button" className="cg-target-preset" variant="outline" onClick={()=>setAsset(item)}><bdi>{item}</bdi></Button>)}
        {recentAsset?.market === market && recentAsset.symbol !== symbol ? <Button type="button" className="cg-target-preset" variant="outline" onClick={() => setAsset(recentAsset.symbol)}>آخر أصل عاينته: <bdi>{recentAsset.symbol}</bdi></Button> : null}
      </div>
      <div className="cg-create-live"><div><p>{price.isError && !priceView ? "تعذر جلب سعر المنصة" : price.isFetching && !priceView ? "جارٍ جلب سعر المنصة…" : priceView && !priceView.timed ? "عرض فقط، ليس بسعر سوق موثّق" : "سعر السوق الحي"}</p><small>{priceView ? "المصدر: المنصة" : "لا توجد لقطة موثّقة حالياً"} {priceView ? <>· {priceView.timed ? "وقت الرصد" : "وقت الاستلام"} (UTC): <time dateTime={new Date(priceView.stamp).toISOString()} dir="ltr">{new Date(priceView.stamp).toISOString()}</time></> : null}</small></div><strong><bdi>{priceText}</bdi></strong><Button type="button" size="sm" variant="outline" disabled={price.isFetching} onClick={() => { void price.refetch({ cancelRefetch: false }); }}>{price.isFetching ? "جارٍ التحديث…" : "تحديث السعر"}</Button></div>
    </section>
    <section className="cg-create-card cg-create-entry" aria-labelledby="cg-create-entry-heading">
      <header className="cg-create-section-title"><h2 id="cg-create-entry-heading">الاتجاه والدخول</h2><bdi dir="ltr" className="cg-create-status">2 / 4</bdi></header>
      <fieldset className="cg-create-segment"><legend className="sr-only">تبديل الاتجاه</legend>
        {(["LONG","SHORT"] as const).map(option=><label key={option} className={option === "LONG" ? "cg-seg-long" : "cg-seg-short"}><input type="radio" className="sr-only" name="cg-create-side" aria-label={option} checked={side===option} disabled={option==="SHORT" && market==="Spot"} onChange={()=>changeDirection(option)}/><span><bdi>{option}</bdi></span></label>)}
      </fieldset>
      <fieldset className="cg-create-segment cg-create-segment-three"><legend className="sr-only">تبديل نوع الدخول</legend>
        {(["MARKET","LIMIT","STOP_MARKET"] as const).map(option=><label key={option}><input type="radio" className="sr-only" name="cg-create-order" aria-label={option} checked={orderType===option} onChange={()=>changeOrderType(option)}/><span><bdi>{option}</bdi></span></label>)}
      </fieldset>
      <div className="cg-create-entry-fields">
        {isMarket ? <label><span className="cg-create-label">الانزلاق المسموح (%)</span><Input inputMode="decimal" dir="ltr" value={slippage} onChange={event => setSlippage(cleanPercentText(event.target.value))} aria-invalid={!slippageValid}/></label> : <label><span className="cg-create-label">{tradeFlow.entryLabel}</span><Input inputMode="decimal" dir="ltr" value={entry} onChange={event => setEntry(event.target.value)} placeholder="مثال 77K أو ٧٧٠٠٠"/></label>}
        {isMarket ? <p className="cg-target-note">نطاق قبول تقديري حسب السعر الحي: {estimate ? <><bdi>{estimate.min}</bdi> إلى <bdi>{estimate.max}</bdi></> : 'غير متاح'}. يُثبّت النطاق عند المعاينة.</p> : <p className="cg-target-note">{orderType === "STOP_MARKET" ? "سعر التفعيل ليس سعر التنفيذ الفعلي." : "الأمر المحدد ينتظر سعر الدخول."}</p>}
        {isMarket && !slippageValid ? <p role="status" className="cg-target-error">الانزلاق المسموح: أدخل نسبة بين 0.01% و1.00%، شاملة الطرفين، حتى ست منازل عشرية.</p> : null}
      </div>
      {orderType === "LIMIT" ? <div className="cg-create-entry-plan">
        <fieldset className="cg-create-segment cg-create-segment-three"><legend className="sr-only">شكل الدخول</legend>
          {([["single", "دخول مفرد"], ["zone", "منطقة دخول"], ["weighted", "دخول موزون"]] as const).map(([mode, label]) => <label key={mode}><input type="radio" className="sr-only" name="cg-create-entry-mode" aria-label={label} checked={entryMode === mode} onChange={() => setEntryMode(mode)} /><span>{label}</span></label>)}
        </fieldset>
        {entryMode === "zone" ? <div className="cg-create-pair">
          <label><span className="cg-create-label">الحد الثاني للمنطقة</span><Input aria-label="الحد الثاني لمنطقة الدخول" inputMode="decimal" dir="ltr" value={zoneTo} onChange={event => setZoneTo(event.target.value)} placeholder="الحد الآخر" /></label>
          <p className="cg-target-note">المنطقة أمر واحد 100% عند أول حافة تُلمس، بلا تقسيم ولا متوسط. الحافة الأولى هي سعر الدخول أعلاه.</p>
        </div> : null}
        {entryMode === "weighted" ? <div>
          {entryRows.map((row, index) => <div className="cg-create-pair" key={index}>
            <label><span className="cg-create-label">سعر الدخول {index + 1}</span><Input aria-label={`سعر الدخول الموزون ${index + 1}`} inputMode="decimal" dir="ltr" value={row.price} onChange={event => setEntryRows(rows => rows.map((item, i) => i === index ? { ...item, price: event.target.value } : item))} /></label>
            <label><span className="cg-create-label">الحصة %</span><Input aria-label={`حصة الدخول الموزون ${index + 1}`} inputMode="decimal" dir="ltr" value={row.share} onChange={event => setEntryRows(rows => rows.map((item, i) => i === index ? { ...item, share: cleanPercentText(event.target.value) } : item))} /></label>
            <Button type="button" variant="ghost" aria-label={`حذف مستوى دخول ${index + 1}`} disabled={entryRows.length <= 2} onClick={() => setEntryRows(rows => rows.filter((_, i) => i !== index))}>×</Button>
          </div>)}
          <Button type="button" variant="outline" disabled={entryRows.length >= 12} onClick={() => setEntryRows(rows => [...rows, { price: "", share: "" }])}>+ مستوى دخول</Button>
          <p className="cg-target-note">حصص مذكورة بدقة 0.01% ومجموعها {entryShareHundredths / 100}% لا يتجاوز 100%{entryShareHundredths < 10000 ? `؛ الباقي ${(10000 - entryShareHundredths) / 100}% معلن غير ممول ولا يُطبَّع` : ""}. النتيجة على رأس المال المخطط مع إعلان الممول وغير الممول.</p>
        </div> : null}
      </div> : null}
    </section>
    <section className="cg-create-card cg-create-stop" aria-labelledby="cg-create-stop-heading">
      <header className="cg-create-section-title"><h2 id="cg-create-stop-heading">Stop Loss</h2><span className="cg-create-status">سعر ↔ نسبة</span></header>
      <div className="cg-create-pair"><label><span className="cg-create-label">سعر الوقف</span><Input aria-label="وقف الخسارة" dir="ltr" inputMode="decimal" value={stopLoss} onChange={event => {setManualStop(event.target.value); setRelativeStop(null);}} placeholder="مثال 75K أو ٧٥٠٠٠" aria-invalid={stopInvalid}/></label><label><span className="cg-create-label">{zoneEntryActive ? "المسافة من الحافة البعيدة %" : "المسافة من الدخول %"}</span><Input aria-label="نسبة الوقف (%)" dir="ltr" inputMode="decimal" value={stopPercent} onChange={event => {const raw=event.target.value; setRelativeStop(freezeRelativeLevel(stopReferencePrice, side, cleanPercentText(raw), "stop-percent"));}} placeholder="%"/></label></div>{stopInvalid || (relativeStop?.raw && !stopLoss) ? <span role="status" className="block text-xs text-rose-300">{stopInsideZone ? "وقف الخسارة داخل منطقة الدخول؛ ضعه خارج الحافة البعيدة للمنطقة." : <>وقف الخسارة: أدخل مستوى موجباً {side === "LONG" ? "تحت" : "فوق"} {isMarket ? "نطاق الانزلاق" : zoneEntryActive ? "الحافة البعيدة للمنطقة" : "الدخول"}، وتأكد من توافر مرجع النسبة.</>}</span> : null}
      <div className="cg-create-chips">{["0.5","1","2","3","5"].map(raw=><Button key={raw} type="button" className="cg-target-preset" variant="outline" disabled={!usableBasis(stopReferencePrice)} onClick={()=>setRelativeStop(freezeRelativeLevel(stopReferencePrice, side, raw, "stop-percent"))}><bdi>{raw}%</bdi></Button>)}</div>
      <p className="cg-target-note">عدّل السعر أو النسبة؛ الحقل الآخر يتحدّث فوراً. النسبة تحسب من {isMarket ? "السعر الحي لحظة إدخالها وتثبت سعراً؛ لا تتغير بتغير السعر قبل المعاينة" : orderType === "STOP_MARKET" ? "سعر التفعيل وتتحدث أسعارها مع تعديله" : zoneEntryActive ? "الحافة البعيدة للمنطقة وتتحدث أسعارها مع تعديل الحافتين، حتى لا يقع الوقف داخل المنطقة" : "سعر الدخول المحدد وتتحدث أسعارها مع تعديله"}.</p>
    </section>
    <section className="cg-create-card cg-create-settings" aria-labelledby="cg-create-settings-heading">
      <header className="cg-create-section-title"><h2 id="cg-create-settings-heading">إعدادات الصفقة</h2><span className="cg-create-status">حسب السوق</span></header>
      <div className="cg-create-pair">{market === "Futures" ? <label><span className="cg-create-label">Leverage · Futures فقط</span><Input inputMode="numeric" dir="ltr" value={leverage} onChange={event => setLeverage(event.target.value)} placeholder="1–125"/></label> : null}<label><span className="cg-create-label">ملاحظة اختيارية</span><Textarea rows={1} value={notes} onChange={event => setNotes(event.target.value)} /></label>{!isMarket ? <label><span className="cg-create-label">صلاحية المعلقة بتوقيت جهازك المحلي (اختياري)</span><Input type="datetime-local" dir="ltr" value={validUntil} onChange={event => setValidUntil(event.target.value)} /></label> : null}</div>
      <p className="cg-target-note">{market === "Futures" ? "Futures يدعم LONG وSHORT. لا تُضاف رافعة تلقائياً." : "Spot: LONG فقط، بلا رافعة."}{!isMarket ? " بلا موعد صلاحية تبقى المعلقة صالحة حتى يلغيها المحلل." : ""}</p>
    </section>
    <section aria-labelledby="cg-target-title" className="cg-create-card cg-create-wide cg-create-targets">
      <header className="cg-create-section-title"><h2 id="cg-target-title">Targets وتوزيع الخروج</h2><p className="cg-create-status">الحصص <bdi>{targetTotal}%</bdi></p></header>
      <div className="cg-target-toolbar"><p>السعر والنسبة متبادلان · R مضاعف المخاطرة</p><div className="cg-target-actions">{exitSharePresets.map((shares,index)=><Button key={shares.join(":")} type="button" variant="outline" className="cg-target-preset" disabled={shares.length<targets.length} onClick={()=>setTargets(items=>shares.map((percent,i)=>({...items[i],price:items[i]?.price ?? "",percent})))}>{["إغلاق كامل","تقسيم متساوٍ","إغلاق متدرج"][index]} <bdi>{shares.join("/")}%</bdi></Button>)}</div></div>
      <div role="table" aria-labelledby="cg-target-title" className="cg-target-scroll">
        <div role="row" className="cg-target-head"><span role="columnheader">#</span><span role="columnheader">سعر الهدف</span><span role="columnheader">النسبة %</span><span role="columnheader">R</span><span role="columnheader">الحصة %</span><span role="columnheader" className="sr-only">حذف</span></div>
        {targets.map((target,index) => <div key={index} role="row" className="cg-target-row">
          <span role="rowheader">{index+1}</span>
          <span role="cell"><Input ref={newTargetFocus.current === index ? newTargetPrice : undefined} aria-label={`سعر الهدف ${index+1}`} dir="ltr" inputMode="decimal" value={targetPrice(target)} placeholder={`هدف ${index+1}`} aria-invalid={Boolean(targetError(index))} onChange={event => {const raw=event.target.value;editTarget(index,item=>({...item,price:raw,relative:undefined}));}}/></span>
          {(["percent", "risk"] as const).map(kind=><span role="cell" key={kind}><Input aria-label={kind === "percent" ? `نسبة الهدف ${index+1}` : `مضاعف المخاطرة للهدف ${index+1}`} dir="ltr" inputMode="decimal" placeholder={kind === "percent" ? '%' : 'R'} value={targetAmount(target,kind)} onChange={event => {const raw=event.target.value;editTarget(index,item=>({...item,relative:{...freezeRelativeLevel(referencePrice, side, cleanPercentText(raw), kind === "percent" ? "target-percent" : "target-risk", stopValue),kind}}));}}/></span>)}
          <span role="cell"><Input aria-label={`حصة الهدف ${index+1}`} dir="ltr" inputMode="decimal" value={target.percent} placeholder="نسبة %" onChange={event=>{const percent=event.target.value;editTarget(index,item=>({...item,percent:cleanPercentText(percent)}));}}/></span>
          <span role="cell"><Button type="button" size="icon" variant="ghost" className="cg-target-delete" aria-label={`حذف هدف ${index+1}`} disabled={targets.length === 1} onClick={()=>setTargets(items=>items.filter((_,i)=>i!==index))}>×</Button></span>
        </div>)}
      </div>
      <Button aria-label="إضافة هدف" type="button" variant="outline" className="cg-target-add" onClick={addTarget} disabled={targets.length >= 12}>+ هدف</Button>
      <p className="cg-target-note">النسبة تحسب من {isMarket ? "السعر الحي لحظة إدخالها وتثبت سعراً؛ لا تتغير بتغير السعر قبل المعاينة" : orderType === "STOP_MARKET" ? "سعر التفعيل وتتحدث أسعارها مع تعديله" : "سعر الدخول المحدد وتتحدث أسعارها مع تعديله"}. تغيير الاتجاه يحافظ على الأسعار وينقل النسب فقط. R تقدير للمسودة؛ تُتحقق الأسعار في المعاينة.</p>
      {targets.some((_,i)=>targetError(i)) ? <p role="status" className="cg-target-error">{targets.map((_,i)=>targetError(i)).filter(Boolean).join(" · ")}</p> : null}
    </section>
    <section className="cg-create-card cg-create-wide cg-create-summary-card" aria-labelledby="cg-create-summary-heading">
      <header className="cg-create-section-title"><h2 id="cg-create-summary-heading">ملخص مباشر</h2><span className="cg-create-status">{previewBlocker ?? "جاهز للمعاينة"}</span></header>
      <dl className="cg-create-summary">{[
        ["حصص الأهداف", `${targetTotal}%`],
        ["البقية المعلنة", targets.some(target => !target.percent.trim()) ? "حصة غير مذكورة؛ تُغلق البقية عند الهدف الأخير" : targets.some(target => !shareLiteralIsStorable(target.percent)) ? "حصة أدق من دقة الحفظ 0.01%؛ عدّلها قبل المعاينة، فلا وعد ببقية مفتوحة" : (declaredRemainderPercent(targets.map(target => target.percent)) ?? 0) > 0 ? `${declaredRemainderPercent(targets.map(target => target.percent))}% تبقى مفتوحة بعد الأهداف` : "لا بقية؛ الحصص كاملة"],
        ...(summaryRatio === null ? [] : [["العائد / المخاطرة", `${summaryRatio}R`]]),
        ...(summaryStopDistance === null ? [] : [["المسافة إلى الوقف", `${summaryStopDistance}%`]]),
      ].map(([label,value])=><div key={label}><dt>{label}</dt><dd><bdi>{value}</bdi></dd></div>)}</dl>
      <p className="cg-target-note">حصص دون 100% تنشر كما هي ببقيتها المعلنة، بلا إكمال ولا تطبيع. نسبة العائد إلى المخاطرة، إن وردت، من المعاينة المطابقة والسارية عند أسوأ دخول مقبول ولأقرب هدف.</p>
    <section id="cg-publication-channels" ref={publicationChannels} className="cg-create-channels">
      <div className="flex flex-wrap justify-between gap-3"><div><p className="text-xs font-semibold text-cyan-300">قنوات النشر</p><h2 ref={publicationHeading} tabIndex={-1} className="mt-1 font-semibold">اختر القنوات</h2></div>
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

    </section>
    </div>
    <nav aria-label="أدوات جانبية" className="cg-create-tools flex flex-wrap gap-2">
      <Button asChild variant="outline" className="min-h-11"><a href="/risk-studio">حاسبة المخاطر</a></Button>
      <Button asChild variant="outline" className="min-h-11"><a href="/portfolio#reports">أداء سجل توصياتي</a></Button>
      <details aria-label="سيناريوهات الخروج" className="min-w-0">
        <summary className="inline-flex min-h-11 cursor-pointer items-center rounded-md border border-white/15 px-4 text-sm text-cyan-200">سيناريوهات الخروج</summary>
        <ExitScenarios draft={exitDraft} draftProblem={exitDraftProblem}
          draftKey={JSON.stringify([symbol, market, side, orderType, entry, stopLoss, targets, slippage])}
          review={exitReview} entryBasis={exitEntryBasis} panelRef={exitScenariosPanel}/>
      </details>
      <details aria-label="اختصارات التعبئة" className="min-w-0">
        <summary className="inline-flex min-h-11 cursor-pointer items-center rounded-md border border-white/15 px-4 text-sm text-cyan-200">لصق قالب أو تكرار آخر معاينة</summary>
        <AnalystCreationTemplate market={market} duplicate={lastPreviewSeed?.market === market ? lastPreviewSeed.seed : null} apply={applyCreationSeed}/>
      </details>
    </nav>
    <aside aria-label="ملخص الإنشاء" className="cg-create-bar"><div className="cg-create-bar-inner">
      <div className="min-w-0 text-xs leading-4"><p className="truncate font-semibold" title={`${symbol} · ${marketTitle[market]} · ${sideTitle[side]} · ${orderTitle[orderType]}`}><bdi>{symbol}</bdi> · {marketTitle[market]} · {sideTitle[side]} · {orderTitle[orderType]}</p><p className="text-muted-foreground">الأهداف: {parsedTargets.filter(item=>item.price>0).length}/{targets.length} · القنوات: {selectedChannelIds.length}</p></div>
      <Button className="cg-create-cta" onClick={() => {
      if (!busy.current && !pendingConfirm && !recoveryBlocked && !hasUnavailableSelectedChannels && canPreview && marketQuoteIsUsable()) {
        busy.current = true;
        // Percent/R levels were frozen into prices when entered and keep the
        // amount as typed, so preview neither moves them nor rewrites them.
        previewRequestedAt.current = currentInput.current.revision;
        pendingPreviewEntered.current = snapshotEnteredAmounts(relativeStop, targets);
        setPreview(null);
        setReviewInput("");
        previewMutation.mutate(payload());
      }
    }} disabled={!canPreview || recoveryBlocked || hasUnavailableSelectedChannels || Boolean(pendingConfirm) || previewMutation.isPending}>{previewMutation.isPending ? "جارٍ التحقق…" : alreadySaved ? "معاينة جديدة بالقيم نفسها" : "معاينة آمنة"}</Button></div></aside>
    <section className="min-h-8" aria-label="متطلبات المعاينة">{previewBlocker ? <p className="mt-3 text-xs text-amber-200">{previewBlocker === "بانتظار سعر منصة مؤرّخ وحديث" ? "لا تتوفر لقطة منصة مؤرّخة وحديثة؛ لا يمكن طلب معاينة MARKET حتى تصل. حدّث السعر أو انتظر اللقطة التالية." : previewBlocker === "اختر قناة نشر واحدة على الأقل" ? "اختر قناة نشر واحدة على الأقل قبل المعاينة؛ لا تُنشأ توصية بلا قناة." : `${previewBlocker} قبل المعاينة. حصص الأهداف دون 100% تنشر ببقيتها المعلنة.`}</p> : null}</section>
    {attemptRef && !pendingConfirm && (recoveryBlocked || recovery.data?.state === "NOT_RECORDED") ? <div role="status" className="rounded-lg border p-4 text-sm">
      {recovery.data?.state === "NOT_RECORDED" ? "لا يظهر تأكيد محفوظ لهذه المحاولة في سجلك." : "جارٍ التحقق من نتيجة محاولة التأكيد السابقة قبل السماح بمعاينة أخرى."}
      {recovery.isError || recovery.data?.state === "IN_PROGRESS" ? <Button variant="outline" size="sm" onClick={() => void recovery.refetch()}>تحقق من النتيجة مجدداً</Button> : null}
    </div> : null}
    {reviewInvalidated ? <p role="status" className="text-sm text-amber-200">أُلغيت المعاينة بعد تغيير المدخلات. اطلب معاينة جديدة قبل التأكيد.</p> : null}
    <ComposerError error={previewMutation.error}/>
    {!matchingPreview ? <ComposerError error={confirmMutation.error}/> : null}
    <section aria-label={matchingPreview ? "تفاصيل المعاينة" : undefined}
      className={matchingPreview ? "space-y-3 rounded-2xl border border-cyan-300/25 bg-cyan-300/[.04] p-3 text-sm sm:p-5" : undefined}>
      {preview && matchingPreview ? <>
        <AnalystCreationReview preview={preview} headingRef={reviewHeading} liveExact={liveExact} delta={delta} enteredStopPercent={previewEntered?.stopPercent ?? null} enteredTargets={previewEntered?.targets}
          onEditTerms={focusTerms} onEditChannels={focusPublicationChannels}/>
        <Button type="button" size="sm" variant="outline" onClick={focusExitScenarios}>عرض سيناريوهات الخروج</Button>
        {pendingReviewUnavailable && !confirmMutation.isPending ? <Button variant="outline" onClick={() => setPendingConfirm(null)}>تحقق من نتيجة التأكيد السابق</Button> : null}
        {pendingConfirm && confirmMutation.error ? <p role="status" className="text-sm text-amber-200">لم يصل رد مؤكد. أعد المحاولة بنفس التأكيد؛ لن تُرسل القيم المعدّلة.</p> : <ComposerError error={confirmMutation.error}/>}
        {noPublicationChannel || hasUnavailableSelectedChannels || missingReviewTerms || marketReviewProblem || fixedReviewExpired ||
          (isMarket && (!liveExact || liveOutside)) || pendingReviewUnavailable || recoveryBlocked ?
          <div role="status" className="space-y-1 rounded-lg border border-amber-300/30 bg-amber-300/[.08] p-3 text-amber-100">
            {noPublicationChannel ? <p>رفض النشر: لم يتم اختيار أي قنوات. اختر قناة واطلب معاينة جديدة؛ لا يمكن التأكيد دون قناة.</p> : null}
            {hasUnavailableSelectedChannels ? <p>قناة مختارة لم تعد متاحة للنشر. صحّح الاختيار واطلب معاينة جديدة.</p> : null}
            {missingReviewTerms ? <p>المعاينة ناقصة أو لا تطابق المدخلات ({reviewIssues.join("، ")}). اطلب معاينة جديدة؛ التأكيد معطّل.</p> : null}
            {!missingReviewTerms && marketReviewProblem === "TERMS" ? <p>أعد المعاينة: اختلفت الشروط أو القنوات.</p> : null}
            {marketReviewProblem === "EXPIRED" || fixedReviewExpired || pendingReviewUnavailable ? <p>انتهت صلاحية المعاينة الموقعة؛ التأكيد معطّل.</p> : null}
            {isMarket && !liveExact ? <p>سعر السوق الحي الموثّق غير متاح؛ التأكيد معطّل.</p> : null}
            {liveOutside && !missingReviewTerms ? <p>السعر الحالي خارج الانزلاق المسموح. اطلب معاينة جديدة؛ لم تُنشأ توصية.</p> : null}
            {recoveryBlocked && !pendingConfirm ? <p>تحقق من نتيجة التأكيد السابق قبل إرسال تأكيد آخر.</p> : null}
          </div> : null}
        <p className="text-xs text-muted-foreground">التأكيد ينشئ التوصية ويرسل طلب النشر إلى القنوات المختارة. لا يعني أن القنوات استلمتها بعد.</p>
      </> : null}
      {!matchingPreview && pendingReviewUnavailable && !confirmMutation.isPending ? <Button variant="outline" onClick={() => setPendingConfirm(null)}>تحقق من نتيجة التأكيد السابق</Button> : null}
      {!matchingPreview && noPublicationChannel ? <p role="status" className="mb-2 text-sm text-amber-200">رفض النشر: اختر قناة واحدة على الأقل ثم اطلب معاينة.</p> : null}
      <Button className="min-h-11 w-full sm:w-auto" variant={matchingPreview ? "default" : "outline"} disabled={pendingReviewUnavailable || (!pendingConfirm && (noPublicationChannel || missingReviewTerms || hasUnavailableSelectedChannels || recoveryBlocked || !matchingPreview || (isMarket ? Boolean(marketReviewProblem) || !liveExact || liveOutside : !canPreview || fixedReviewExpired))) || confirmMutation.isPending || previewMutation.isPending} onClick={() => {
        if (busy.current || !matchingPreview || (pendingConfirm && !(pendingReviewExpiry > Date.now())) || ((noPublicationChannel || missingReviewTerms || hasUnavailableSelectedChannels || recoveryBlocked) && !pendingConfirm)) return;
        const reviewed = pendingConfirm ?? (preview && matchingPreview &&
          (isMarket ? marketQuoteIsUsable() && !liveOutside && !signedMarketReviewProblem(preview, payload(), Date.now()) : canPreview && fixedReviewExpiry > Date.now())
          ? { ...payload(), previewToken: preview.preview_token, ...(isMarket ? { reviewedMarketEntry: preview.entry } : {}) } : null);
        if (!reviewed) return;
        busy.current = true;
        confirmRequestedAt.current = currentInput.current.revision;
        if (!pendingConfirm && preview) rememberAttempt(preview.attempt_ref);
        setPendingConfirm(reviewed);
        confirmMutation.mutate(reviewed);
      }}>{confirmMutation.isPending ? "جارٍ التأكيد…" : pendingConfirm ? "أعد المحاولة بنفس التأكيد" : "تأكيد وإنشاء"}</Button>
    </section>
    {success ? <section aria-live="polite" className="rounded-3xl border border-emerald-300/20 bg-emerald-300/[.04] p-5 text-sm"><p className="font-semibold text-emerald-200">تم التأكيد: {success.public_ref}</p><p className="mt-2 text-muted-foreground">أُنشئت التوصية وطلب نشرها في {success.publication.queued_delivery_count} قناة. حالة كل قناة أسفل، وسجلها الكامل في <a className="text-cyan-200 underline underline-offset-2" href={`/record/${encodeURIComponent(success.public_ref)}?layer=analyst`}>سجل التوصية</a>.</p>{success.market_confirmation ? <p>سعر المعاينة: <bdi>{success.market_confirmation.reviewed_entry}</bdi> · سعر الدخول الفعلي المسجّل: <bdi>{success.market_confirmation.venue_price}</bdi> · الفرق: <bdi>{success.market_confirmation.delta_from_reviewed_entry}</bdi></p> : null}<PublicationPanel publication={publication} state={publicationState} tone={publicationTone} isPaused={publicationStatus.fetchStatus === "paused"} isLoading={publicationStatus.isLoading || publicationStatus.isFetching} isError={publicationStatus.isError || publicationMismatch} onRetry={() => { void publicationStatus.refetch({ cancelRefetch: false }); }}/></section> : null}
    {preview && matchingPreview && preview.chart ? <RecommendationChart asset={preview.asset} market={preview.market} plan={preview.chart}/> : null}
  </main></DashboardLayout>;
}

function HealthMetric({ label, value, detail }: { label: string; value: string; detail?: string }) { return <div className="rounded-xl border border-white/8 bg-white/[.04] p-3"><p className="text-xs text-muted-foreground">{label}</p><p className="mt-1 font-mono text-sm text-violet-100"><bdi>{value}</bdi></p>{detail ? <p className="mt-1 text-xs text-muted-foreground">{detail}</p> : null}</div>; }
function PublicationPanel({ publication, state, tone, isPaused, isLoading, isError, onRetry }: { publication: CoreAnalystPublicationStatus["publication"] | undefined; state: PublicationState | undefined; tone: { label: string; className: string } | null; isPaused: boolean; isLoading: boolean; isError: boolean; onRetry: () => void }) {
  if (isPaused) return <p role="status" className="mt-4 text-xs text-amber-100">قراءة حالة التسليم متوقفة مؤقتاً. ستستأنف عند عودة الاتصال.</p>;
  if (isLoading) return <p role="status" className="mt-4 text-xs text-cyan-100">جارٍ جلب حالة التسليم…</p>;
  if (isError || !state) return <div className="mt-4 rounded-2xl border border-amber-300/20 bg-amber-300/5 p-3"><p className="text-xs text-amber-100">تعذر تحديث حالة التسليم الآن. لم نعتبر النشر ناجحاً.</p><Button className="mt-2" size="sm" variant="outline" onClick={onRetry}>تحديث الحالة</Button></div>;
  return <div className="mt-4 rounded-2xl border border-white/10 bg-slate-950/30 p-4"><div className="flex items-center justify-between gap-4"><p className="font-medium">متابعة التسليم لكل قناة</p><p className={`text-xs font-semibold ${tone?.className ?? "text-muted-foreground"}`}>{tone?.label ?? state}</p></div><p className="mt-1 text-xs text-muted-foreground">تتحدث الحالة تلقائياً كل 5 ثوانٍ فقط أثناء وجود تسليم قيد التنفيذ أو إعادة محاولة.</p><div className="mt-3 space-y-2">{publication?.channels?.map(channel => { const channelTone = publicationCopy[channel.state]; const retryScheduled = channel.state === "RETRYING" && Boolean(channel.next_attempt_at); return <div key={channel.channel_id} className="flex items-center justify-between rounded-xl border border-white/8 bg-white/[.025] px-3 py-2"><div><p className="text-sm">{channel.channel_title}</p><p className="text-[11px] text-muted-foreground">محاولات: {channel.attempts}{retryScheduled ? " · إعادة محاولة مجدولة" : ""}</p></div><span className={`text-xs font-medium ${channelTone?.className ?? "text-muted-foreground"}`}>{channelTone?.label ?? channel.state}</span></div>; })}</div>{publication?.failed_count ? <p className="mt-3 text-xs text-rose-100">فشل تسليم قناة واحدة أو أكثر. تحقق من عضوية البوت وصلاحية النشر في القناة، ثم راقب حالة إعادة المحاولة؛ لا تعِد إنشاء التوصية.</p> : null}<Button className="mt-3" size="sm" variant="outline" onClick={onRetry}>تحديث الحالة</Button></div>;
}
