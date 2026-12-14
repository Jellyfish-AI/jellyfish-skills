---
name: agent-attention
description: Report from this machine's Claude Code logs how many sessions the user keeps working at once, how long finished agents wait on them, and how often they auto-approve edits, beside the benchmarks from "Botsitting Doesn't Scale". Use when someone asks how many agents they can actually watch, how parallel their Claude Code use is, or how long their agents wait on them.
---

# Agent attention

Run the script from this skill's folder:

```bash
python3 attention.py
```

It reads `~/.claude/projects` (and, to spot scheduled tasks, the Claude desktop app's list of
sessions), prints a short summary, writes a one-page report and opens it in the browser. Add `--days N` to look back further than 90 days. It needs only Python 3 and calls
nothing on the network.

Then walk the user through the summary:

- **Sessions at once.** Their peak over the last 30 days, against about 55,000 Claude Code developers,
  80% of whom top out at 1 or 2. The day split says what a normal day looks like.
- **Waiting.** Hours a week finished agents sat waiting for their next prompt. Point out how much
  came from waits over an hour, since those are usually meetings, not agents stuck.
- **Auto-approve.** Their share of prompts against the post's 4% to 34% of developers. Theirs is a
  share of prompts; the benchmark is a share of people.
- **Scheduled tasks.** They run with nobody watching, so every number above leaves them out. If the
  summary says some were left out, say so and give the peak counting them; the report has a toggle
  that shows every number both ways.
- **What to do.** The report's suggestions come from the post. Tie them to the user's own numbers;
  don't invent new benchmarks or tell them how many agents they should run.

Mention what it can't see when it matters: only this machine, logs older than Claude Code's cleanup
period (30 days by default) are gone, and prompts sent by a script look like typed ones.

Don't open or quote the session logs yourself. They hold the user's prompts and code; the report
holds only counts.
