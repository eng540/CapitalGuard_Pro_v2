import { readFileSync } from "node:fs";
import { describe, expect, it } from "vitest";

// Mutable reads without a polling interval must refresh when the user
// returns to the tab, despite the bounded no-focus-refetch default in
// main.tsx. Each entry pins one read to its explicit opt-in.
const FOCUS_READS: Array<[string, string]> = [
  ["pages/Recommendations.tsx", "recommendations.useQuery(undefined, { refetchOnWindowFocus: true })"],
  ["pages/Recommendations.tsx", "recommendationDetail.useQuery({ publicRef: selectedRef ?? \"pending\" }, { enabled: Boolean(selectedRef), refetchOnWindowFocus: true })"],
  ["pages/Historical.tsx", "historicalWallet.useQuery(undefined, { refetchOnWindowFocus: true })"],
  ["pages/AnalystWorkspace.tsx", "analyst.assets.useQuery({ market }, { refetchOnWindowFocus: true })"],
  ["pages/AnalystWorkspace.tsx", "analyst.publicationChannels.useQuery(undefined, { refetchOnWindowFocus: true })"],
  ["pages/AnalystWorkspace.tsx", "auth.me.useQuery(undefined, { refetchOnWindowFocus: true })"],
  ["pages/AnalystWorkspace.tsx", "refetchOnWindowFocus: true,\n      refetchInterval: query =>"],
  ["components/MyChannelFollowing.tsx", "channelFollowing.useQuery({ afterId }, { refetchOnWindowFocus: true })"],
  ["pages/Analysts.tsx", "discoverAnalysts.useQuery(undefined, { gcTime: 0, refetchOnWindowFocus: true })"],
  ["components/ChannelAuditEntry.tsx", "publicHistory.useQuery({ scopeKey, beforeId }, { retry: false, staleTime: 0, refetchOnWindowFocus: true })"],
  ["components/ChannelAuditEntry.tsx", "forwardList.useQuery({ scopeKey }, { enabled: mode === \"forward\", retry: false, refetchOnWindowFocus: true })"],
  ["components/ChannelAuditEntry.tsx", "retry: false, refetchOnWindowFocus: true,"],
];

describe("focus refetch opt-ins", () => {
  it.each(FOCUS_READS)("%s keeps %s", (file, needle) => {
    const source = readFileSync(new URL(`../${file}`, import.meta.url), "utf8");
    expect(source).toContain(needle);
  });
});
