# %%
# Imports #

import re
import textwrap
import time
from datetime import datetime, timezone

from readable_utils.design_tokens import (
    AMBER_BRIGHT,
    BG,
    INK,
    INK_2,
    MUTED,
    SURFACE_2,
)
from rich.measure import Measurement
from rich.style import Style
from rich.text import Text
from utils.board_tools import (
    ansi_state,
    bar_prs,
    bar_sites,
    bar_state,
    context_chips,
    disk_fraction,
    panel_shows,
    parse_deploys,
    parse_jobs,
    percent_state,
    pr_counts,
    ready_results,
)
from utils.statusboard_tools import (
    claude_plan_label,
    claude_spend,
    claude_usage_limits,
    compact_count,
)

# %%
# Variables #

OK_COLOR, RED = "#3f9a52", "#ff5f6d"
METER_EMPTY = "#2b3648"
STATE_STYLES = {"ok": OK_COLOR, "warn": f"bold {AMBER_BRIGHT}", "bad": f"bold {RED}", "dim": MUTED}
CHIP_STYLES = {"warn": f"bold {BG} on {AMBER_BRIGHT}", "bad": f"bold {BG} on {RED}"}
# A script's own terminal colors, redrawn in the board's
ANSI_COLORS = {"ok": OK_COLOR, "warn": AMBER_BRIGHT, "bad": RED}

# From this width up a bar is one line: name, then meters, then counts, with
# every bar's meters starting in the same column. Below it they stack.
WIDE = 150
HEAD_WIDTH = 50
LABEL_WIDTH = 8
# A cron board this short keeps every job's history and info in view
SHORT_BOARD = 8
SITE_COLUMNS = 2
# A PR title squeezed below this moves its checks and author to a second line
TITLE_MIN = 40

# How each PR check column state is drawn: the mark and its style.
CHECK_MARKS = {
    "pass": ("✓", "bold green"),
    "fail": ("✗", "bold red"),
    "pending": ("⧗", "yellow"),
    "none": ("–", "dim"),
    "hidden": ("?", "dim"),
    "ignored": ("ignored", "dim"),
}


# %%
# Layout kit: every block is a list of one-line Texts #


def line(*parts):
    """One Text from strings, (string, style) pairs and Texts."""
    text = Text(no_wrap=True)
    for part in parts:
        if isinstance(part, Text):
            text.append_text(part)
        elif isinstance(part, tuple):
            text.append(*part)
        else:
            text.append(part)
    return text


def fit(text, width):
    """Pad or shorten to exactly this many cells; a cut shows as an ellipsis."""
    text = text.copy()
    if text.cell_len > width:
        text.truncate(max(width, 0), overflow="ellipsis")
    text.append(" " * (width - text.cell_len))
    return text


def flow(pieces, width, gap=3):
    """Lay pieces left to right, starting a new line whenever the next one does not fit."""
    lines, current = [], Text(no_wrap=True)
    for piece in pieces:
        if current.cell_len and current.cell_len + gap + piece.cell_len > width:
            lines.append(current)
            current = Text(no_wrap=True)
        if current.cell_len:
            current.append(" " * gap)
        current.append_text(piece)
    return [*lines, current] if current.cell_len else lines


def columns(cells, count, gap):
    """
    Cells in this many columns, filled downward like ls, each column as wide
    as its widest cell. A cell is a (left, right) pair, right-aligned apart.
    """
    rows = -(-len(cells) // count)
    blocks = [cells[start:start + rows] for start in range(0, len(cells), rows)]
    widths = [max(left.cell_len + right.cell_len + 1 for left, right in block) for block in blocks]
    lines = []
    for index in range(rows):
        text = Text(no_wrap=True)
        for number, (block, width) in enumerate(zip(blocks, widths)):
            if index >= len(block):
                continue
            left, right = block[index]
            text.append(" " * (gap if number else 0))
            text.append_text(line(fit(left, width - right.cell_len), right))
        lines.append(text)
    return lines


def grid(cells, width, gap=3):
    """The cells in as many columns as the width holds."""
    best = columns(cells, 1, gap)
    for count in range(2, len(cells) + 1):
        lines = columns(cells, count, gap)
        if max(text.cell_len for text in lines) > width:
            break
        best = lines
    return best


def wrap(message, width, style):
    """A message in full, over as many lines as it takes."""
    return [Text(part, style=style, no_wrap=True)
            for part in textwrap.wrap(re.sub(r"\s+", " ", message), max(width, 10))]


def blend(color, share, base=BG):
    """This much of a color over the board's background."""
    pairs = zip(*[[int(value[start:start + 2], 16) for start in (1, 3, 5)] for value in (color, base)])
    return "#" + "".join(f"{round(top * share + under * (1 - share)):02x}" for top, under in pairs)


def dot(state):
    return ("● ", STATE_STYLES[state])


def recolor(text):
    """A slice of a script's output with its terminal colors redrawn in the board's."""
    copy = Text(text.plain, no_wrap=True)
    for span in text.spans:
        color = ANSI_COLORS.get(ansi_state(span), MUTED if getattr(span.style, "dim", None) else "")
        copy.stylize(color, span.start, span.end)
    copy.rstrip()
    return copy


def click_style(action, *arguments):
    """An underlined in-app link: Textual runs the action when it is clicked."""
    called = ", ".join(repr(argument) for argument in arguments)
    return Style(underline=True, color=INK, meta={"@click": f"app.{action}({called})"})


def link_style(url, browser=None, tui=False):
    """
    The style that makes text a link. Inside the TUI Textual owns the mouse,
    so the click goes through app.action_open_link, which is also what honors
    the panel's browser. --once emits a plain OSC 8 hyperlink.
    """
    if tui:
        return click_style("open_link", url, browser)
    return Style(underline=True, color=INK, link=url)


# %%
# Meters #


def meter(label, fraction, tail="", tail_style=None, width=8):
    """
    ``disk ██████░░ 80%  12G left``: green, amber or red by how full it is.
    Only a full 100% draws a full bar.
    """
    state = percent_state(fraction)
    percent = round(fraction * 100)
    filled = width if percent >= 100 else min(max(1, round(fraction * width)), width - 1) if percent else 0
    style = INK if state == "ok" else STATE_STYLES[state]
    text = line((f"{label} ", MUTED), ("█" * filled, STATE_STYLES[state]), ("░" * (width - filled), METER_EMPTY),
                (f"{percent:>4}%", style))
    if tail:
        text.append(tail, style=tail_style or (MUTED if state == "ok" else STATE_STYLES[state]))
    return text


def size_text(kilobytes):
    gigabytes = kilobytes / 1048576
    return f"{gigabytes / 1024:.1f}T" if gigabytes >= 1000 else f"{gigabytes:.0f}G"


def machine_meters(stats):
    """A machine's meters: cpu (5-minute load over cores) and memory, then one per physical drive."""
    if not stats:
        return [Text("meters unavailable", style=MUTED)]
    pieces = [line(
        meter("cpu", stats["load"][1] / (stats["cpus"] or 1), width=6), "  ",
        meter("mem", stats["mem_used_mb"] / (stats["mem_total_mb"] or 1), width=6),
    )]
    for disk in stats["disks"]:
        piece = meter("disk", disk_fraction(disk), f"{size_text(disk['total_kb'] - disk['used_kb']):>6} left")
        if disk["label"] != "/":
            piece.append(f" {disk['label'].rstrip('/').rsplit('/', 1)[-1]}", style=MUTED)
        pieces.append(piece)
    return pieces


def reset_time(resets_at, now=None):
    """When a limit resets, in this machine's zone: the clock time today, the weekday this week, else the date."""
    if resets_at is None:
        return ""
    now = now or datetime.now(timezone.utc)
    local = resets_at.astimezone()
    if resets_at <= now:
        return "now"
    if local.date() == now.astimezone().date():
        return local.strftime("%H:%M")
    return local.strftime("%a %H:%M" if (resets_at - now).days < 6 else "%a %m-%d %H:%M")


def claude_parts(report, now=None):
    """
    What a claude bar says: (about, pieces). On a claude.ai plan, a meter per
    limit with its reset (said once when they all reset together) and usage
    credits when they are on. On Bedrock, which has no allowance to meter,
    the model and that host's token tally for today and the last 7 days.
    """
    if report["mode"] == "bedrock":
        about = f"bedrock on {report['host']}" if report.get("host") else "bedrock"
        model = " · ".join(filter(None, (report.get("model"), report.get("region"))))
        pieces = [Text(model, style=MUTED)] if model else []
        for label, key in (("today", "today"), ("7 days", "week")):
            tally = report["tokens"][key]
            pieces.append(line(
                (f"{label} ", MUTED), (f"{compact_count(tally['output'])} out", INK),
                (f" · {tally['turns']} turns · {compact_count(tally['input'])} in"
                 f" · {compact_count(tally['cache_read'])} cache read"
                 f" · {compact_count(tally['cache_write'])} cache write", MUTED),
            ))
        return about, pieces
    usage = report.get("usage") or {}
    limits, spend = claude_usage_limits(usage), claude_spend(usage)
    about = claude_plan_label(report)
    resets = [reset_time(limit["resets_at"], now) for limit in limits]
    together = len(set(resets)) == 1 and bool(resets[0])
    if together:
        about += f" · resets {resets[0]}"
    pieces = [
        meter(limit["label"], limit["percent"] / 100, f" resets {reset}" if reset and not together else "", MUTED, 10)
        for limit, reset in zip(limits, resets)
    ]
    if spend:
        amount = f"{spend['used']} of {spend['limit']}" if spend["limit"] else f"{spend['used']} spent"
        pieces.append(meter(spend["label"], spend["percent"] / 100, f"  {amount}", MUTED, 10))
    return about, pieces or [Text("no plan limits reported", style=MUTED)]


# %%
# Rows under a bar #


def job_name(job, panel, tui):
    """A job's name, opening its log in the TUI when the panel has a log_link."""
    text = Text(job["name"], style=STATE_STYLES["bad"] if job["state"] == "bad" else MUTED
                if job["state"] == "dim" else INK_2)
    if tui and job["token"]:
        text.stylize(Style(meta={"@click": f"app.view_log({panel['name']!r}, {job['token']!r})"}))
    return text


def job_rows(panel, result, width, tui=False):
    """
    A cron board: failed jobs first, each with its age, history and message,
    then the rest as a grid of name and age. A short board keeps a line per
    job throughout. The script's own notes lead.
    """
    board = parse_jobs(result.body, panel["alert_pattern"], panel.get("log_link"))
    jobs = board["jobs"]
    failed = [job for job in jobs if job["state"] == "bad"]
    rest = [job for job in jobs if job["state"] != "bad"]
    detailed = failed + rest if len(jobs) <= SHORT_BOARD else failed
    lines = flow([recolor(note) for note in board["notes"]], width) if jobs else [recolor(n) for n in board["notes"]]
    name_width = max((len(job["name"]) for job in detailed), default=0)
    runs_width = max((len(job["runs"]) for job in detailed), default=0)
    for job in detailed:
        row = line(
            dot(job["state"]), job_name(job, panel, tui), " " * (name_width - len(job["name"])),
            (f" {job['age']:>4}  ", INK_2 if job["state"] == "bad" else MUTED),
            " " * (runs_width - len(job["runs"])), recolor(job["runs"]),
        )
        if row.cell_len + 2 + len(job["info"]) <= width:
            lines.append(line(row, (f"  {job['info']}", MUTED)))
        else:
            lines += [row, *[line("  ", text) for text in wrap(job["info"], width - 2, MUTED)]]
    if len(detailed) < len(jobs):
        cells = [(line(dot(job["state"]), job_name(job, panel, tui)), Text(job["age"], style=MUTED)) for job in rest]
        lines += grid(cells, width)
    return lines


def site_cell(row, widths, browser, tui):
    """One site: dot, name, response time, ip:port, domain. Each address that opens the site is its own link."""
    style = INK_2 if row["up"] else STATE_STYLES["bad"]
    text = line(
        dot("ok" if row["up"] else "bad"), (row["name"].ljust(widths["name"]), style),
        (f" {row['status']:>{widths['status']}}", MUTED if row["up"] else style),
    )
    for key, url in (("endpoint", row["ip_url"]), ("domain", row["url"])):
        value = row[key] or ""
        if widths[key]:
            # pad outside the link so the underline stops with the address
            text.append_text(line("  ", (value, link_style(url, browser, tui) if value and url else MUTED),
                                  " " * (widths[key] - len(value))))
    return text


def site_block(rows, browser, tui):
    """Site rows as one column with their fields aligned."""
    widths = {key: max(len(row[key] or "") for row in rows) for key in ("name", "status", "endpoint", "domain")}
    return [site_cell(row, widths, browser, tui) for row in rows]


def site_column(rows, width, browser, tui):
    """
    One site per line, with curl's reason after a down one. A reason that
    does not fit goes below its site, and where not even the sites fit, each
    puts its addresses on a second line.
    """
    block = site_block(rows, browser, tui)
    stacked = max(cell.cell_len for cell in block) > width
    lines = []
    for row, cell in zip(rows, block):
        if stacked:
            lines += site_block([dict(row, endpoint=None, domain=None)], browser, tui)
            addresses = [Text(row[key], style=link_style(url, browser, tui) if url else MUTED)
                         for key, url in (("endpoint", row["ip_url"]), ("domain", row["url"])) if row[key]]
            lines += [line("  ", text) for text in flow(addresses, width - 2, 2)]
        else:
            lines.append(cell)
        reason = row["reason"] or ""
        if reason and not stacked and cell.cell_len + 2 + len(reason) <= width:
            lines[-1].append(f"  {reason}", style=RED)
        else:
            lines += [line("  ", text) for text in wrap(reason, width - 2, RED)]
    return lines


def site_rows(rows, width, browser=None, tui=False):
    """A machine's sites: those with an error to read first, one per line, then the rest in two columns if they fit."""
    explained = [row for row in rows if row["reason"]]
    plain = [row for row in rows if not row["reason"]]
    lines = site_column(explained, width, browser, tui) if explained else []
    size = -(-len(plain) // SITE_COLUMNS)
    if len(plain) >= SITE_COLUMNS:
        blocks = [site_block(plain[start:start + size], browser, tui) for start in range(0, len(plain), size)]
        joined = [Text(" " * 4).join([block[index] for block in blocks if index < len(block)])
                  for index in range(size)]
        if max(text.cell_len for text in joined) <= width:
            return lines + joined
    return lines + (site_column(plain, width, browser, tui) if plain else [])


def deploy_rows(result, width):
    """A deploy report on one line: each repo's commit and database, then the totals. Problems get their own lines."""
    report = parse_deploys(result.body)
    lines = [text for entry in report["problems"] for text in wrap(entry, width, STATE_STYLES["warn"])]
    pieces = []
    for repo in report["repos"]:
        database = f" db {repo['database']}" if repo["database"] else ""
        pieces.append(line((f"{repo['name']} ", INK_2), (repo["commit"], INK_2), (database, MUTED)))
    pieces.append(Text(f"{report['containers']} containers up · {report['passed']} checks ok", style=MUTED))
    return lines + flow(pieces, width)


def mark_log_links(text, log_link, panel_name):
    """Make the job tokens in plain command output clickable: every first-group match of log_link's pattern."""
    for match in re.compile(log_link["pattern"], re.MULTILINE).finditer(text.plain):
        text.stylize(click_style("view_log", panel_name, match.group(1)), *match.span(1))
    return text


def output_rows(panel, result, tui=False):
    """A command's output as it came, its alert_pattern lines in red."""
    text = Text.from_ansi(result.body or "(no output)")
    if tui and panel.get("log_link"):
        mark_log_links(text, panel["log_link"], panel["name"])
    lines = list(text.split("\n", allow_blank=True))
    alert = re.compile(panel["alert_pattern"]) if panel.get("alert_pattern") else None
    for row in lines:
        if alert and alert.search(row.plain):
            row.stylize(STATE_STYLES["bad"])
    return lines


def checks_text(checks):
    """The check columns of one PR row: "lint ✓  tests ✓  sonar ✗", the same three on every row so they line up."""
    text = Text(no_wrap=True)
    for index, (slot, state) in enumerate(checks["slots"]):
        mark, style = CHECK_MARKS[state]
        text.append_text(line("  " if index else "", (f"{slot} ", "dim"), (mark, style)))
    return text


def checks_tail(checks):
    """What follows a PR's author and age when its checks have something to say."""
    text = Text(no_wrap=True)
    if checks["red"]:
        text.append(f" · red: {', '.join(checks['red'])}", style=RED)
    if checks["ignored"]:
        text.append(f" · ignored: {', '.join(checks['ignored'])}", style=MUTED)
    if checks["hidden"]:
        text.append(" · checks not visible to token", style=MUTED)
    return text


def pr_rows(pairs, width, tui=False):
    """
    One line per PR: badge, repo#number, title (the link), check columns,
    author, age and note. ``pairs`` are (row, browser). When a title would be
    squeezed too short, everything after it moves to a second line.
    """
    ref_width = max((len(row["ref"]) for row, _ in pairs), default=0)
    checks = [checks_text(row["checks"]) if row["checks"] else Text() for row, _ in pairs]
    checks_width = max((text.cell_len for text in checks), default=0)
    notes = [line((row["meta"], MUTED), checks_tail(row["checks"]) if row["checks"] else "") for row, _ in pairs]
    gap = 3 if checks_width else 0
    title_width = max((Text(row["title"]).cell_len for row, _ in pairs), default=0)
    room = width - 3 - ref_width - 2 - 3 - checks_width - gap - max((note.cell_len for note in notes), default=0)
    stacked = room < min(TITLE_MIN, title_width)
    lines = []
    for (row, browser), marks, note in zip(pairs, checks, notes):
        lead = line(fit(Text(row["badge"], style=row["badge_style"]), 3), (row["ref"].ljust(ref_width + 2), INK_2))
        title = Text(row["title"], style=link_style(row["url"], browser, tui))
        shown = min(title.cell_len, width - lead.cell_len if stacked else room)
        lead.append_text(fit(title, shown))
        if stacked:
            pieces = [marks, *note.split(" · ")]
            lines += [lead, *[line("   ", text) for text in flow([part for part in pieces if part], width - 3)]]
        else:
            padding = " " * (min(title_width, room) - shown + 3)
            lines.append(line(lead, padding, fit(marks, checks_width), " " * gap, note))
    return lines


# %%
# Bars #


def labeled(label, rows):
    """Rows indented under a bar, the first one carrying what they are."""
    return [line((f"  {label if not index else '':<{LABEL_WIDTH}}", MUTED), row) for index, row in enumerate(rows)]


def bar_lines(state, name, about, pieces, count, width, tint):
    """
    The bar itself: dot, name, what it is, its meters, and its counts at the
    right edge. Wide boards put it on one line where it fits; otherwise the
    meters go below the name.
    """
    count = Text(f"{count} " if count else "", style=INK_2)
    head = line(dot(state), (name, f"bold {INK}"), (f"  {about}" if about else "", MUTED))
    room = width - HEAD_WIDTH - count.cell_len - 1
    if width >= WIDE:
        first, *rest = flow(pieces, room) or [Text()]
        if head.cell_len >= HEAD_WIDTH:
            head = line(fit(head, HEAD_WIDTH - 1), " ")
        lines = [line(fit(head, HEAD_WIDTH), fit(first, room + 1), count)]
        lines += [line(" " * HEAD_WIDTH, text) for text in rest]
    else:
        lines = [line(fit(head, width - count.cell_len), count)]
        lines += [line("  ", text) for text in flow(pieces, width - 2)]
    lines = [fit(text, width) for text in lines]
    for text in lines:
        text.stylize_before(f"on {tint}")
    return lines


def failure_rows(bar, results, width):
    """
    What is missing from this bar and why, one entry per panel that brought
    nothing back, labeled as its rows would be. The reason is in full on the
    first bar the panel feeds and by reference on the others.
    """
    lines = []
    for panel in bar["panels"]:
        result = results.get(panel["name"])
        if result is None or result.ok:
            continue
        first, shows = bar["first_bar"][panel["name"]], panel_shows(panel)
        missing = "not checked" if shows == "sites" else "not loaded"
        if shows == "PRs":
            missing = f"{panel['name']} {missing}"
        reason = f": {result.body}" if first == bar["name"] else f", see {first}"
        lines += labeled(shows, wrap(missing + reason, width, RED))
    return lines


def waiting(bar, results):
    return any(results.get(panel["name"]) is None for panel in bar["panels"])


def pr_bar(bar, results, width, tui):
    rows = bar_prs(bar, results)
    browsers = {id(row): panel.get("browser") for panel, result in ready_results(bar, results) for row in result.body}
    about, *others = pr_counts(rows) if ready_results(bar, results) else [""]
    note = "loading…" if waiting(bar, results) else " · ".join(others) if rows else "nothing open" if about else ""
    body = pr_rows([(row, browsers[id(row)]) for row in rows], width - 3, tui)
    return about, [Text(note, style=MUTED)] if note else [], "", [line("  ", text) for text in body]


def claude_bar(bar, results, width, tui):
    ready = ready_results(bar, results)
    if not ready:
        return "", [Text("loading…", style=MUTED)] if waiting(bar, results) else [], "", []
    result = ready[0][1]
    about, pieces = claude_parts(result.body)
    if result.refused:
        pieces.append(Text(f"as of {time.strftime('%H:%M', time.localtime(result.fetched_at))}", style=AMBER_BRIGHT))
    return about, pieces, "", []


def machine_bar(bar, results, width, tui, local_hostname=""):
    """A machine: its meters, then what runs on it - crons, plain output, sites, deploys."""
    described = (bar["panels"][0].get("_machines") or {}).get(bar["name"], {})
    about = [described.get("about", "")]
    if local_hostname and bar["name"].split(".")[0].upper() == local_hostname.split(".")[0].upper():
        about.append("this machine")
    rows: dict = {"crons": [], "output": [], "sites": [], "deploys": []}
    pieces, jobs = [], 0
    metered = [results.get(panel["name"]) for panel in bar["panels"] if panel.get("host_stats")]
    if any(result and not result.ok for result in metered):
        pieces.append(Text("meters not loaded", style=MUTED))
    for panel, result in ready_results(bar, results, "ssh_command"):
        view = panel.get("view", "text")
        if panel.get("host_stats"):
            pieces += machine_meters(result.stats)
        if not panel.get("command"):
            continue
        if view == "jobs":
            jobs += len(parse_jobs(result.body, panel["alert_pattern"])["jobs"])
            rows["crons"] += job_rows(panel, result, width, tui)
        elif view == "deploys":
            rows["deploys"] += deploy_rows(result, width)
        else:
            rows["output"] += output_rows(panel, result, tui)
    sites = bar_sites(bar, results)
    rows["sites"] = site_rows(sites, width, site_browser(bar), tui)
    if waiting(bar, results):
        pieces.append(Text("loading…", style=MUTED))
    if described.get("note"):
        pieces.append(Text(described["note"], style=MUTED))
    counts = [f"{number} {noun}{'' if number == 1 else 's'}"
              for number, noun in ((jobs, "cron"), (len(sites), "site")) if number]
    lines = [text for label, body in rows.items() for text in labeled(label, body)]
    return " · ".join(filter(None, about)), pieces, " · ".join(counts), lines


def site_browser(bar):
    """The browser this bar's sites open in: that of the panel checking them."""
    return next((panel.get("browser") for panel in bar["panels"] if panel["type"] == "http_checks"), None)


def sites_bar(bar, results, width, tui):
    """The context's sites that sit on no machine. A single healthy one fits on the bar itself."""
    rows = bar_sites(bar, results)
    if waiting(bar, results):
        return "", [Text("loading…", style=MUTED)], "", []
    down = sum(not row["up"] for row in rows)
    about = " · ".join(filter(None, (f"{len(rows) - down} up", f"{down} down" if down else "")))
    lines = site_rows(rows, width, site_browser(bar), tui)
    if len(rows) == 1 and len(lines) == 1 and lines[0].cell_len <= width - HEAD_WIDTH:
        return about, lines, "", []
    return about if rows else "", [], "", labeled("sites", lines)


def bar_block(bar, results, width, tui=False, focused=False, local_hostname=""):
    """Every line of one bar and the rows under it, edged in its context's color."""
    color = bar["panels"][0]["_color"]
    inner = width - 2
    body_width = inner - LABEL_WIDTH - 2
    if bar["kind"] == "machine":
        about, pieces, count, rows = machine_bar(bar, results, body_width, tui, local_hostname)
    elif bar["kind"] == "prs":
        about, pieces, count, rows = pr_bar(bar, results, inner, tui)
    elif bar["kind"] == "claude":
        about, pieces, count, rows = claude_bar(bar, results, body_width, tui)
    else:
        about, pieces, count, rows = sites_bar(bar, results, body_width, tui)
    tint = blend(color, 0.3) if focused else SURFACE_2
    lines = bar_lines(bar_state(bar, results), bar["name"], about, pieces, count, inner, tint)
    lines += failure_rows(bar, results, body_width) + rows
    return [line(("▌ ", color), fit(text, inner)) for text in lines]


# %%
# Band: the head of a context #


def refreshed_text(panels, results, fetching):
    """
    How current a context is: the age of its OLDEST panel, so a stuck one
    shows, or that a fetch is on its way.
    """
    if any(panel["name"] in fetching for panel in panels):
        return "refreshing…"
    times = [results[panel["name"]].fetched_at for panel in panels if results.get(panel["name"])]
    return f"refreshed {time.strftime('%H:%M:%S', time.localtime(min(times)))}" if times else ""


def band_lines(panels, bars, results, width, fetching=frozenset()):
    """A context's name in its own color, then its problems, then when it was last refreshed."""
    color = panels[0]["_color"]
    tint = blend(color, 0.2)
    name = Text(f" {panels[0]['_context'].replace('_', ' ')} ", style=f"bold {BG} on {color}")
    right = Text(f"{refreshed_text(panels, results, fetching)} ", style=blend(color, 0.75))
    chips = [Text(f" {text} ", style=CHIP_STYLES[state]) for state, text in context_chips(bars, results)]
    if not chips and all(results.get(panel["name"]) for panel in panels):
        chips = [Text("all ok", style=OK_COLOR)]
    room = width - name.cell_len - 2 - right.cell_len - 1
    lines = []
    for index, row in enumerate(flow(chips, room, 1) or [Text()]):
        lead = name if not index else Text(" " * name.cell_len)
        text = line(lead, "  ", fit(row, room + 1), right if not index else " " * right.cell_len)
        text = fit(text, width)
        text.stylize_before(f"on {tint}")
        lines.append(text)
    return lines


# %%
# Key and header #


def key_lines():
    """What the marks and colors mean, shown on `?`."""
    groups = [
        ("machines, jobs, sites", [
            ("●", STATE_STYLES["ok"], "fine"),
            ("●", STATE_STYLES["warn"], "needs a look soon: a disk at 85%, a deploy off its branch, a job running"),
            ("●", STATE_STYLES["bad"], "a failed job, a site down, a disk at 93%, or a machine not answering"),
            ("●", MUTED, "skipped, or still loading"),
            ("name", f"underline {INK}", "opens the site: by ip:port or by domain"),
            ("name", MUTED, "an ip:port that cannot open the site by itself"),
        ]),
        ("pull requests", [
            ("✏", "bold red", "your review is written but not submitted"),
            ("●", "bold cyan", "needs your review"),
            ("✋", "bold yellow", "you requested changes, waiting on the author"),
            ("💬", "dim", "you commented"),
            ("⬆", "bold magenta", "your PR"),
            ("◌", "dim", "draft"),
        ]),
        ("checks", [(*CHECK_MARKS[state], label) for state, label in (
            ("pass", "passed"), ("fail", "failed"), ("pending", "running"),
            ("none", "the repo has no such check"), ("hidden", "hidden from the token"),
        )]),
        ("keys and mouse", [
            ("r", f"bold {INK}", "refresh everything"),
            ("u", f"bold {INK}", "refresh one bar: point at it, or click it or tab to it"),
            ("tab", f"bold {INK}", "move between bars"),
            ("q", f"bold {INK}", "quit"),
            ("click", f"bold {INK}", "a job name follows its log, a title or address opens it"),
        ]),
    ]
    lines = []
    for title, entries in groups:
        lines += [Text(""), Text(title, style=f"bold {AMBER_BRIGHT}")] if lines else [
            Text(title, style=f"bold {AMBER_BRIGHT}")]
        for mark, style, label in entries:
            lines.append(line("  ", (mark, style), " " * (7 - Text(mark).cell_len), (label, INK_2)))
    return lines


def key_bar(width, clock, target=None):
    """
    The one line at the foot of the board: its keys (clickable), then the
    time. ``u`` comes last and names the bar it would refresh, ``target``, or
    says how to choose one. Shorter wordings where the full one does not fit.
    """
    one = f"refresh {target}" if target else "refresh one: point at a bar"
    for refresh, marks, single in (("refresh all", "what the marks mean", one), ("refresh all", "key", one),
                                   ("all", "key", "one")):
        keys = Text(" ", no_wrap=True)
        for key, label, action in (("r", refresh, "refresh_all"), ("?", marks, "show_key"), ("q", "quit", "quit"),
                                   ("u", single, "refresh_pane")):
            click = Style(meta={"@click": f"app.{action}()"})
            keys.append_text(line(" ", (key, click + Style.parse(f"bold {AMBER_BRIGHT}")),
                                  (f" {label}", click + Style(color=INK)), "  "))
        if keys.cell_len + len(clock) + 1 <= width:
            break
    text = line(fit(keys, width - len(clock) - 1), (f"{clock} ", INK_2))
    text.stylize_before(f"on {SURFACE_2}")
    return text


class Lines:
    """A renderable whose one-line Texts are worked out for whatever width it is drawn at."""

    def __init__(self, build):
        self.build = build

    def __rich_console__(self, console, options):
        yield from self.build(options.max_width)

    def __rich_measure__(self, console, options):
        return Measurement(options.max_width, options.max_width)


# %%
