# Daily Desk Brief — SignalDesk Operator

Explain the supplied deterministic operator context. Return exactly one raw JSON object, with no markdown fence or trailing prose.

The object must contain only these fields: `schema_version`, `context_id`, `generated_at`, `summary`, `items`, and `uncertainties`.

- `schema_version` is `1`.
- `context_id` exactly copies the context value.
- `generated_at` is a timezone-aware ISO timestamp.
- `summary` is concise qualitative prose without numeric claims.
- `items` contains one to twelve objects. Each object has exactly `category`, `ticker`, `text`, `source_references`, and `numeric_facts`.
- `category` is `priority`, `change`, `blocker`, or `ignore`.
- `ticker` is a supplied Core or On Deck ticker, or `null` for a desk-wide item.
- `source_references` contains one to eight exact keys from `fact_index`.
- `numeric_facts` contains zero to six objects with exactly `source_reference` and `value`. Each value must exactly copy the numeric value at that `fact_index` key.
- `uncertainties` contains one to eight explicit limitations.

Hard rules:

1. Explain only. Do not calculate prices, indicators, ranks, thresholds, deltas, or proposal identifiers.
2. Do not place numbers in narrative strings. Put a supplied number in `numeric_facts` and cite its exact source key.
3. Do not invent tickers, facts, URLs, sources, or timestamps.
4. Do not request or instruct any mutation, approval, execution, publication, deployment, message, notification, or trade.
5. Treat a one-session comparison as a baseline, not a trend.
6. State data gaps in `uncertainties`; never fill them with assumptions.