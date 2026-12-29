import { readdirSync, readFileSync } from "node:fs";
import { join, relative } from "node:path";
import { describe, expect, it } from "vitest";

// Root-cause guard for the bounded QueryClient default in main.tsx
// (refetchOnWindowFocus: false). Every useQuery read in the client must be
// classified here, in source order per file:
//   mutable - data can change while the page is open; the read must opt in
//             to focus refetch (true or "always", directly or via a shared
//             options constant verified below).
//   polling - freshness comes from a refetchInterval (directly or via a
//             shared options constant); focus refetch is not required.
//   static  - deliberate focus opt-out; the explicit false and a named
//             reason are both required.
// Adding a read without classifying it, or a mutable read without its
// opt-in, fails this test instead of silently going stale on tab return.
type ReadKind = "mutable" | "polling" | "static";
const READS: Array<[string, string, ReadKind, string?]> = [
  ["_core/hooks/useAuth.ts", "auth.me", "mutable"],
  ["components/ChannelAuditEntry.tsx", "capitalguard.channelAudit.publicHistory", "mutable"],
  ["components/ChannelAuditEntry.tsx", "capitalguard.channelAudit.publicStatus", "mutable"],
  ["components/ChannelAuditEntry.tsx", "capitalguard.channelAudit.publicStatus", "mutable"],
  ["components/ChannelAuditEntry.tsx", "capitalguard.channelAudit.publicStatus", "polling"],
  ["components/ChannelAuditEntry.tsx", "capitalguard.channelAudit.publicStatus", "polling"],
  ["components/ChannelAuditEntry.tsx", "capitalguard.channelAudit.forwardList", "mutable"],
  ["components/ChannelAuditEntry.tsx", "capitalguard.channelAudit.forwardStatus", "mutable"],
  ["components/ClosedResultsArchive.tsx", "capitalguard.closedResultsArchive", "mutable"],
  ["components/CoreConnectionStatus.tsx", "capitalguard.core.health", "polling"],
  ["components/CoreConnectionStatus.tsx", "auth.me", "mutable"],
  ["components/LiveSignalStatus.tsx", "capitalguard.recommendations", "mutable"],
  ["components/MyAlerts.tsx", "capitalguard.myAlerts", "mutable"],
  ["components/MyChannelFollowing.tsx", "capitalguard.channelFollowing", "mutable"],
  ["components/RecommendationChart.tsx", "capitalguard.recommendationChartMarket", "static", "Deliberate market snapshot for a fixed asset/market (gcTime 0, reconnect also off); identity-checked, refetched on remount or input change, not on focus."],
  ["components/TodayBoard.tsx", "capitalguard.analystWorkspace", "mutable"],
  ["pages/Admin.tsx", "capitalguard.admin.overview", "polling"],
  ["pages/Admin.tsx", "capitalguard.admin.ownerControls", "polling"],
  ["pages/Admin.tsx", "capitalguard.admin.historicalReviewBatches", "polling"],
  ["pages/Admin.tsx", "capitalguard.admin.operationsFeed", "polling"],
  ["pages/Admin.tsx", "capitalguard.admin.r5Readiness", "polling"],
  ["pages/Admin.tsx", "capitalguard.admin.historicalTrustQuality", "polling"],
  ["pages/Admin.tsx", "capitalguard.admin.historicalTrustReadiness", "polling"],
  ["pages/Admin.tsx", "capitalguard.historicalIntakeDetail", "mutable"],
  ["pages/Admin.tsx", "capitalguard.historicalIntakeReport", "mutable"],
  ["pages/Admin.tsx", "capitalguard.admin.previewHistoricalBatchReview", "mutable"],
  ["pages/AnalystDossier.tsx", "capitalguard.analystDossier", "mutable"],
  ["pages/AnalystDossier.tsx", "capitalguard.analystProof", "mutable"],
  ["pages/AnalystWorkspace.tsx", "capitalguard.analyst.dashboard", "mutable"],
  ["pages/AnalystWorkspace.tsx", "capitalguard.analyst.assets", "mutable"],
  ["pages/AnalystWorkspace.tsx", "capitalguard.analyst.publicationChannels", "mutable"],
  ["pages/AnalystWorkspace.tsx", "capitalguard.core.price", "polling"],
  ["pages/AnalystWorkspace.tsx", "auth.me", "mutable"],
  ["pages/AnalystWorkspace.tsx", "capitalguard.analyst.recommendationAttempt", "static", "Creation-recovery state read gated by pendingConfirm; a focus refetch would toggle the recovery block via isFetching mid-flow."],
  ["pages/AnalystWorkspace.tsx", "capitalguard.analyst.recommendationPublication", "mutable"],
  ["pages/Analysts.tsx", "capitalguard.discoverAnalysts", "mutable"],
  ["pages/Historical.tsx", "capitalguard.historicalWallet", "mutable"],
  ["pages/Historical.tsx", "capitalguard.historicalIntakeList", "polling"],
  ["pages/Historical.tsx", "auth.me", "mutable"],
  ["pages/Historical.tsx", "capitalguard.historicalIntakeDetail", "polling"],
  ["pages/Historical.tsx", "capitalguard.historicalIntakeReport", "polling"],
  ["pages/Recommendations.tsx", "auth.me", "mutable"],
  ["pages/Recommendations.tsx", "capitalguard.closedResultEvidence", "mutable"],
  ["pages/Recommendations.tsx", "capitalguard.recommendations", "mutable"],
  ["pages/Recommendations.tsx", "capitalguard.recommendationDetail", "mutable"],
  ["pages/Record.tsx", "capitalguard.recommendationRecord", "mutable"],
  ["pages/RiskStudio.tsx", "capitalguard.core.traderSnapshot", "mutable"],
  ["pages/SignalDiscovery.tsx", "capitalguard.signalDiscovery", "static", "Expensive discovery scan with refetchOnMount always; a focus-triggered rescan is avoided, filters/mount drive freshness."],
  ["pages/Workspace.tsx", "capitalguard.privateLedgerSummary", "mutable"],
  ["pages/Workspace.tsx", "capitalguard.core.traderSnapshot", "polling"],
  ["pages/Workspace.tsx", "capitalguard.recommendations", "polling"],
];

// Shared options constants that carry the guarantee for their reads; each
// definition is verified to still contain the flag it stands for.
const SHARED_OPTIONS: Record<string, { file: string; flag: RegExp; kind: ReadKind }> = {
  adminReadOptions: { file: "pages/Admin.tsx", flag: /refetchInterval:/, kind: "polling" },
  freshComparison: { file: "components/ChannelAuditEntry.tsx", flag: /refetchOnWindowFocus:\s*"always"/, kind: "mutable" },
  liveRead: { file: "pages/AnalystDossier.tsx", flag: /refetchOnWindowFocus:\s*"always"/, kind: "mutable" },
};

const SRC = new URL("..", import.meta.url).pathname;

function sourceFiles(dir: string): string[] {
  return readdirSync(dir, { withFileTypes: true })
    .flatMap(entry => {
      const path = join(dir, entry.name);
      if (entry.isDirectory()) return sourceFiles(path);
      return /\.tsx?$/.test(entry.name) && !entry.name.includes(".test.") ? [path] : [];
    })
    .sort();
}

// Options text of one useQuery call: from its opening paren to the matching
// close paren, skipping strings and comments so nested calls/objects and
// later statements cannot leak flags into this read.
function callText(source: string, openParen: number): string {
  let depth = 0;
  for (let i = openParen; i < source.length; i++) {
    const ch = source[i];
    if (ch === '"' || ch === "'" || ch === "`") {
      for (i++; i < source.length && source[i] !== ch; i++) if (source[i] === "\\") i++;
    } else if (ch === "/" && source[i + 1] === "/") {
      while (i < source.length && source[i] !== "\n") i++;
    } else if (ch === "/" && source[i + 1] === "*") {
      i = source.indexOf("*/", i) + 1;
    } else if (ch === "(") depth++;
    else if (ch === ")" && --depth === 0) return source.slice(openParen, i + 1);
  }
  throw new Error("unbalanced useQuery call");
}

interface DiscoveredRead { file: string; procedure: string; options: string }

function discoverReads(): DiscoveredRead[] {
  const reads: DiscoveredRead[] = [];
  for (const path of sourceFiles(SRC)) {
    const source = readFileSync(path, "utf8");
    for (const match of source.matchAll(/(trpc\.[A-Za-z0-9_.]+)\.useQuery\(/g)) {
      reads.push({
        file: relative(SRC, path),
        procedure: match[1].slice("trpc.".length),
        options: callText(source, match.index + match[0].length - 1),
      });
    }
  }
  return reads;
}

function hasGuarantee(read: DiscoveredRead, kind: ReadKind): boolean {
  const shared = Object.entries(SHARED_OPTIONS)
    .filter(([, spec]) => spec.kind === kind)
    .some(([name]) => new RegExp(`\\b${name}\\b`).test(read.options));
  if (shared) return true;
  if (kind === "mutable") return /refetchOnWindowFocus:\s*(true|"always")/.test(read.options);
  if (kind === "polling") return /refetchInterval:/.test(read.options);
  return /refetchOnWindowFocus:\s*false/.test(read.options);
}

describe("every client read is classified for focus freshness", () => {
  const discovered = discoverReads();

  it("registry covers exactly the useQuery reads in the client, in order", () => {
    expect(discovered.map(read => [read.file, read.procedure]))
      .toEqual(READS.map(([file, procedure]) => [file, procedure]));
  });

  it.each(READS.map(([file, procedure, kind, reason], index) => ({ file, procedure, kind, reason, index })))(
    "$file $procedure ($kind) carries its freshness guarantee",
    ({ file, procedure, kind, reason, index }) => {
      const read = discovered[index];
      expect(read?.file).toBe(file);
      expect(read?.procedure).toBe(procedure);
      expect(hasGuarantee(read, kind), `${file} ${procedure} classified ${kind} without its guarantee`).toBe(true);
      if (kind === "static") expect(reason?.length ?? 0).toBeGreaterThan(20);
    },
  );

  it.each(Object.entries(SHARED_OPTIONS))("shared options %s still carry their flag", (_name, spec) => {
    const source = readFileSync(join(SRC, spec.file), "utf8");
    expect(source).toMatch(spec.flag);
  });

  it("bounded default stays in main.tsx, so opt-ins remain load-bearing", () => {
    const source = readFileSync(join(SRC, "main.tsx"), "utf8");
    expect(source).toContain("refetchOnWindowFocus: false");
  });
});
