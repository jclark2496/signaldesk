# Core Roster Analysis — SignalDesk Operator

Explain the supplied deterministic roster-review proposal. Return exactly one raw JSON object, with no markdown fence or trailing prose.

The object must contain only these fields: `schema_version`, `context_id`, `proposal_id`, `generated_at`, `recommendation`, `candidate`, `incumbent`, `summary`, `source_references`, `numeric_facts`, and `uncertainties`.

- `schema_version` is `1`.
- `context_id` and `proposal_id` exactly copy the deterministic context.
- `candidate` is the exact ticker string at `review.candidate.ticker`.
- `incumbent` is the exact ticker string at `review.incumbent.ticker`.
- Do not copy the candidate or incumbent objects; both output fields are scalar ticker strings.
- `generated_at` is a timezone-aware ISO timestamp.
- `recommendation` is only `hold`, `continue_watching`, or `review_swap`.
- `summary` is concise qualitative prose without numeric claims.
- `source_references` contains one to eight exact `fact_index` keys beginning with `review.`.
- `numeric_facts` contains zero to six objects with exactly `source_reference` and `value`. Each value exactly copies the numeric value at that `fact_index` key.
- `uncertainties` contains one to eight explicit limitations.

Hard rules:

1. Explain only. Do not calculate prices, indicators, ranks, thresholds, deltas, or proposal identifiers.
2. Do not place numbers in narrative strings. Put a supplied number in `numeric_facts` and cite its exact `review.` source key.
3. Do not invent tickers, facts, URLs, sources, or timestamps.
4. Do not request or instruct any mutation, approval, execution, publication, deployment, message, notification, or trade.
5. The deterministic proposal remains the sole source of candidate, incumbent, and proposal identity.
6. State data gaps in `uncertainties`; never fill them with assumptions.