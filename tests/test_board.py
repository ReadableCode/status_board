# %%
# Imports #

import time

import pytest
from utils.board_tools import (
    bar_problems,
    bar_state,
    context_bars,
    context_chips,
    parse_deploys,
    parse_jobs,
    pr_counts,
)
from utils.render_tools import band_lines, bar_block, key_bar, key_lines, meter
from utils.statusboard_tools import (
    GROUP_MINE,
    GROUP_OTHERS,
    SUB_DRAFTS,
    SUB_NOT_READY,
    SUB_OPEN,
    SUB_READY,
    PanelResult,
    summarize_checks,
)

# %%
# Helpers #

COLOR = "#6ea8fe"
GREEN, RED, YELLOW, DIM, RESET = "\x1b[32m", "\x1b[31m", "\x1b[33m", "\x1b[2m", "\x1b[0m"
STATS = {"disks": [{"label": "/", "used_kb": 40 * 1048576, "total_kb": 100 * 1048576}],
         "load": (0.1, 1.0, 0.2), "cpus": 4, "mem_used_mb": 2048, "mem_total_mb": 16384}


def make_panel(name, panel_type, **extra):
    return {"name": name, "type": panel_type, "interval": 300, "_context": "acme", "_color": COLOR, "_machines": {},
            **extra}


def cron_panel(**extra):
    return make_panel("jobs", "ssh_command", host="vm-01", machine="vm-01", command="x", view="jobs",
                      alert_pattern="^● FAIL", log_link={"pattern": r"^[●○] \S+ +(\S+)", "command": "tail {job}"},
                      host_stats=True, **extra)


def job_line(color, state, name, age, runs, info):
    return f"{color}●{RESET} {state:<5} {name:<14}  {age:<10}  {runs:>5}  {DIM}{info}{RESET}"


def cron_board(*rows, notes=(), tally="2 ok - 1 failed"):
    header = f"{'STATUS':<7} {'JOB':<14}  {'LAST LOG':<10}  {'RUNS':<5}  INFO"
    return "\n".join([" cron job status  (today)", *notes, header, *rows, tally])


OK_JOB = job_line(GREEN, "ok", "git_pull", "2m36s ago", "■■■■■", "Done.")
FAILED_JOB = job_line(RED, "FAIL", "mail_report", "6d21h ago", "■■", "Traceback")
SKIPPED_JOB = job_line(DIM, "skip", "controller", "22m ago", "··", "switched off")


def site(name, up=True, machine=None, **extra):
    row = {"up": up, "name": name, "status": "14ms" if up else "DOWN", "endpoint": None, "ip_url": None,
           "domain": f"{name}.test", "url": f"https://{name}.test/", "reason": None, "machine": machine}
    return {**row, **extra}


def sites_panel(*machines, **extra):
    return make_panel("sites", "http_checks",
                      sites=[{"url": "https://x/", "machine": machine} for machine in machines], **extra)


def pull_request(ref, title, group, subgroup, badge="●", checks=None, meta="alice · 2h"):
    return {"badge": badge, "badge_style": "bold cyan", "ref": ref, "title": title, "url": f"https://x/{ref}",
            "meta": meta, "checks": checks, "group": group, "subgroup": subgroup, "dim": False}


def ok(kind, body, **extra):
    return PanelResult(True, kind, body, **extra)


def draw(panels, results, width=190, **extra):
    """Every bar of a context as plain lines, without the colored edge and trailing blanks."""
    lines = [text for bar in context_bars(panels) for text in bar_block(bar, results, width, **extra)]
    assert all(text.cell_len == width for text in lines)
    assert all(text.plain.startswith("▌ ") for text in lines)
    return [text.plain[2:].rstrip() for text in lines]


def clicks(panels, results, width=190):
    """(text, action) of everything clickable on the drawn bars."""
    found = []
    for bar in context_bars(panels):
        for text in bar_block(bar, results, width, tui=True):
            for span in text.spans:
                action = getattr(span.style, "meta", {}).get("@click")
                if action:
                    found.append((text.plain[span.start:span.end], action))
    return found


# %%
# Bars #


def test_context_bars_put_shared_things_first_and_merge_a_machines_panels():
    panels = [
        cron_panel(),
        sites_panel("vm-01", "web-01", None),
        make_panel("stats", "ssh_command", host="web-01", machine="web-01", host_stats=True),
        make_panel("claude", "claude_usage"),
        make_panel("gh", "github_prs"),
        make_panel("bb", "bitbucket_prs"),
    ]
    bars = context_bars(panels)
    assert [(bar["name"], [panel["name"] for panel in bar["panels"]]) for bar in bars] == [
        ("pull requests", ["gh", "bb"]),
        ("claude", ["claude"]),
        ("vm-01", ["jobs", "sites"]),
        ("web-01", ["sites", "stats"]),
        ("sites", ["sites"]),
    ]


def test_a_site_shows_only_under_its_own_machine():
    panels = [sites_panel("vm-01", "web-01", None)]
    results = {"sites": ok("sites", [site("app", machine="vm-01"), site("wiki", machine="web-01"), site("loose")])}
    lines = draw(panels, results)
    assert [line for line in lines if "app" in line] == ["  sites   ● app 14ms  app.test"]
    assert lines.index("  sites   ● app 14ms  app.test") < next(i for i, x in enumerate(lines) if "web-01" in x)
    assert lines[-1].startswith("● sites  1 up") and lines[-1].endswith("● loose 14ms  loose.test")


# %%
# Cron boards #


def test_parse_jobs_reads_rows_notes_and_log_tokens():
    output = cron_board(FAILED_JOB, OK_JOB, SKIPPED_JOB, notes=["main at 1a2b3c4"])
    panel = cron_panel()
    board = parse_jobs(output, panel["alert_pattern"], panel["log_link"])
    assert [(job["name"], job["state"], job["age"], job["info"], job["token"]) for job in board["jobs"]] == [
        ("mail_report", "bad", "6d", "Traceback", "mail_report"),
        ("git_pull", "ok", "2m", "Done.", "git_pull"),
        ("controller", "dim", "22m", "switched off", "controller"),
    ]
    assert [job["runs"].plain for job in board["jobs"]] == ["■■", "■■■■■", "··"]
    assert [note.plain for note in board["notes"]] == ["main at 1a2b3c4"]  # not the title, not the tally


def test_short_cron_board_keeps_a_line_per_job_failed_first():
    results = {"jobs": ok("ansi", cron_board(OK_JOB, FAILED_JOB, SKIPPED_JOB), stats=STATS)}
    lines = draw([cron_panel()], results)
    assert lines[0].startswith("● vm-01") and lines[0].endswith("3 crons")
    assert "cpu ██░░░░  25%  mem █░░░░░  12%   disk ███░░░░░  40%   60G left" in lines[0]
    assert lines[1:] == [
        "  crons   ● mail_report   6d     ■■  Traceback",
        "          ● git_pull      2m  ■■■■■  Done.",
        "          ● controller   22m     ··  switched off",
    ]


def test_long_cron_board_folds_the_healthy_jobs_into_a_grid():
    healthy = [job_line(GREEN, "ok", f"job_{index:02}", f"{index}m1s ago", "■", "fine") for index in range(20)]
    results = {"jobs": ok("ansi", cron_board(FAILED_JOB, *healthy), stats=STATS)}
    lines = draw([cron_panel()], results)
    assert lines[1] == "  crons   ● mail_report   6d  ■■  Traceback"
    assert len(lines) < 7
    assert sum(line.count("● job_") for line in lines) == 20        # every job is still on the board
    assert lines[2].split("●")[1].split() == ["job_00", "0m"]        # filled downward, so 01 is below 00
    assert lines[3].split("●")[1].split() == ["job_01", "1m"]


def test_a_cron_board_without_its_header_is_shown_and_flagged():
    panel = cron_panel()
    results = {"jobs": ok("ansi", "No logs found in ~/logs", stats=STATS)}
    assert draw([panel], results)[1] == "  crons   No logs found in ~/logs"
    assert context_chips(context_bars([panel]), results) == [("warn", "no jobs listed on vm-01")]


def test_job_names_open_their_logs():
    results = {"jobs": ok("ansi", cron_board(OK_JOB, FAILED_JOB), stats=STATS)}
    assert clicks([cron_panel()], results) == [
        ("mail_report", "app.view_log('jobs', 'mail_report')"),
        ("git_pull", "app.view_log('jobs', 'git_pull')"),
    ]


# %%
# Deploy reports #

REPORT = """\
host               web-01, Ubuntu
docker             Docker version 29, compose 5
docker group       ok
crontab            ok, matches cron.web-01.sh
proxy              1 running
repo ops  main at 1a2b3c4, wants main
repo a-longer-name-than-the-column main at 5d6e7f8, wants main
env a-longer-name-than-the-column ok server/.env
database a-longer-name-than-the-column db.acme.internal\\PROD Orders
containers a-longer-name-than-the-column 1 running
"""


def deploy_panel():
    return make_panel("deploys", "ssh_command", host="web-01", machine="web-01", command="x", view="deploys")


def test_healthy_deploy_report_is_one_line():
    assert draw([deploy_panel()], {"deploys": ok("ansi", REPORT)})[1:] == [
        "  deploys a-longer-name-than-the-column 5d6e7f8 db Orders   ops 1a2b3c4   2 containers up · 3 checks ok"
    ]


@pytest.mark.parametrize(
    "line, shown",
    [
        ("repo ops  trial at 1a2b3c4, wants main", "repo ops trial at 1a2b3c4, wants main"),
        ("repo ops  LOCAL CHANGES, the pull will fail: x.py", "repo ops LOCAL CHANGES, the pull will fail: x.py"),
        ("repo new  not cloned yet", "repo new not cloned yet"),
        ("containers app 0 running", "containers app 0 running"),
        ("docker             MISSING", "docker MISSING"),
        ("crontab            differs from cron.web-01.sh", "crontab differs from cron.web-01.sh"),
        ("env app server/.env present, template keys not set: KEY",
         "env app server/.env present, template keys not set: KEY"),
        ("something new      nobody taught the board this", "something new nobody taught the board this"),
    ],
)
def test_anything_off_in_a_deploy_report_is_spelled_out(line, shown):
    output = REPORT + line + "\n"
    assert parse_deploys(output)["problems"] == [shown]
    results = {"deploys": ok("ansi", output)}
    assert draw([deploy_panel()], results)[1] == f"  deploys {shown}"
    assert context_chips(context_bars([deploy_panel()]), results) == [("warn", "1 deploy problem")]


# %%
# Problems and chips #


def with_disk(percent):
    return dict(STATS, disks=[{"label": "/", "used_kb": percent * 1000, "total_kb": 100000}])


@pytest.mark.parametrize("percent, state", [(84.4, "ok"), (84.6, "warn"), (92.4, "warn"), (92.6, "bad"), (100, "bad")])
def test_disk_thresholds_follow_the_percent_shown(percent, state):
    panel = make_panel("vm", "ssh_command", host="vm-01", machine="vm-01", host_stats=True)
    bars, results = context_bars([panel]), {"vm": ok("ansi", "", stats=with_disk(percent))}
    assert bar_state(bars[0], results) == state
    chips = context_chips(bars, results)
    assert chips == ([] if state == "ok" else [(state, f"disk {round(percent)}%")])  # a lone machine needs no name


def test_chips_count_across_machines_and_put_red_first():
    panels = [
        cron_panel(),
        make_panel("nas", "ssh_command", host="nas", machine="nas", host_stats=True),
        sites_panel("vm-01", "nas"),
        make_panel("gone", "ssh_command", host="web-01", machine="web-01", command="x"),
    ]
    results = {
        "jobs": ok("ansi", cron_board(FAILED_JOB, FAILED_JOB.replace("mail", "file"), OK_JOB), stats=with_disk(87)),
        "nas": ok("ansi", "", stats=with_disk(95)),
        "sites": ok("sites", [site("a", up=False, machine="vm-01"), site("b", machine="nas")], alert=True),
        "gone": PanelResult.error("ssh: connect timed out"),
    }
    bars = context_bars(panels)
    assert context_chips(bars, results) == [
        ("bad", "2 jobs failed"), ("bad", "1 site down"), ("bad", "nas disk 95%"), ("bad", "web-01 output not loaded"),
        ("warn", "vm-01 disk 87%"),
    ]
    assert [bar_state(bar, results) for bar in bars] == ["bad", "bad", "bad"]
    band = band_lines(panels, bars, results, 190)
    assert len(band) == 1 and band[0].cell_len == 190
    assert band[0].plain.startswith(" acme    2 jobs failed   1 site down ")
    narrow = band_lines(panels, bars, results, 60)
    assert len(narrow) > 1 and all(chip in "".join(text.plain for text in narrow)
                                   for _, chip in context_chips(bars, results))


def test_band_says_all_ok_only_once_everything_has_answered():
    panels = [cron_panel(), sites_panel("vm-01")]
    bars = context_bars(panels)
    results = {"jobs": ok("ansi", cron_board(OK_JOB), stats=STATS)}
    assert "all ok" not in band_lines(panels, bars, results, 190, {"sites"})[0].plain
    assert band_lines(panels, bars, results, 190, {"sites"})[0].plain.endswith("refreshing… ")
    results["sites"] = ok("sites", [site("a", machine="vm-01")])
    assert band_lines(panels, bars, results, 190)[0].plain.startswith(" acme   all ok")
    assert bar_state(bars[0], {}) == "dim"


def test_plain_output_is_shown_whole_with_its_alert_lines_flagged():
    panel = make_panel("vm", "ssh_command", host="vm-01", machine="vm-01", command="x", alert_pattern="^BAD")
    results = {"vm": ok("ansi", "\n".join(["first", "BAD thing", *map(str, range(40))]), alert=True)}
    assert len(draw([panel], results)) == 43
    assert bar_problems(context_bars([panel])[0], results)[0]["text"] == "alert on vm-01"


def test_meters_that_did_not_come_back_are_flagged():
    panel = make_panel("vm", "ssh_command", host="vm-01", machine="vm-01", host_stats=True)
    results = {"vm": ok("ansi", "", stats=None)}
    assert "meters unavailable" in draw([panel], results)[0]
    assert context_chips(context_bars([panel]), results) == [("warn", "no meters from vm-01")]


def test_a_failed_fetch_is_told_in_full_once():
    message = "ssh to vm-01 failed: " + "word " * 60 + "the end"
    lines = draw([sites_panel("vm-01", "web-01")], {"sites": PanelResult.error(message)})
    assert lines[1].startswith("  sites   not checked: ssh to vm-01 failed: word")
    assert " ".join("".join(lines[1:-2]).split()).endswith("the end")
    assert lines[-1] == "  sites   not checked, see vm-01"


@pytest.mark.parametrize("panel, row, chip", [
    (cron_panel(), "  crons   not loaded: ssh to vm-01 failed: closed", "vm-01 crons not loaded"),
    (make_panel("web", "ssh_command", host="w", machine="web-01", command="x", view="deploys"),
     "  deploys not loaded: ssh to vm-01 failed: closed", "web-01 deploys not loaded"),
    (make_panel("nas", "ssh_command", host="nas", machine="nas", host_stats=True),
     "  meters  not loaded: ssh to vm-01 failed: closed", "nas meters not loaded"),
    (make_panel("usage", "claude_usage"), "  usage   not loaded: ssh to vm-01 failed: closed", "claude not loaded"),
    (make_panel("work_prs", "github_prs"), "  PRs     work_prs not loaded: ssh to vm-01 failed: closed",
     "pull requests not loaded"),
])
def test_a_failed_fetch_says_what_is_missing(panel, row, chip):
    results = {panel["name"]: PanelResult.error("ssh to vm-01 failed: closed")}
    lines = draw([panel], results)
    assert lines[1] == row
    assert ("meters not loaded" in lines[0]) == bool(panel.get("host_stats"))
    assert context_chips(context_bars([panel]), results) == [("bad", chip)]


def test_claude_numbers_kept_through_a_refusal_show_their_age():
    panel = make_panel("usage", "claude_usage")
    report = {"mode": "subscription", "subscription": "max", "usage": {"limits": [
        {"kind": "weekly_all", "percent": 45, "resets_at": None}]}}
    result = ok("claude_usage", report)
    assert "as of" not in draw([panel], {"usage": result})[0]
    result.refused = True
    line = draw([panel], {"usage": result})[0]
    assert "45%" in line and f"as of {time.strftime('%H:%M', time.localtime(result.fetched_at))}" in line


@pytest.mark.parametrize("percent, bar", [(0, "░░░░░░░░"), (1, "█░░░░░░░"), (99, "███████░"), (100, "████████"),
                                          (180, "████████")])
def test_only_a_full_meter_draws_a_full_bar(percent, bar):
    assert meter("cpu", percent / 100).plain == f"cpu {bar} {percent:>3}%"


# %%
# Sites #


def test_sites_link_their_address_and_domain_separately():
    rows = [
        site("app", machine="vm-01", endpoint="10.0.0.5:5001", ip_url="http://10.0.0.5:5001/"),
        site("wiki", machine="vm-01", endpoint="10.0.0.5:80"),                  # shared port: shown, no link
        site("api", machine="vm-01", endpoint="10.0.0.5:8000", ip_url="http://10.0.0.5:8000/", domain=None),
    ]
    panels = [sites_panel("vm-01", browser="edge")]
    assert clicks(panels, {"sites": ok("sites", rows)}) == [
        ("10.0.0.5:5001", "app.open_link('http://10.0.0.5:5001/', 'edge')"),
        ("app.test", "app.open_link('https://app.test/', 'edge')"),
        ("10.0.0.5:8000", "app.open_link('http://10.0.0.5:8000/', 'edge')"),
        ("wiki.test", "app.open_link('https://wiki.test/', 'edge')"),
    ]
    assert draw(panels, {"sites": ok("sites", rows)})[1:] == [
        "  sites   ● app  14ms  10.0.0.5:5001  app.test     ● api 14ms  10.0.0.5:8000",
        "          ● wiki 14ms  10.0.0.5:80    wiki.test",
    ]


def test_down_sites_lead_with_their_reason():
    rows = [site("app", machine="vm-01"), site("web", up=False, machine="vm-01", status="404"),
            site("api", up=False, machine="vm-01", reason="(7) Failed to connect")]
    assert draw([sites_panel("vm-01")], {"sites": ok("sites", rows)})[1:] == [
        "  sites   ● api DOWN  api.test  (7) Failed to connect",
        "          ● web 404  web.test    ● app 14ms  app.test",
    ]


# %%
# PRs #


PULLS = [
    pull_request("app#401", "retry on 429", GROUP_OTHERS, SUB_NOT_READY, checks=summarize_checks(
        [{"name": "ruff", "bucket": "fail"}, {"name": "docker-build", "bucket": "fail"}])),
    pull_request("app#91", "draft it", GROUP_MINE, SUB_DRAFTS, badge="◌", meta="me · 5h · your draft"),
    pull_request("app#420", "move the loader", GROUP_MINE, SUB_OPEN, checks=summarize_checks(
        [{"name": "SonarQube", "bucket": "fail"}], "app", [{"name": "sonar"}])),
]
WAITING = [pull_request("warehouse#7", "weekly export", GROUP_OTHERS, SUB_READY, checks=summarize_checks(
    [{"name": "ruff", "bucket": "pass"}, {"name": "pytest", "bucket": "pending"}]))]


def test_every_pr_has_its_own_line_with_what_waits_on_me_first():
    panels = [make_panel("gh", "github_prs", browser="chrome"), make_panel("bb", "bitbucket_prs", browser="edge")]
    results = {"gh": ok("links", PULLS), "bb": ok("links", WAITING)}
    lines = draw(panels, results)
    assert lines[0].split("  ")[1] == "1 waiting on you"
    assert lines[0].endswith("1 waiting on others · 1 of yours open · 1 draft of yours")
    assert lines[1:] == [
        "  ●  warehouse#7  weekly export     lint ✓  tests ⧗  sonar –         alice · 2h",
        "  ●  app#401      retry on 429      lint ✗  tests –  sonar –         alice · 2h · red: ruff, docker-build",
        "  ●  app#420      move the loader   lint –  tests –  sonar ignored   alice · 2h · ignored: SonarQube",
        "  ◌  app#91       draft it                                           me · 5h · your draft",
    ]
    assert clicks(panels, results)[:2] == [  # each opens in its own panel's browser
        ("weekly export", "app.open_link('https://x/warehouse#7', 'edge')"),
        ("retry on 429", "app.open_link('https://x/app#401', 'chrome')"),
    ]


def test_a_long_pr_title_moves_its_checks_to_a_second_line():
    long = pull_request("app#1", "word " * 30, GROUP_OTHERS, SUB_READY, checks=summarize_checks([]))
    lines = draw([make_panel("gh", "github_prs")], {"gh": ok("links", [long])}, width=80)
    assert lines[1].startswith("  ●  app#1  word word") and lines[1].endswith("…")
    assert lines[2] == "     lint –  tests –  sonar –   alice   2h"


def test_pr_counts_and_an_empty_queue():
    assert pr_counts(PULLS + WAITING) == [
        "1 waiting on you", "1 waiting on others", "1 of yours open", "1 draft of yours"]
    line, = draw([make_panel("gh", "github_prs")], {"gh": ok("links", [])})
    assert line.startswith("● pull requests  0 waiting on you") and line.endswith("nothing open")


def test_an_unsubmitted_review_is_a_problem():
    panels = [make_panel("gh", "github_prs")]
    results = {"gh": ok("links", [pull_request("app#1", "x", GROUP_OTHERS, SUB_READY, badge="✏")])}
    assert context_chips(context_bars(panels), results) == [("bad", "unsubmitted review")]


# %%
# Widths and key #


@pytest.mark.parametrize("width", [40, 60, 90, 120, 149, 150, 190, 250])
def test_nothing_runs_past_the_width(width):
    panels = [make_panel("gh", "github_prs"), cron_panel(), sites_panel("vm-01", None), deploy_panel()]
    results = {
        "gh": ok("links", PULLS + WAITING),
        "jobs": ok("ansi", cron_board(FAILED_JOB, OK_JOB), stats=STATS),
        "sites": ok("sites", [site(f"site-{index}", up=index > 1, machine="vm-01", endpoint="10.0.0.5:5001",
                                   reason="(7) Failed to connect to host" if not index else None)
                              for index in range(6)] + [site("loose")]),
        "deploys": ok("ansi", REPORT),
    }
    plain = "\n".join(draw(panels, results, width=width))  # draw checks every line's width
    for name in ("mail_report", "git_pull", "site-0", "site-5", "loose", "1a2b3c4"):
        assert name in plain


@pytest.mark.parametrize("width, target, keys", [
    (190, None, "  r refresh all   ? what the marks mean   q quit   u refresh one: point at a bar"),
    (190, "vm-01", "  r refresh all   ? what the marks mean   q quit   u refresh vm-01"),
    (80, None, "  r refresh all   ? key   q quit   u refresh one: point at a bar"),
    (50, None, "  r all   ? key   q quit   u one"),
])
def test_the_line_of_keys_names_the_bar_u_refreshes_and_fits(width, target, keys):
    line = key_bar(width, "09:42:44", target)
    assert line.cell_len == width
    assert line.plain.endswith(" 09:42:44 ") and line.plain[:-10].rstrip() == keys


def test_key_names_every_mark_on_the_board():
    text = "\n".join(line.plain for line in key_lines())
    for mark in "✏●✋💬⬆◌✓✗⧗–?":
        assert mark in text
    for wording in ("passed", "failed", "needs your review", "hidden from the token", "refresh everything"):
        assert wording in text


# %%
