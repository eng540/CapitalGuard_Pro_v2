import { traderRecommendationStatusCopy } from "@shared/arabic-user-copy.generated";

export function traderStatusLabel(status: string): string {
  const { labels, unknown } = traderRecommendationStatusCopy;
  return Object.hasOwn(labels, status) ? labels[status as keyof typeof labels] : unknown;
}
