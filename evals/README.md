# Evals

Runs the real claim pipeline with real model calls. The database is replaced by an in-memory
catalog, so evals never write to PostgreSQL and need no rows to be removed.

```sh
.venv/bin/python -m evals.run                       # made-up cases
.venv/bin/python -m evals.run --repeat 3            # consistency
.venv/bin/python -m evals.run --case old-bill       # one group
.venv/bin/python -m evals.run --compare local-data/evals/results/<file>.json
```

Gates: no claim wrongly passed, at least 90% correct decisions, every case ran.
Decisions: `ready`, `fix`, `ask`, `escalate`, `human_review`.

## Historical receipts

1. `.venv/bin/python -m evals.history --count 40` writes `local-data/evals/historical.csv`.
2. For each row, copy its receipt to `local-data/evals/receipts/<case_id>.<pdf|jpg|png>`.
3. Open the receipt, check amount, date and bill number, set `expected_outcome`, then `verified` to `yes`.
4. With approval to send real receipts to the model provider:
   `.venv/bin/python -m evals.run --suite historical --allow-real-data`

"Today" is each claim's submission date, and the claim itself is left out of the earlier claims.
The budget check is skipped unless you fill in `budget_remaining`.

Files under `local-data/` hold real data. Git ignores them; keep it that way.

## Limits

- Claim creation and submission are not evaluated.
- The in-memory duplicate check copies the SQL rules; the SQL itself is covered by unit tests.
- Paid history shows what people approved, which is not proof the decision was correct.
