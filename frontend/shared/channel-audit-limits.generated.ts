// Generated from channel_audit_scope.py; do not edit by hand.
export const channelAuditScopeLimits = {
  "maxPosts": 200,
  "maxPages": 10,
  "readBudgetSeconds": 45
} as const;
export const channelAuditSimulationWindows = {
  "windowHours": 24,
  "relativeWindowMinutes": 1000
} as const;
export const channelAuditRateLimits = {
  "cooldownMinutes": 10,
  "maxActivePerActor": 1,
  "maxActiveGlobal": 2,
  "maxPerActorPerDay": 6,
  "dayWindowHours": 24,
  "maxReaderSendsPerPost": 3
} as const;
