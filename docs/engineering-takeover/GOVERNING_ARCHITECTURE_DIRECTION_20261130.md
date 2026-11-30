# Governing architecture direction (owner, WhatsApp 2026-11-30 15:20:45 +03)

Status: the reference every current and future decision is measured against. Supersedes nothing; extends AI_ROLE_PRINCIPLE_20261130.md.

## Direction
CapitalGuard Pro is a complete software system supported by AI. AI is a core knowledge tool inside it. It is not the operator.
AI owns understanding, knowledge and analysis. The software owns verification, operation, calculation and process management.

## AI responsibilities (understanding and knowledge)
1. Read recommendation messages in any wording or language.
2. Read images, attachments and charts and extract information.
3. Extract asset, side, entry, exit, targets, stop and other details.
4. Understand analyst updates and link them to the original recommendation.
5. Understand conversation context: new signal vs edit vs cancel vs confirmation.
6. Detect ambiguity, conflict and missing information.
7. Analyse analyst and channel content and interpret it.
8. Semantic search and answers over system data.
9. Summaries, conclusions and explanations.
The goal is meaning, context and relations, not only text and numbers.

## Software responsibilities (never replaced by AI)
Market prices and updates; data validation; recording recommendations and their states; activation, entry and exit; target and stop tracking; profit and loss; trades, portfolios and balances; permissions, transactions and notifications; every operating flow that can be specified, tested and kept stable.

## Integration contract
1. The system sends content to the AI component. 2. AI returns structured data under a fixed data contract. 3. The output states the source, the extracted fields, the inferred fields, and the missing or conflicting fields. 4. The system receives and validates it. 5. It records the data or sends ambiguous cases to review under system rules. 6. System engines operate and track the recommendation.
The original source is kept, and every item is traceable to the message or image it came from. AI invents no data, never changes a trade state, never performs a financial action on its own.

## Binding principles
- AI is not a replacement for system engines.
- No rigid rules imitating human understanding where AI fits better.
- An AI provider failure must not stop core operation.
- AI outputs are verifiable, recorded and traceable.
- The AI component can swap models and providers without rebuilding the system.
- Prefer free models and services. No paid service without the owner's approval.
- No daily limits or usage caps from us without the owner's decision.
- Do not duplicate what the system already does well, just to put AI everywhere.

## Phase rule (owner)
Assessment and a correction plan only. No rebuild, wide edit, merge or deploy in this phase.

## Open item (unproven, low priority)
R-000012: the source channel's card says stopped at 69,000 (entry 69,158, TP1 70,000) with no target hit, while the bot's replay of the same trade (signals 9 and 10) shows TP1 and TP2 hit. Cause not established. Candidates: candle window, intrabar order, entry fill time. Check it under the reference-set step (build a hand-checked reference set, include this trade, compare against public candles).

## Refinement (owner, WhatsApp 2026-11-30 15:24:23 +03), replaces the earlier hedge about the local parser
1. AI is the primary component for understanding messages, recommendations, context and extraction, including complex formats, updates and close percentages.
2. The local parser stays as a fallback or helper only. It is not the primary understanding path just because it handles traditional formats.
3. Checking completeness and consistency belongs to the engines, not to a parser that guesses meaning.
4. When AI is unavailable, the local parser may be used only if the case is within what it understands with confidence. Record the source and the method of extraction. Unclear cases go to review.
5. Evaluation uses real, varied messages and measures the accuracy of every field, the understanding of updates and their linking to the original recommendations. Passing code tests is not enough.
6. Keep what is useful and stable. Delete no existing function without proven justification.
Principle: AI understands, engines verify and operate. Helper tools must not become limits on understanding.
Effect on the correction plan: step (e) "decide whether AI-first becomes the live order" becomes the target direction, reached through step (b) measured quality on the reference set; the local parser's role in the interim is fallback/helper with recorded extraction method. No code or deploy change in this phase.

## Execution rule (owner, WhatsApp 2026-11-30 15:29:18 +03)
The local parser is unreliable and the owner does not trust it. AI is the basis of the work: a rule and principle for execution. AI-first is the target and the build direction. The parser is a fallback only when AI is unavailable, only for cases it understands with confidence, recorded as such; unclear cases go to review. Switching the live path to AI-first is a production change: prepared on a branch behind the same single on/off setting, tested and independently reviewed, activated only on the owner's word.

## Owner direction, 2026-11-30 15:54 (relayed by main)

Be creative in solving gaps, obstacles, features and additions. The current flow is not binding where it is lacking or needs development, improvement, expansion, addition or change, as long as the change is for the better.

Limits that still apply: new costs, real money, external publishing and deleting old data need the owner's word. Independent review before integration or live use still applies, as do the AI-role principle and the single activation setting (AI_FIRST stays OFF).
