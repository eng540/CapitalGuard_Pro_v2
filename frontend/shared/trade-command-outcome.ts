import { z } from "zod";

export const tradeCommandActionSchema = z.enum(["partial", "breakeven", "close", "entry", "cancel"]);
export type TradeCommandAction = z.infer<typeof tradeCommandActionSchema>;
export const tradeCommandKeySchema = z.string().regex(/^[A-Za-z0-9][A-Za-z0-9._:-]{15,127}$/);
export const tradeCommandOutcomeInput = z.strictObject({
  publicRef: z.string().trim().min(1).max(80),
  idempotencyKey: tradeCommandKeySchema,
  action: tradeCommandActionSchema,
  reviewValue: z.number().finite().positive().optional(),
});
const confirmed = z.literal("CONFIRMED");
const price = z.number().finite().positive();
const live = z.literal("ACTIVATED");
export const tradeCommandOutcomeSchema = z.union([
  z.object({ state: z.enum(["UNCONFIRMED", "CONFLICT", "REFUSED"]), action: tradeCommandActionSchema, receipt: z.null() }),
  z.object({ state: confirmed, action: z.literal("close"), receipt: z.object({status: z.literal("CLOSED"), close_price: price}) }),
  z.object({ state: confirmed, action: z.literal("cancel"), receipt: z.object({status: z.literal("CANCELLED")}) }),
  z.object({ state: confirmed, action: z.literal("partial"), receipt: z.object({status: live, closed_percent: price.lt(100), remaining_open_size_percent: price.max(100), partial_close_price: price}) }),
  z.object({ state: confirmed, action: z.literal("breakeven"), receipt: z.object({status: live, stop_loss: price}) }),
  z.object({ state: confirmed, action: z.literal("entry"), receipt: z.object({status: z.enum(["WATCHLIST", "PENDING_ACTIVATION"]), entry: price}) }),
]);
export type TradeCommandOutcome = z.infer<typeof tradeCommandOutcomeSchema>;
