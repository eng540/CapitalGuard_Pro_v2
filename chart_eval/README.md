# chart_eval — chart-image reading accuracy harness (design v5 Part 3)

Synthetic TradingView-style charts with exact ground truth, for measuring the
chart-levels reader. Regenerate the images deterministically:

    python3 generator.py   # writes images/ and truth/ (images are gitignored)

Truth JSON per image: asset (null when not printed), levels [{price, role,
class}], distractors (axis labels + last-price tag that must NOT be extracted),
expect ("levels" | "no_levels").

Lab run: forward each image to the lab bot with /charteval, save the returned
charteval_result.json files, then compare against truth/ (comparison script
lands with the accuracy report). Real annotated charts join the set until it
holds 20-30 items with at least half real (themes/crops/compression/Arabic).
