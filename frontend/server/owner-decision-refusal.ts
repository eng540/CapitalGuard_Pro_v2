// Marks a refusal that is an actual owner restriction decision (Core
// declared the Arabic reason), as opposed to a policy-read failure or a
// generic Core failure. The tRPC error formatter surfaces this marker to
// the client as data.ownerDecision so the trader screen can label the
// reason as the owner's decision only when it truly is one.
export class OwnerDecisionRefusal extends Error {
  readonly ownerDecision = true as const;
  constructor(message: string) {
    super(message);
  }
}
