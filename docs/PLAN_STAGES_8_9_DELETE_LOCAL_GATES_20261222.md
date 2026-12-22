# Plan stages 8–9 — delete local interpreters, close P0/P1 gaps (2026-12-22)

Base: `fix/plan-stage67-card-audit-20261222` @ `56a393ea`.
Owner rulings: local interpreters/analyzers abolished finally
2026-12-22 19:52 Aden; complete plan approved 20:22 Aden. AI alone
interprets/reads/analyzes; deterministic system logic, engines,
calculations and marking/blocking remain and never interpret.

## Stage 8 — deletions after proven non-dependence (per path)

| Path | Proof | Action |
|---|---|---|
| `ai_service/services/regex_parser.py` + manager branch | every Core caller passes `ai_only=True`; default `False` was the activatable local decision | deleted; `ai_only` defaults True and can no longer select a local reader |
| `HistoricalParserService.parse()` | zero production callers; only `_target_tokens` evidence used | decision deleted; `evidence()` marking only (closing facts, unbound %, target tokens), always `UNPARSED` |
| `ParsingService` templates/NER/`extract_trade_data`/`suggest_template_save` | zero production callers; boot registration unconsumed | deleted; normalization/number/target/asset marking helpers remain |
| Dead instantiations/imports (evidence ingestion, Web intake, handler, receipt retry, boot) | constructed/imported, never used | removed |
| `frontend/server/_core/llm.ts` + boundary test + `AIChatBox.tsx` | zero production importers | deleted |
| `LOCAL_FALLBACK` | no producer remains; historical records carry the tag | provenance tag only, records unchanged/readable |
| `METHOD_LOCAL` extraction contract | produced on AI failure, mislabelled a local reading | new contracts `ai\|none`; historical `local_parser` records readable |
| Semantic materialization text candidates | could reach `SUCCESS` canonical without any AI reading | confined: without AI record/image reading, status never `SUCCESS`, `reader_version=local`, `local_evidence_only`, needs review; exit is AI re-read or manual card |
| `independent_levels`, `signal_text_facts`, `stop_close_evidence`, leverage facts, `entry_zones/levels`, `replay_measurement`, `financial_consistency_service` | calculation / deterministic marking on approved values | kept |

## Manual card wiring (bot + Web, one Core contract)

`manual_card_descriptor` is the single descriptor both surfaces render:
failure kind (AI incomplete / provider failure / not a recommendation /
contradiction), read vs missing, separate manual denominator,
`reader_version=user_corrected`. Bot: the EDIT button is labelled
«بطاقة يدوية موثقة» and opens the card screen before the existing
editor (one path, ownership checked in `_edit_press`). Web: item
payload carries `manual_card`; the screen button/note match; correctable
fields widened to entry zone/terms, stop-close, leverage, timeframe,
plans; correction projection tagged `user_corrected` +
`MANUAL_SEPARATE`, outside the official denominator.

## Stage 9 — P0/P1 gaps closable without an owner decision

- **Retry-After complete**: active/capacity refusals carry a proven
  wait (declared 20-minute job budget from the oldest holding
  reservation, bounded 60s–20m); advisory-lock refusal 5s; the router
  always sends the `Retry-After` header. No reading consumed.
- **Isolation/identity (programmatic)**: manual correction owner-only;
  Web correction scoped by batch owner (other actor refused, tested);
  existing workspace-actor identity gate unchanged.
- **A06 remainder**: zone scenarios tagged `scenario_only` /
  `official_denominator=False` (D27 edge order is the official result);
  `core_engine` renamed `price_cache`; owner-controls CLI on the one
  engine/settings. A06-2 flag branch remains a named limit (live flag
  value unproven here; stored records readable).
- **CI names**: every job named; core failure names artifact already
  uploaded per SHA.
- **Historical reader-version tagging**: `reader_version`
  (`ai|local|user_corrected|unknown`) on routing records, manual cards,
  semantic projections, Web items; audit summary discloses denominator
  composition by reader version. Tagging changes no text/result/
  denominator; unknown is declared, never guessed.

## Named limits (not closed here, no owner decision taken)

Public record scope/disclosure, hosting/restore, platform rights,
marketing — owner decisions, untouched. Two-account human witness,
trader-run audit, first natural events/trailing — human/natural
witnesses, not programmatic. Live flag value for the single-truth
branch unproven. No merge, no deploy in this batch.
