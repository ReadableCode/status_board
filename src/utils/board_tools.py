# %%
# Imports #

import re

from rich.text import Text
from utils.statusboard_tools import (
    ANSI_ESCAPE,
    SUB_DRAFTS,
    SUB_NOT_READY,
    SUB_OPEN,
    SUB_READY,
)

# %%
# Variables #

# Percent full at which a meter, and the disk behind it, turns amber then red
WARN_PERCENT, BAD_PERCENT = 85, 93
# Row order of a context's PRs: what waits on me first
PR_ORDER = (SUB_READY, SUB_NOT_READY, SUB_OPEN, SUB_DRAFTS)
# A script's own terminal colors, by ANSI number (normal and bright) -> the board's states
ANSI_STATES = {1: "bad", 9: "bad", 2: "ok", 10: "ok", 3: "warn", 11: "warn"}
# Deploy report lines that only describe the box, shown when they say "missing"
DEPLOY_FACTS = ("host", "timezone", "docker", "root filesystem")
# Chip wording for problems that are counted across a context's machines
COUNTED = {"jobs": "job{s} failed", "sites": "site{s} down", "deploys": "deploy problem{s}"}


# %%
# Bars: what a context is made of #


def new_bar(kind, name, panels=()):
    return {"kind": kind, "name": name, "panels": list(panels)}


def context_bars(panels):
    """
    The bars of one context, top to bottom: its pull requests, its Claude
    logins, one bar per machine in the order the config first names it, then
    the sites that sit on no machine. A bar lists the panels that feed it, so
    a cron panel and a sites panel about the same machine share one bar, and
    one sites panel can feed several. ``first_bar`` names the topmost bar of
    each panel, the one that spells out its error when the fetch fails.
    """
    pull_requests, sites = new_bar("prs", "pull requests"), new_bar("sites", "sites")
    claude, machines = [], {}
    for panel in panels:
        if panel["type"] in ("github_prs", "bitbucket_prs"):
            pull_requests["panels"].append(panel)
        elif panel["type"] == "claude_usage":
            claude.append(new_bar("claude", "claude", [panel]))
        elif panel["type"] == "http_checks":
            names = dict.fromkeys(site.get("machine") for site in panel["sites"])
            for name in names:
                bar = machines.setdefault(name, new_bar("machine", name)) if name else sites
                bar["panels"].append(panel)
        else:
            name = panel.get("machine") or panel["host"]
            machines.setdefault(name, new_bar("machine", name))["panels"].append(panel)
    bars = [bar for bar in (pull_requests, *claude, *machines.values(), sites) if bar["panels"]]
    first_bar: dict = {}
    for bar in bars:
        for panel in bar["panels"]:
            first_bar.setdefault(panel["name"], bar["name"])
        bar["first_bar"] = first_bar
    return bars


def ready_results(bar, results, *types):
    """The (panel, result) pairs of a bar that have arrived and worked, optionally of these panel types only."""
    pairs = [(panel, results.get(panel["name"])) for panel in bar["panels"] if not types or panel["type"] in types]
    return [(panel, result) for panel, result in pairs if result is not None and result.ok]


def bar_sites(bar, results):
    """The site rows that belong on this bar, down sites first."""
    machine = bar["name"] if bar["kind"] == "machine" else None
    rows = [row for _, result in ready_results(bar, results, "http_checks") for row in result.body]
    return sorted((row for row in rows if row["machine"] == machine), key=lambda row: row["up"])


def bar_prs(bar, results):
    """Every PR row of the context, what waits on me first."""
    rows = [row for _, result in ready_results(bar, results) for row in result.body]
    return sorted(rows, key=lambda row: PR_ORDER.index(row["subgroup"]))


# %%
# Reading a cron board #


def job_columns(header):
    """The start of each header column; columns are separated by two or more spaces."""
    return [match.start() for match in re.finditer(r"\S+(?: \S+)*", header)]


def ansi_state(span):
    """The state a span of a script's output stands for, read from the color the script gave it, else None."""
    color = getattr(span.style, "color", None)
    return ANSI_STATES.get(color.number) if color is not None else None


def dot_state(badge):
    return next(filter(None, map(ansi_state, badge.spans)), "dim")


def trimmed(cell):
    """A table cell without the blanks around it, its colors kept."""
    start = len(cell.plain) - len(cell.plain.lstrip())
    return cell[start:max(len(cell.plain.rstrip()), start + 1)]


def compact_age(age):
    """The leading unit of an age: "6d21h ago" -> "6d"."""
    match = re.match(r"\d+[a-z]", age)
    return match.group(0) if match else age


def parse_jobs(output, alert_pattern, log_link=None):
    """
    Read a cron board: a header line ``STATUS  JOB  LAST  RUNS  INFO`` and
    under it one aligned row per job, starting with a dot. Returns
    ``{"notes": [Text], "jobs": [...]}``. A job row matching alert_pattern
    has failed; any other keeps the state its own dot color stands for.
    ``token`` is what log_link captures on that row (None = not clickable).
    ``notes`` are the lines that are neither a job nor the board's title
    (first line) or tally (last line), so nothing the script says is lost.
    Without a header there are no jobs and every line is a note.
    """
    lines = [line for line in Text.from_ansi(output).split("\n") if line.plain.strip()]
    header = next((index for index, line in enumerate(lines) if line.plain.startswith("STATUS ")), None)
    if header is None:
        return {"notes": lines, "jobs": []}
    columns = job_columns(lines[header].plain)
    if len(columns) != 5:
        return {"notes": lines, "jobs": []}
    alert = re.compile(alert_pattern)
    token = re.compile(log_link["pattern"]) if log_link else None
    jobs, notes = [], lines[1:header]
    for index, line in enumerate(lines[header + 1:], header + 1):
        if not re.match(r"[●○] ", line.plain):
            if index < len(lines) - 1:
                notes.append(line)
            continue
        cells = [line[start:end] for start, end in zip(columns, [*columns[1:], max(len(line), columns[-1] + 1)])]
        match = token.search(line.plain) if token else None
        jobs.append({
            "state": "bad" if alert.search(line.plain) else dot_state(line[0:1]),
            "name": cells[1].plain.strip(),
            "age": compact_age(cells[2].plain.strip()),
            "runs": trimmed(cells[3]),
            "info": cells[4].plain.strip(),
            "token": match.group(1) if match else None,
        })
    return {"notes": notes, "jobs": jobs}


# %%
# Reading a deploy report #


def split_report_line(line):
    """``repo app     main at 1a2b3c4, wants main`` -> ("repo", "app", "main at 1a2b3c4, wants main")."""
    named = re.match(r"(repo|env|database|containers) (\S+)\s+(.*)", line)
    if named:
        return named.groups()
    label, _, value = line.partition("  ")
    return label.strip(), None, value.strip()


def parse_deploys(output):
    """
    Read a deploy report, one ``label  value`` line per check. ``repo <name>``
    gives the commit deployed, ``database <name>`` the database it uses (last
    word), ``N running`` counts containers and ``ok ...`` is a passed check.
    Whatever says anything else is a problem: a checkout off its branch, no
    container running, something missing, or a line this does not know.
    Returns ``{"repos": [{name, commit, database}], "containers", "passed",
    "problems": [str]}``, repos with a database first.
    """
    repos: dict = {}
    containers, passed, problems = 0, 0, []
    for line in ANSI_ESCAPE.sub("", output).splitlines():
        if not line.strip():
            continue
        label, name, value = split_report_line(line)
        checkout = re.fullmatch(r"(\S+) at (\w+), wants (\S+)", value) if label == "repo" else None
        running = re.fullmatch(r"(\d+) running", value)
        if checkout:
            repos[name] = {"name": name, "commit": checkout[2], "database": None}
            good = checkout[1] == checkout[3]
        elif label == "database" and name in repos and "WARNING" not in value:
            repos[name]["database"] = value.split()[-1] if value else None
            good = bool(value)
        elif running:
            containers += int(running[1])
            good = running[1] != "0"
        elif re.match(r"ok\b", value):
            passed += 1
            good = True
        else:
            good = label in DEPLOY_FACTS and "missing" not in value.lower()
        if not good:
            problems.append(re.sub(r"\s{2,}", " ", line.strip()))
    ordered = sorted(repos.values(), key=lambda repo: repo["database"] is None)
    return {"repos": ordered, "containers": containers, "passed": passed, "problems": problems}


# %%
# Problems: what turns a dot or a chip red #


def percent_state(fraction):
    """A meter's state, judged on the whole percent it shows."""
    percent = round(fraction * 100)
    return "bad" if percent >= BAD_PERCENT else "warn" if percent >= WARN_PERCENT else "ok"


def disk_fraction(disk):
    return disk["used_kb"] / (disk["total_kb"] or 1)


def problem(state, kind, text="", count=1):
    return {"state": state, "kind": kind, "text": text, "count": count}


def panel_shows(panel):
    """What a panel puts on the board, in the word its rows are labeled with."""
    if panel["type"] != "ssh_command":
        return {"http_checks": "sites", "claude_usage": "usage"}.get(panel["type"], "PRs")
    if not panel.get("command"):
        return "meters"
    return {"jobs": "crons", "deploys": "deploys"}.get(panel.get("view"), "output")


def error_text(bar, panel):
    """The chip for a panel that brought nothing back: which machine, and what of it is missing."""
    if panel["type"] == "ssh_command":
        return f"{bar['name']} {panel_shows(panel)} not loaded"
    return "sites not checked" if panel["type"] == "http_checks" else f"{bar['name']} not loaded"


def command_problems(bar, panel, result):
    """What an ssh_command panel's own output has to complain about."""
    view = panel.get("view", "text")
    if not panel.get("command"):
        return []
    if view == "jobs":
        jobs = parse_jobs(result.body, panel["alert_pattern"], panel.get("log_link"))["jobs"]
        if not jobs:
            return [problem("warn", "nojobs", f"no jobs listed on {bar['name']}")]
        failed = sum(job["state"] == "bad" for job in jobs)
        return [problem("bad", "jobs", count=failed)] if failed else []
    if view == "deploys":
        problems = parse_deploys(result.body)["problems"]
        return [problem("warn", "deploys", count=len(problems))] if problems else []
    return [problem("bad", "alert", f"alert on {bar['name']}")] if result.alert else []


def bar_problems(bar, results):
    """Everything wrong on one bar, as ``{state, kind, text, count}`` with state bad or warn."""
    found = []
    for panel in bar["panels"]:
        result = results.get(panel["name"])
        if result is None:
            continue
        if not result.ok:
            found.append(problem("bad", "error", error_text(bar, panel)))
        elif panel["type"] == "ssh_command":
            found += command_problems(bar, panel, result)
            if panel.get("host_stats") and result.stats is None:
                found.append(problem("warn", "meters", f"no meters from {bar['name']}"))
            for disk in (result.stats or {}).get("disks", []):
                state = percent_state(disk_fraction(disk))
                if state != "ok":
                    found.append(problem(state, "disk", f"{bar['name']} disk {disk_fraction(disk):.0%}"))
        elif panel["type"] == "claude_usage" and result.alert:
            found.append(problem("bad", "claude", "claude limit reached"))
        elif result.kind == "links" and any(row["badge"] == "✏" for row in result.body):
            found.append(problem("bad", "review", "unsubmitted review"))
    down = sum(not row["up"] for row in bar_sites(bar, results))
    if down:
        found.append(problem("bad", "sites", count=down))
    return found


def context_chips(bars, results):
    """
    The chips on a context's band, red before amber: jobs, sites and deploy
    problems as one count each, everything else by name. A lone machine's
    disk needs no name.
    """
    found = [entry for bar in bars for entry in bar_problems(bar, results)]
    metered = [bar for bar in bars if any(panel.get("host_stats") for panel in bar["panels"])]
    chips = []
    for kind, wording in COUNTED.items():
        counts = [entry for entry in found if entry["kind"] == kind]
        if counts:
            total = sum(entry["count"] for entry in counts)
            chips.append((counts[0]["state"], f"{total} {wording.format(s='' if total == 1 else 's')}"))
    for entry in found:
        if entry["kind"] not in COUNTED:
            text = entry["text"]
            if entry["kind"] == "disk" and len(metered) == 1:
                text = text.removeprefix(f"{metered[0]['name']} ")
            chips.append((entry["state"], text))
    return sorted(dict.fromkeys(chips), key=lambda chip: chip[0] != "bad")


def bar_state(bar, results):
    """A bar's dot: its worst problem, dim until something has come back."""
    if all(results.get(panel["name"]) is None for panel in bar["panels"]):
        return "dim"
    states = {entry["state"] for entry in bar_problems(bar, results)}
    return "bad" if "bad" in states else "warn" if "warn" in states else "ok"


# %%
# Counts #


def pr_counts(rows):
    """The PR bar's counts: always how many wait on me, then whatever else is not zero."""
    def count(subgroup):
        return sum(row["subgroup"] == subgroup for row in rows)

    drafts = count(SUB_DRAFTS)
    parts = [f"{count(SUB_READY)} waiting on you"]
    if count(SUB_NOT_READY):
        parts.append(f"{count(SUB_NOT_READY)} waiting on others")
    if count(SUB_OPEN):
        parts.append(f"{count(SUB_OPEN)} of yours open")
    if drafts:
        parts.append(f"{drafts} draft{'' if drafts == 1 else 's'} of yours")
    return parts


# %%
