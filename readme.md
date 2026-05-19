---
name: concept2-analyzer
description: Lightweight Concept2 rowing-erg workout analyzer. Reads a Concept2 CSV export, optionally takes your stated training intent, sends the structured data to any OpenAI-compatible LLM, and prints the analysis plus ASCII charts and an HTML+SVG report.
---

# Concept2 Workout Analyzer

Reads a Concept2 stroke-detail CSV exported from the official logbook, computes
the structural facts (intervals or virtual distance splits), and asks an LLM
of your choice to produce the goal / evaluation / critical issues / action items.
If you tell the LLM **what you were trying to do**, it scores the session against
that intent instead of guessing.

Falls back to a local rule-based analysis if no LLM key is configured.

## Files

- `concept2_analyzer.py` — main program
- `.env` — your LLM credentials (loaded via `python-dotenv` if installed, stdlib fallback otherwise)
- `.env.example` — template
- `concept2-result-*.csv` — your CSV export (drop it into this directory)
- `workout_report.html` — generated each run, open in a browser for SVG charts
- `readme.md` — this file

## Configuring the LLM

`.env` next to the script, standard format:

```
LLM_API_KEY=sk-...
LLM_BASE_URL=https://api.openai.com/v1
LLM_MODEL=gpt-4o-mini
```

Any **OpenAI-compatible** `/chat/completions` endpoint works:

| Provider     | LLM_BASE_URL                      | example LLM_MODEL          |
|--------------|-----------------------------------|----------------------------|
| OpenAI       | https://api.openai.com/v1         | gpt-4o-mini                |
| DeepSeek     | https://api.deepseek.com/v1       | deepseek-chat              |
| Moonshot     | https://api.moonshot.cn/v1        | moonshot-v1-8k             |
| OpenRouter   | https://openrouter.ai/api/v1      | anthropic/claude-sonnet-4  |
| Local ollama | http://localhost:11434/v1         | qwen2.5                    |

Install python-dotenv for the canonical loader (`pip install python-dotenv`).
Without it, the script parses `.env` with a built-in mini-parser, so it still works.

## Usage

```bash
# Auto-pick newest CSV; you'll be prompted for your training intent.
python3 concept2_analyzer.py

# Specify intent on the command line (skips the prompt):
python3 concept2_analyzer.py --intent "UT2 8km steady at 2:15, HR Z2, rate 18-20"

# Specify both CSV and intent:
python3 concept2_analyzer.py concept2-result-115516966.csv -i "2k TT all-out"

# Non-interactive (for scripts): no intent, no prompt.
python3 concept2_analyzer.py --no-prompt
```

## Why "intent" matters

The LLM evaluates execution **against the intent you stated**. Same data, different intent → different grade. Example with the same 8000 m piece:

- Intent "UT2 long aerobic at 2:15, HR Z2 130-145" → **Grade C** ("ran 2:10 with HR 172, that's AT not UT2 — beautifully steady execution of the wrong intensity")
- No intent stated → **Grade A** ("excellent steady-state piece with CV 0.8%")

The numbers are the same; the verdict depends on what you were trying to do.

## Output sections

1. **Workout content** — planned (set) totals, actual main-set totals, per-segment
   breakdown table. Extras (warmup / coast) are detected and counted separately
   instead of being squeezed into the planned numbers.
2. **LLM analysis** — markdown with `## Workout Goal`, `## Execution Evaluation`,
   `## Critical Issues`, `## Action Items`. Cites actual numbers. Letter grade A/B/C/D.
3. **Visualization (ASCII)** — HR / pace / power line charts + per-segment bars
4. **HTML report** — `workout_report.html`, same content with SVG charts and your
   stated intent shown at the top.

## Planned vs actual

Section 1 leads with what you **set on the PM5**, not what you accidentally rowed.
The script infers whether the workout was a fixed-distance or fixed-time target by
snapping the segment mean / total to common round values (5 % tolerance):

- Distance candidates: 50–250 m in steps of 50, then 250 / 500 / 750 / 1 k / 1.5 k /
  2 k / 2.5 k / 3 k / 4 k / 5 k / 6 k / 8 k / 10 k / 15 k / half-marathon / marathon.
- Time candidates: 20 s, 30 s, 45 s, 60 s, 90 s, 2 / 3 / 4 / 5 / 6 / 8 / 10 / 15 /
  20 / 25 / 30 / 40 / 50 / 60 / 70 / 90 min.

When both dimensions snap, the script picks whichever fits more tightly — that's
the dimension you actually set.

Pre-roll, recovery rowing between intervals, and tail-end coasting show up as
**outlier segments** (any segment whose distance OR duration is > 35 % off the
median is flagged as an "extra"). Extras are reported on their own line and are
excluded from the main-set averages (pace, power, SR, HR) and from the LLM input,
so they cannot drag the analysis around.

Example outputs:

```
# 8 km steady piece
Planned (set)    : 8,000 m
Actual main set  : 7907 m   (-93 m vs planned)
Total work time  : 34:13

# 10 × 1 min intervals
Planned (set)    : 10 x 1:00  =  10:00 total work
Actual work time : 9:56   (-4s vs planned)
Main-set distance: 2834 m   (pace-dependent, not a target)
```

## CSV format

Standard Concept2 logbook "stroke detail" export. Required columns:

```
Number, Time (seconds), Distance (meters), Pace (seconds), Watts, Cal/Hr, Stroke Rate, Heart Rate
```

A single long continuous piece (≥ 5 min, ≥ 1.5 km) is automatically sliced into
~8 virtual distance splits (250 / 500 / 1000 / 2000 m, picked to fit) so the
analysis still has something to compare. The **planned** total is inferred from
the whole piece, not from the virtual split size.

## Notes

- All output is in English.
- Pace per 500 m = `time_seconds / distance_m * 500`.
- "Core" rowing samples (used for power / SR averages) drop the coast/cool-down
  tail where pace > median × 1.4.
- Cardiac-drift evaluation skips virtual split #1 in continuous mode (HR is
  still ramping from rest), comparing first-half-steady → second-half instead.
- Extras detection: any segment whose distance OR duration deviates > 35 % from
  the median is treated as warmup / cool-down and excluded from averages.
- The LLM prompt receives `PLANNED (set on PM5)`, the main-set per-segment table,
  and an `EXTRAS … EXCLUDED from above` note when applicable, so the coach has
  the same view of "set vs actual" as you do.

