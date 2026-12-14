#!/usr/bin/env python3
"""How many coding agents can you actually watch?

Reads the Claude Code session logs on this machine and writes a one-page report: how many
sessions you keep working at once, how long finished agents sit waiting on you, and how often
you let the agent approve its own edits. Standard library only; nothing leaves the machine.

    python3 attention.py [--days 90] [--out agent-attention.html]

From each log line it uses only the event type, timestamp, ids, permission mode and who sent a
prompt. It never stores or prints message text, tool calls, file paths or project names.

Scheduled tasks run with nobody watching, so the main numbers leave them out; the report has a
toggle that adds them back. A run is spotted from its log (the scheduled-task tag Claude Code
writes on the prompt that starts it) or from the Claude desktop app's own record of the session,
of which it reads only the session ids and whether a scheduled task started it.
"""
import argparse
import base64
import glob
import html
import json
import os
import statistics
import tempfile
import webbrowser
from collections import defaultdict
from datetime import date, datetime, timedelta

POST_URL = "https://jellyfishresearch.substack.com/p/botsitting-doesnt-scale"

# Benchmarks from "Botsitting Doesn't Scale" (Claude Code telemetry, all of each developer's machines).
# Share of about 55,000 developers by the most sessions they had working at once, October 2026.
PEAK_BENCHMARK = {"1": 0.451, "2": 0.333, "3": 0.121, "4+": 0.094}
# Share of about 10,000 developers who auto-approved every edit, April and September 2026.
AUTO_BENCHMARK = (0.04, 0.34)

AUTO_MODES = {"acceptEdits", "auto", "bypassPermissions"}
IDLE = 10 * 60         # a stopped agent quiet this long and then woken (say, by a background task) starts a new turn
WAIT_CAP = 8 * 3600    # a longer gap before your next prompt means the session was parked, not waiting on you
NOT_TYPED = ("[Request interrupted", "<local-command-", "Caveat:", "<task-notification>", "<bash-std",
             "<system-reminder>")  # user events Claude Code writes itself
# What Claude Code puts on the prompt that starts a scheduled task's run, depending on the version.
SCHEDULED_TAG = "<scheduled-task"
SCHEDULED_TEXT = ("This is an automated run of a scheduled task", "started this run of a scheduled task by hand")
STARTS = ("prompt", "scheduled")
OPENING = 60  # a scheduled run's tag can land just after the prompt that opens its session


# ---------------------------------------------------------------- reading the logs

def kind(e):
    """'prompt' if a person sent it, 'scheduled' if a scheduled task sent it, 'stop' if the agent
    ended its turn, 'agent' for any other agent activity (subagents and tool results included),
    None for everything else."""
    msg = e.get("message") if isinstance(e.get("message"), dict) else {}
    if e.get("type") == "assistant":
        ended = msg.get("stop_reason") in ("end_turn", "stop_sequence") and not e.get("isSidechain")
        return "stop" if ended else "agent"
    if e.get("type") != "user":
        return None
    content = msg.get("content")
    parts = content if isinstance(content, list) else []
    if "toolUseResult" in e or any(isinstance(p, dict) and p.get("type") == "tool_result" for p in parts):
        return "agent"
    if e.get("isSidechain"):
        return None
    origin = e.get("origin") if isinstance(e.get("origin"), dict) else {}
    text = next((p.get("text") for p in parts if isinstance(p, dict) and p.get("type") == "text"), content)
    text = text if isinstance(text, str) else ""
    if (e.get("scheduledTaskId") or origin.get("subkind") == "scheduled-trigger"
            or text.lstrip().startswith(SCHEDULED_TAG) or any(s in text for s in SCHEDULED_TEXT)):
        return "scheduled"
    if e.get("isMeta") or e.get("isCompactSummary"):
        return None
    sender = origin.get("kind") or e.get("turnOrigin")  # newer logs say who sent it
    if sender:
        return "prompt" if sender == "human" else None
    if e.get("promptSource") == "system":
        return None
    return None if text.lstrip().startswith(NOT_TYPED) else "prompt"


def desktop_scheduled_sessions():
    """Log session ids of the Claude desktop app's scheduled-task runs, from the app's own record
    of each session. Reads only those records' ids and whether a scheduled task started them."""
    homes = [os.path.expanduser("~/Library/Application Support/Claude"), os.path.expanduser("~/.config/Claude")]
    if os.environ.get("APPDATA"):
        homes.append(os.path.join(os.environ["APPDATA"], "Claude"))
    ids = set()
    for home in homes:
        for path in glob.glob(os.path.join(home, "claude-code-sessions", "**", "local_*.json"), recursive=True):
            try:
                with open(path, encoding="utf-8") as f:
                    record = json.load(f)
            except (OSError, ValueError):
                continue
            if not isinstance(record, dict) or not record.get("scheduledTaskId"):
                continue
            prior = record.get("priorCliSessionIds")
            for sid in [record.get("cliSessionId")] + (prior if isinstance(prior, list) else []):
                if isinstance(sid, str):
                    ids.add(sid)
    return ids


def parse_time(s):
    try:
        return datetime.fromisoformat(s.replace("Z", "+00:00")).timestamp()
    except (AttributeError, ValueError):
        return None


def read_sessions(root, since):
    """{session id: [(time, kind, permission mode, event id)]} from log files changed since `since`."""
    sessions, seen = defaultdict(list), set()
    for path in sorted(glob.glob(os.path.join(root, "**", "*.jsonl"), recursive=True)):
        if os.path.getmtime(path) < since:
            continue
        with open(path, encoding="utf-8", errors="replace") as f:
            for line in f:
                try:
                    e = json.loads(line)
                except ValueError:
                    continue
                k = kind(e) if isinstance(e, dict) else None
                ts = parse_time(e.get("timestamp")) if k else None
                sid, uid = e.get("sessionId"), e.get("uuid")
                if ts is None or not isinstance(sid, str) or (sid, uid) in seen:
                    continue
                seen.add((sid, uid))
                sessions[sid].append((ts, k, e.get("permissionMode") if k == "prompt" else None, uid))
    return sessions


def opened_by_schedule(events):
    """Whether a scheduled task started this session, going by its log."""
    starts = [ts for ts, k, _, _ in events if k in STARTS]
    return bool(starts) and any(k == "scheduled" and ts <= min(starts) + OPENING for ts, k, _, _ in events)


def split_turns(events, scheduled_session=False):
    """A turn runs from a prompt to the agent's last event before the next prompt. If the agent
    stopped and stayed quiet longer than IDLE before something woke it, the turn ends at the
    stop and what follows is a new turn with no prompt; the quiet stretch counts as nothing.
    A turn is scheduled if a scheduled task started it, or followed on from one that did, or if
    it's in a session a scheduled task started."""
    turns, turn, last, stopped, scheduled = [], None, None, False, scheduled_session
    for ts, k, mode, uid in sorted(events, key=lambda x: (x[0], x[1] not in STARTS)):
        if k in STARTS:
            if turn and k == "prompt":
                turn["next_prompt"] = ts
            scheduled = scheduled_session or k == "scheduled"
            turn = {"id": uid, "start": ts, "end": None, "prompted": k == "prompt", "mode": mode,
                    "next_prompt": None, "scheduled": scheduled}
            turns.append(turn)
            last, stopped = None, False
            continue
        if turn is None or (stopped and ts - last > IDLE):
            turn = {"id": uid, "start": ts, "end": None, "prompted": False, "mode": None,
                    "next_prompt": None, "scheduled": scheduled}
            turns.append(turn)
        turn["end"], last, stopped = ts, ts, k == "stop"
    return turns


# ---------------------------------------------------------------- the numbers

def local_date(ts):
    return datetime.fromtimestamp(ts).date()


def midnight(d):
    return datetime.combine(d, datetime.min.time()).timestamp()


def monday(d):
    return d - timedelta(days=d.weekday())


def bucket(n):
    return "4+" if n >= 4 else str(n)


def share(part, whole):
    return part / whole if whole else None


def daily_peaks(intervals, lo, hi):
    """{local date: most intervals overlapping at any moment that day}, within [lo, hi)."""
    points = []
    for a, b in intervals:
        a, b = max(a, lo), min(b, hi)
        if b > a:
            points += [(a, 1), (b, -1)]
    points.sort()  # at the same instant an end (-1) sorts before a start, so back-to-back isn't overlap
    peaks, n = defaultdict(int), 0
    for (t, step), (t_next, _) in zip(points, points[1:]):
        n += step
        if n and t_next > t:
            d, last = local_date(t), local_date(t_next - 1e-6)
            while d <= last:
                peaks[d] = max(peaks[d], n)
                d += timedelta(days=1)
    return peaks


def analyse(root, days=90, today=None, scheduled_ids=None):
    """The numbers without scheduled tasks. Under "with_scheduled", the same numbers with them,
    or None if no scheduled task ran in the window. `scheduled_ids` are session ids known to be
    scheduled runs; by default, the Claude desktop app's."""
    today = today or date.today()
    first = today - timedelta(days=days - 1)
    lo, hi = midnight(first), midnight(today + timedelta(days=1))
    if scheduled_ids is None:
        scheduled_ids = desktop_scheduled_sessions()

    # A resumed or forked session copies earlier events into its own file, so the same turn can
    # appear in two sessions. Keep one copy of each, the longest (only the original has its subagents).
    turns = {}
    for session, events in read_sessions(root, lo - WAIT_CAP).items():
        whole = session in scheduled_ids or opened_by_schedule(events)
        for t in split_turns(events, whole):
            t["session"], key = session, t["id"] or id(t)
            if key not in turns or (t["end"] or 0) > (turns[key]["end"] or 0):
                turns[key] = t

    in_window = [t for t in turns.values() if t["end"] and t["end"] >= lo and t["start"] < hi]
    scheduled = {t["session"] for t in in_window if t["scheduled"]}
    r = summarise([t for t in turns.values() if not t["scheduled"]], first, today)
    r["scheduled_sessions"] = len(scheduled)
    r["with_scheduled"] = summarise(list(turns.values()), first, today) if scheduled else None
    return r


def summarise(turns, first, today):
    lo, hi = midnight(first), midnight(today + timedelta(days=1))
    recent = midnight(today - timedelta(days=29))  # the benchmark is a one-month peak
    working, waits, prompts, sessions = [], [], [], set()
    for t in turns:
        if t["end"] and t["end"] >= lo and t["start"] < hi:
            sessions.add(t["session"])
        if t["prompted"] and lo <= t["start"] < hi:
            prompts.append((t["start"], t["mode"]))
        if t["end"] is None:
            continue
        working.append((t["start"], t["end"]))
        gap = t["next_prompt"] - t["end"] if t["next_prompt"] else None
        if gap is not None and gap <= WAIT_CAP and lo <= t["end"] < hi:
            waits.append((t["end"], gap))

    peaks = daily_peaks(working, lo, hi)
    day_counts = {b: sum(bucket(p) == b for p in peaks.values()) for b in PEAK_BENCHMARK}

    weeks = {monday(first) + timedelta(weeks=i): 0.0 for i in range((today - monday(first)).days // 7 + 1)}
    for end, gap in waits:
        weeks[monday(local_date(end))] += gap / 3600
    active_weeks = {monday(d) for d in peaks}

    recorded = [(ts, m in AUTO_MODES) for ts, m in prompts if m]
    by_month = defaultdict(list)
    for ts, auto in recorded:
        by_month[local_date(ts).strftime("%Y-%m")].append(auto)
    recent_auto = [auto for ts, auto in recorded if ts >= recent]

    return {
        "first": first, "last": today, "sessions": len(sessions), "prompts": len(prompts),
        "active_days": len(peaks),
        "peak_30": max((p for d, p in peaks.items() if midnight(d) >= recent), default=0),
        "day_counts": day_counts,
        "weekly_wait_hours": weeks,
        "wait_hours_per_week": share(sum(weeks[w] for w in active_weeks), len(active_weeks)),
        "median_wait_minutes": statistics.median(g for _, g in waits) / 60 if waits else None,
        "hours_in_long_waits": sum(g for _, g in waits if g > 3600) / 3600,
        "wait_hours": sum(g for _, g in waits) / 3600,
        "auto_30": share(sum(recent_auto), len(recent_auto)),
        "auto_by_month": {m: share(sum(v), len(v)) for m, v in sorted(by_month.items())},
    }


# ---------------------------------------------------------------- the page

def pct(x):
    return "n/a" if x is None else f"{x:.0%}"


def num(x, unit=""):
    return "n/a" if x is None else f"{x:.0f}{unit}" if x >= 10 else f"{x:.1f}{unit}"


def bars(labels, values, fmt, highlight=None, width=480, height=220, y_max=None, label_every=1):
    """Bars from one baseline, each labeled with its value. `highlight` marks one bar as yours."""
    top, base = 34, height - 24
    band = width / max(len(values), 1)
    w = min(52, band * 0.72)
    vmax = y_max or max([v or 0 for v in values] + [1e-9])
    out = [f'<svg viewBox="0 0 {width} {height}" style="max-width:{width}px" role="img">']
    for i, (label, v) in enumerate(zip(labels, values)):
        x, h = i * band + (band - w) / 2, (base - top) * (v or 0) / vmax
        if h > 0:
            r = min(3, h, w / 2)
            cls = "bar other" if highlight and label != highlight else "bar"
            out.append(f'<path class="{cls}" d="M{x:.1f},{base} V{base - h + r:.1f} Q{x:.1f},{base - h:.1f} '
                       f'{x + r:.1f},{base - h:.1f} H{x + w - r:.1f} Q{x + w:.1f},{base - h:.1f} '
                       f'{x + w:.1f},{base - h + r:.1f} V{base} Z"><title>{html.escape(label)}: {fmt(v)}</title></path>')
        if v:
            out.append(f'<text class="val" x="{x + w / 2:.1f}" y="{base - h - 6:.1f}">{fmt(v)}</text>')
        if label == highlight:
            out.append(f'<text class="you" x="{x + w / 2:.1f}" y="{base - h - 24:.1f}">You</text>')
        if i % label_every == 0:
            out.append(f'<text class="lab" x="{x + w / 2:.1f}" y="{base + 17}">{html.escape(label)}</text>')
    out.append(f'<line class="axis" x1="0" x2="{width}" y1="{base}" y2="{base}"/></svg>')
    return "".join(out)


def where_you_fall(peak):
    if peak == 0:
        return "There was no agent activity on this machine in the last 30 days."
    if peak <= 2:
        return ("That's typical. Of the roughly 55,000 Claude Code developers in our October data, "
                "about 80% peaked at one or two.")
    if peak == 3:
        return ("That's more than most. Of the roughly 55,000 Claude Code developers in our October data, "
                "about 80% peaked at one or two.")
    return ("Few people get there. Of the roughly 55,000 Claude Code developers in our October data, "
            "fewer than 10% reached four or more.")


def logo():
    path = os.path.join(os.path.dirname(os.path.abspath(__file__)), "jellyfish-logo.png")
    if not os.path.exists(path):
        return "<span>Jellyfish</span>"
    with open(path, "rb") as f:
        return f'<img src="data:image/png;base64,{base64.b64encode(f.read()).decode()}" alt="Jellyfish">'


CSS = """
:root { --navy:#0D062B; --purple:#7319F2; --other:#B391F7; --ink:#3B3452; --muted:#6E6787;
  --rule:#E6E0F2; --band:#F4EEFE; }
* { box-sizing:border-box; }
body { margin:0; background:#fff; color:var(--ink);
  font:17px/1.6 Roobert, "Helvetica Neue", Helvetica, Arial, sans-serif; font-variant-numeric:tabular-nums; }
main { max-width:1040px; margin:0 auto; padding:32px 40px 64px; }
.top { display:flex; justify-content:space-between; align-items:center; padding-bottom:20px; border-bottom:1px solid var(--rule); }
.top img { height:26px; display:block; }
.top a { font-size:15px; }
h1 { color:var(--navy); font-size:46px; font-weight:600; line-height:1.08; letter-spacing:-.025em; margin:48px 0 14px; }
h2 { color:var(--navy); font-size:24px; font-weight:600; line-height:1.25; letter-spacing:-.01em; margin:0 0 8px; max-width:30em; }
h3 { color:var(--navy); font-size:15px; font-weight:600; margin:0 0 6px; }
p { margin:0 0 10px; max-width:42em; }
.meta { color:var(--muted); font-size:15px; }
.small { color:var(--muted); font-size:15px; }
.hero { background:var(--band); border-radius:6px; padding:36px 40px 28px; margin:40px 0 56px; }
.hero h2 { font-size:30px; }
.charts { display:grid; grid-template-columns:1fr 1fr; gap:48px; margin-top:32px; }
.pair { display:grid; grid-template-columns:1fr 1fr; gap:56px; padding-top:32px; border-top:1px solid var(--rule); }
.stat { color:var(--navy); font-size:40px; font-weight:600; letter-spacing:-.02em; line-height:1.1; margin:6px 0 10px; }
.stat span { font-size:17px; font-weight:400; color:var(--ink); letter-spacing:0; }
.pair section { display:flex; flex-direction:column; }
.charts > div, .pair section { min-width:0; }
.pair svg { margin-top:auto; padding-top:24px; }
.todo { margin-top:56px; padding-top:32px; border-top:1px solid var(--rule); }
.todo ul { margin:12px 0 16px; padding-left:20px; max-width:42em; } .todo li { margin-bottom:10px; }
svg { width:100%; height:auto; display:block; overflow:visible; }
.bar { fill:var(--purple); } .bar.other { fill:var(--other); } .bar:hover { opacity:.8; }
.val, .you { fill:var(--navy); font-size:13px; text-anchor:middle; } .you { font-weight:600; }
.lab { fill:var(--muted); font-size:12px; text-anchor:middle; }
.axis { stroke:var(--rule); }
a { color:var(--purple); } a:focus-visible, summary:focus-visible { outline:2px solid var(--purple); outline-offset:2px; }
.pick { position:absolute; opacity:0; pointer-events:none; }
#v-all:checked ~ .people, #v-people:checked ~ .all { display:none; }
.switch { display:inline-flex; gap:2px; padding:3px; margin:0 0 14px; border:1px solid var(--rule); border-radius:999px; font-size:15px; }
.switch label { padding:5px 14px; border-radius:999px; color:var(--muted); cursor:pointer; }
.switch label.on { background:var(--navy); color:#fff; } .switch label:not(.on):hover { color:var(--navy); }
.pick:focus-visible ~ .view .switch { outline:2px solid var(--purple); outline-offset:2px; }
details { margin-top:40px; color:var(--muted); font-size:15px; } summary { cursor:pointer; }
details ul { padding-left:20px; max-width:42em; }
@media (max-width:760px) { main { padding:24px 20px; } .charts, .pair { grid-template-columns:1fr; gap:40px; }
  .hero { padding:24px 20px; } h1 { font-size:34px; } }
"""


def switch(on):
    """The two views' labels, with the one being shown marked."""
    labels = [("v-people", "people", "Without scheduled tasks"), ("v-all", "all", "With scheduled tasks")]
    return ('<div class="switch">' + "".join(f'<label for="{i}"{" class=on" if v == on else ""}>{t}</label>'
                                             for i, v, t in labels) + "</div>")


def render(r):
    page = f"""<!DOCTYPE html>
<html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>How many agents can you actually watch?</title><style>{CSS}</style></head><body><main>
<div class="top">{logo()}<a href="{POST_URL}">Botsitting Doesn't Scale</a></div>

<h1>How many agents can you actually watch?</h1>
"""
    n, everything = r["scheduled_sessions"], r["with_scheduled"]
    if everything:
        runs = f"the scheduled tasks in {n:,} session" + ("" if n == 1 else "s")
        page += f"""<input type="radio" name="view" id="v-people" class="pick" checked aria-label="Without scheduled tasks">
<input type="radio" name="view" id="v-all" class="pick" aria-label="With scheduled tasks">
<div class="view people">{switch("people")}{body(r, f", leaving out {runs}")}</div>
<div class="view all">{switch("all")}{body(everything, f", counting {runs}", " counting scheduled tasks")}</div>
"""
    else:
        page += body(r)
    scheduled_note = ("The toggle at the top adds them back." if everything
                      else "There were none on this computer in this period.")
    return page + f"""
<details><summary>What this report can't see, and how it counts</summary>
<ul>
<li>It only sees this computer. Sessions on another machine, a remote box or in the cloud aren't here, so your real peak may be higher.</li>
<li>Claude Code deletes logs after 30 days by default, so older weeks may be empty.</li>
<li>A prompt sent by a script on this computer looks like one you typed.</li>
<li>Scheduled tasks run with nobody watching, so the main numbers leave out every session a scheduled task started,
and any turn a scheduled task kicked off in another session. {scheduled_note}</li>
<li>A turn runs from your prompt to the agent's last action before your next one. Sessions working at once is the most
turns in progress at the same moment. A gap of more than {WAIT_CAP // 3600} hours before your next prompt counts as a
parked session, so it isn't counted as waiting.</li>
<li>The October and April to September figures come from Claude Code telemetry across all of each developer's machines,
so they're measured a little differently from yours.</li>
</ul></details>
</main></body></html>
"""


def body(r, which="", counting=""):
    """One view of the report: the numbers in `r`. `which` and `counting` say what it includes."""
    peak, days = r["peak_30"], r["active_days"]
    day_share = [share(r["day_counts"][b], days) for b in PEAK_BENCHMARK]
    y_max = max([v or 0 for v in day_share] + list(PEAK_BENCHMARK.values()))
    weeks, months = r["weekly_wait_hours"], r["auto_by_month"]
    sessions = "session" if peak == 1 else "sessions"
    return f"""<p class="meta">From the Claude Code logs on this computer, {r['first']:%B} {r['first'].day} to {r['last']:%B} {r['last'].day}, {r['last'].year}:
{r['sessions']:,} sessions and {r['prompts']:,} prompts{which}. This report was made on your machine and nothing was sent anywhere.</p>

<section class="hero">
<h2>At your busiest in the last 30 days, you had {peak} {sessions} working at once{counting}.</h2>
<p>{where_you_fall(peak)}</p>
<div class="charts">
 <div><h3>Claude Code developers by their peak, October 2026</h3>
  {bars(list(PEAK_BENCHMARK), list(PEAK_BENCHMARK.values()), pct, highlight=bucket(peak) if peak else None, y_max=y_max)}</div>
 <div><h3>Your {days} active days by that day's peak</h3>
  {bars(list(PEAK_BENCHMARK), day_share, pct, y_max=y_max)}
  <p class="small">Your busiest moment can be one unusual afternoon. This shows what an ordinary day looks like.</p></div>
</div></section>

<div class="pair">
<section>
<h2>Waiting on you</h2>
<div class="stat">{num(r['wait_hours_per_week'])} <span>hours a week</span></div>
<p class="small">The time between an agent finishing and your next prompt in that session. Your median wait was
{num(r['median_wait_minutes'], ' minutes')}, but waits over an hour, usually a meeting or lunch, make up
{num(r['hours_in_long_waits'])} of the {num(r['wait_hours'])} hours. Two agents waiting at the same time count twice.</p>
{bars([f"{w:%b} {w.day}" for w in weeks], list(weeks.values()), num, label_every=2)}
</section>
<section>
<h2>Edits you let the agent approve</h2>
<div class="stat">{pct(r['auto_30'])} <span>of your prompts in the last 30 days</span></div>
<p class="small">Prompts sent in accept-edits, auto or bypass-permissions mode. Among about 10,000 Claude Code developers,
the share who let the agent approve every edit went from {pct(AUTO_BENCHMARK[0])} in April 2026 to {pct(AUTO_BENCHMARK[1])}
in September. That number counts people and yours counts prompts, so compare them loosely.</p>
{bars([datetime.strptime(m, "%Y-%m").strftime("%b") for m in months], list(months.values()), pct)}
</section>
</div>

<section class="todo">
<h2>What to do about it</h2>
<ul>
<li>If you peak at one or two sessions, you're like most developers, and adding sessions probably won't change that.
The limit is how much you can keep track of.</li>
<li>So spend your attention before the agent starts. A clear definition of done, whether that's a ticket, a spec or a
failing test, means less watching while it works and less checking afterward.</li>
<li>High waiting hours mean finished work is sitting in a queue for you. More sessions will make that queue longer.</li>
</ul>
<p>The numbers and the reasoning behind them are in <a href="{POST_URL}">Botsitting Doesn't Scale</a>.</p>
</section>
"""


def main():
    ap = argparse.ArgumentParser(description="How many coding agents can you actually watch?")
    ap.add_argument("--days", type=int, default=90, help="how far back to look (default 90)")
    ap.add_argument("--out", default=os.path.join(tempfile.gettempdir(), "agent-attention.html"))
    ap.add_argument("--logs", default=os.path.join(os.environ.get("CLAUDE_CONFIG_DIR", os.path.expanduser("~/.claude")), "projects"),
                    help="Claude Code's log folder (default ~/.claude/projects)")
    a = ap.parse_args()
    if not os.path.isdir(a.logs):
        raise SystemExit(f"No Claude Code logs at {a.logs}")
    r = analyse(a.logs, a.days)
    with open(a.out, "w") as f:
        f.write(render(r))
    everything = r["with_scheduled"]
    print(f"Most sessions working at once, last 30 days: {r['peak_30']}"
          + (f" ({everything['peak_30']} counting scheduled tasks)" if everything else ""))
    print("Active days by peak: " + ", ".join(f"{b}: {n}" for b, n in r["day_counts"].items()))
    print(f"Agents waiting on you: {num(r['wait_hours_per_week'])} hours a week, "
          f"median {num(r['median_wait_minutes'], ' min')}")
    print(f"Prompts with edits auto-approved, last 30 days: {pct(r['auto_30'])}")
    n = r["scheduled_sessions"]
    print(f"Sessions with scheduled tasks left out of these numbers: {n}" + (" (the report can add them back)" if n else ""))
    print(f"Report: {a.out}")
    webbrowser.open("file://" + os.path.abspath(a.out))


if __name__ == "__main__":
    main()
