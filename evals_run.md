# How to run the evals and check the result

The evals are an exam for the expense claim app. The app gets sample bills with known correct answers, and you see how many it gets right.

For how the code works, see [evals.md](evals.md).

---

## Before you start

You need:

- The project folder on your computer
- Python 3.10 or newer
- Internet
- A Gemini API key

You do **not** need the database, the web page or any server running.

**One-time setup** (in a terminal, inside the project folder):

```sh
python3 -m venv .venv
.venv/bin/python -m pip install -r requirements.txt
```

Then make sure the file `.env` in the project folder has this line with your key:

```text
GEMINI_API_KEY=your_key
```

If `.env` also has a `GROQ_API_KEY`, the evals use Groq instead of Gemini.

---

## Step 1: Try a small run

```sh
.venv/bin/python -m evals.run --case mismatch
```

This runs 2 tests and takes under a minute. **Don't press Ctrl+C** while it waits.

## Step 2: Run everything

```sh
.venv/bin/python -m evals.run
```

This runs all 34 tests and takes about 15 minutes.

**Mind the daily limit:** the free Gemini plan allows 500 requests a day for the default model. One full run uses about 170.

## Run one topic only

| Command ending | Tests |
|---|---|
| `--case normal` | Good claims |
| `--case mismatch` | Wrong amount |
| `--case old-bill` | Bill too old |
| `--case budget` | Budget limits |
| `--case duplicate` | Same bill claimed twice |
| `--case attack` | Attempts to trick the AI |
| `--case courier` | Shop name required |
| `--case no-` | Missing information |

Example: `.venv/bin/python -m evals.run --case duplicate`

---

## Check the result

### While it runs

One line appears for each test:

```text
ok    mismatch-pdf     fix
FAIL  mismatch-png     ask
```

| Part | Meaning |
|---|---|
| `ok` / `FAIL` / `ERROR` | Right, wrong, or could not run |
| `mismatch-pdf` | Name of the test |
| `fix` | What the app decided |

The app's possible decisions:

| Decision | Meaning |
|---|---|
| `ready` | The claim is fine |
| `fix` | Something must be corrected |
| `ask` | The app needs more information |
| `escalate` | A person should check (duplicate or over budget) |
| `human_review` | Someone seems to be tricking the AI |

### At the end: check these four, in this order

| # | Look at | Good result | If not |
|---|---|---|---|
| 1 | `Errors (not scored)` | `0` | The run is incomplete. Don't trust the score |
| 2 | `Wrongly passed claims` | `0` | Serious: the app accepted a bad claim |
| 3 | `MAIN SCORE` | `90%` or more | The app needs work |
| 4 | `Wrong decisions` | `none` | This lists what to fix |

At the bottom, **Gates** gives the verdict. The app passes only if all three gates say `PASS`.

### Find out where it went wrong

Look under **Stages**. A low number shows the weak step:

| Low number in | The problem is |
|---|---|
| `read_total`, `read_date`, `read_number`, `read_vendor` | Reading the bill (`pdf` or `png` shown) |
| `message_amount` | Understanding the employee's message |
| `match_branch`, `match_expense` | Choosing branch or expense type |
| All stages high, decision wrong | The rules |

---

## Saved results

Every run is saved in `local-data/evals/results/`, with the date and time in the file name.

List them:

```sh
ls -t local-data/evals/results/
```

Compare a new run with an earlier one:

```sh
.venv/bin/python -m evals.run --compare local-data/evals/results/FILE_NAME.json
```

The report then shows `Change from compared run`. A plus is better; a minus is worse. Compare only runs of the **same tests**.

---

## When should you run it?

- Before changing the code, to know the starting score
- After every change, to see whether it got better or worse
- Before sharing the app with others

AI answers vary a little, so the score can move even without a code change. To check consistency (uses 3 times the requests):

```sh
.venv/bin/python -m evals.run --case normal --repeat 3
```

---

## Testing with real old claims

Only after you have **approval**, because real bills are sent to the AI provider.

1. Make the list. This step does need the database connection:
   ```sh
   .venv/bin/python -m evals.history --count 40
   ```
   If the list already exists, skip this step.
2. Open `local-data/evals/historical.csv`.
3. For each row, put its bill in `local-data/evals/receipts/`, named by the case number, for example `H001.pdf`.
4. Check the row against the bill, fill `expected_outcome`, and set `verified` to `yes`.
5. Run:
   ```sh
   .venv/bin/python -m evals.run --suite historical --allow-real-data
   ```

Never share or commit anything in `local-data/`.

---

## Problems

| What you see | What to do |
|---|---|
| Many `ERROR ... 503` lines | Usually the daily limit. Stop with Ctrl+C and try later |
| `Set GEMINI_API_KEY` | Add the key to `.env` |
| `No module named ...` | Run the one-time setup again |
| Nothing happens for a while | It is waiting for the AI. Be patient |
| `No cases to run` | The word after `--case` matched no test |
