# %%
# Imports #

import asyncio

from rich.color import Color
from utils.statusboard_tools import PanelResult

# %%
# Helpers #


def make_panels():
    return [
        {
            "name": name, "type": "ssh_command", "host": name, "command": "c", "interval": 300,
            "_context": "test", "_base_dir": "/nowhere", "_config": "test.yaml", "_color": "#6ea8fe", "_machines": {},
        }
        for name in ("one", "two")
    ]


def fake_fetch_factory(calls):
    def fake_fetch(panel, credentials_root, local_hostname=""):
        calls.append(panel["name"])
        return PanelResult(True, "ansi", f"output of {panel['name']}")

    return fake_fetch


# %%
# Single-bar vs all-bar refresh #


def test_refresh_one_refetches_only_the_focused_bar(monkeypatch):
    from src import status_board

    calls = []
    monkeypatch.setattr(status_board, "fetch_panel", fake_fetch_factory(calls))
    app_class = status_board.build_app(make_panels(), "TESTHOST")

    async def scenario():
        app = app_class()
        async with app.run_test() as pilot:
            await app.workers.wait_for_complete()
            await pilot.pause()
            baseline = list(calls)

            app.query("Bar").first().focus()
            await pilot.press("u")
            await app.workers.wait_for_complete()
            await pilot.pause()
            after_single = list(calls)

            await pilot.press("r")
            await app.workers.wait_for_complete()
            await pilot.pause()
            return baseline, after_single, list(calls)

    baseline, after_single, after_all = asyncio.run(scenario())
    assert sorted(baseline) == ["one", "two"]                      # both bars fetch on mount
    assert after_single[len(baseline):] == ["one"]                 # `u` refetches ONLY the focused bar
    assert sorted(after_all[len(after_single):]) == ["one", "two"]  # `r` still refetches everything


def test_refresh_one_without_focus_or_hover_is_a_noop(monkeypatch):
    from src import status_board

    calls = []
    monkeypatch.setattr(status_board, "fetch_panel", fake_fetch_factory(calls))
    app_class = status_board.build_app(make_panels(), "TESTHOST")

    async def scenario():
        app = app_class()
        async with app.run_test() as pilot:
            await app.workers.wait_for_complete()
            await pilot.pause()
            baseline = list(calls)
            app.set_focus(None)
            await pilot.press("u")
            await app.workers.wait_for_complete()
            await pilot.pause()
            return baseline, list(calls)

    baseline, after = asyncio.run(scenario())
    assert after == baseline  # nothing targeted, nothing refetched, no crash


# %%
# Drawing and clicking #


def bar_text(widget):
    """The text a bar currently shows, at its laid-out width."""
    return [widget.render_line(y).text.rstrip() for y in range(widget.size.height)]


SITE_ROWS = [
    {"up": True, "name": f"site {index}", "status": "14ms", "endpoint": "10.0.0.5:5001",
     "ip_url": "http://10.0.0.5:5001/", "domain": f"site{index}.example.test", "url": f"https://site{index}/",
     "reason": None, "machine": "box-a"}
    for index in range(6)
]


def sites_app(monkeypatch, rows, alert=False):
    from src import status_board

    monkeypatch.setattr(status_board, "fetch_panel",
                        lambda panel, *args: PanelResult(True, "sites", rows, "summary", alert=alert))
    panel = dict(make_panels()[0], name="sites", type="http_checks", browser="edge",
                 sites=[{"url": "https://x/", "machine": "box-a"}])
    return status_board.build_app([panel], "TESTHOST")()


def test_a_down_site_shows_on_the_band_and_its_row(monkeypatch):
    app = sites_app(monkeypatch, [dict(SITE_ROWS[0], up=False, status="DOWN", reason="(7) refused")], alert=True)

    async def scenario():
        async with app.run_test(size=(160, 20)) as pilot:
            await app.workers.wait_for_complete()
            await pilot.pause()
            bar = app.query("Bar").first()
            return bar_text(app.query(".band").first())[0], bar_text(bar), str(bar.tooltip)

    band, bar, tooltip = asyncio.run(scenario())
    assert "1 site down" in band and "refreshed " in band
    assert "site 0 DOWN" in bar[1] and bar[1].endswith("(7) refused")
    assert tooltip.startswith("sites · summary · ") and tooltip.endswith("every 300s")


def test_the_address_and_the_domain_each_open_when_clicked(monkeypatch):
    from src import status_board

    app = sites_app(monkeypatch, SITE_ROWS[:1])
    opened = []
    monkeypatch.setattr(status_board, "open_link", lambda url, browser: opened.append((url, browser)))

    async def scenario():
        async with app.run_test(size=(160, 20)) as pilot:
            await app.workers.wait_for_complete()
            await pilot.pause()
            bar = app.query("Bar").first()
            row = bar_text(bar)[1]
            for target in ("10.0.0.5", "site0.example", "site 0"):
                await pilot.click(bar, offset=(row.index(target) + 1, 1))
                await pilot.pause()

    asyncio.run(scenario())
    assert opened == [("http://10.0.0.5:5001/", "edge"), ("https://site0/", "edge")]  # the name is not a link


def lit_bars(app):
    """The names of the bars drawn in the tint of a bar that is pointed at."""
    from utils.render_tools import SURFACE_2

    plain = Color.parse(SURFACE_2).get_truecolor()
    return [
        bar.bar["name"] for bar in app.query("Bar")
        if [part.style.bgcolor.get_truecolor() for part in bar.render_line(0) if part.style.bgcolor][-1] != plain
    ]


def test_the_mouse_picks_the_bar_u_refreshes(monkeypatch):
    from src import status_board

    calls = []
    monkeypatch.setattr(status_board, "fetch_panel", fake_fetch_factory(calls))
    app = status_board.build_app(make_panels(), "TESTHOST")()

    async def scenario():
        async with app.run_test(size=(120, 5)) as pilot:  # too short: the second bar runs on under the keys
            await app.workers.wait_for_complete()
            await pilot.pause()
            app.set_focus(None)
            calls.clear()
            second = list(app.query("Bar"))[1]
            named, lit = {"nothing": status_board.target_title(app)}, [lit_bars(app)]
            await pilot.hover(second, offset=(5, 0))
            await pilot.pause()
            named["the second bar"] = status_board.target_title(app)
            lit.append(lit_bars(app))
            await pilot.press("u")
            await app.workers.wait_for_complete()
            await pilot.hover("#keys", offset=(5, 0))
            await pilot.pause()
            named["the keys"] = status_board.target_title(app)
            lit.append(lit_bars(app))
            app.query("Bar").first().focus()
            await pilot.pause()
            lit.append(lit_bars(app))
            return second.region.bottom, named, lit

    bottom, named, lit = asyncio.run(scenario())
    assert bottom > 4  # the bar does reach the row of the keys, and is not picked from there
    assert named == {"nothing": None, "the second bar": "two", "the keys": None}
    assert lit == [[], ["two"], [], ["one"]]
    assert calls == ["two"]


def test_a_failed_panel_is_tried_again_and_a_refusal_keeps_its_numbers(monkeypatch):
    from src import status_board

    panels = make_panels()
    refusal = PanelResult.error("too many requests", refused=True)
    answers = {
        "one": [PanelResult.error("ssh failed"), PanelResult(True, "ansi", "one is back")],
        "two": [PanelResult(True, "ansi", "two's numbers"), refusal, PanelResult(True, "ansi", "newer numbers")],
    }
    monkeypatch.setattr(status_board, "fetch_panel", lambda panel, *args: answers[panel["name"]].pop(0))
    monkeypatch.setattr(status_board, "RETRY_SECONDS", 0.3)

    async def scenario():
        app = status_board.build_app(panels, "TESTHOST")()
        async with app.run_test() as pilot:
            await app.workers.wait_for_complete()
            await pilot.pause()
            context = app.query("Context").first()
            failed = context.results["one"].body
            context.refresh_panel(panels[1])
            await app.workers.wait_for_complete()
            await pilot.pause()
            kept = context.results["two"]
            kept = (kept.body, kept.ok, kept.refused)
            await pilot.pause(1)
            await app.workers.wait_for_complete()
            return failed, kept, {name: (result.body, result.refused) for name, result in context.results.items()}

    failed, kept, after = asyncio.run(scenario())
    assert failed == "ssh failed"
    assert kept == ("two's numbers", True, True)
    assert after == {"one": ("one is back", False), "two": ("newer numbers", False)}
    assert answers == {"one": [], "two": []}  # one retry each, and none once they work


def test_the_board_redraws_for_the_terminal_width(monkeypatch):
    app = sites_app(monkeypatch, SITE_ROWS)

    async def scenario():
        async with app.run_test(size=(160, 40)) as pilot:
            await app.workers.wait_for_complete()
            await pilot.pause()
            bar = app.query("Bar").first()
            wide = bar_text(bar)
            await pilot.resize_terminal(66, 40)
            await pilot.pause()
            return wide, bar_text(bar), bar.size.width

    wide, narrow, narrow_width = asyncio.run(scenario())
    assert len(wide) == 4       # the bar, then six sites in two columns
    assert len(narrow) == 7     # one column
    assert all(len(line) <= narrow_width for line in narrow)


def test_question_mark_opens_the_key_and_the_board_keeps_running_under_it(monkeypatch):
    app = sites_app(monkeypatch, SITE_ROWS)

    async def scenario():
        async with app.run_test(size=(160, 50)) as pilot:
            await app.workers.wait_for_complete()
            await pilot.press("question_mark")
            await pilot.pause(1.2)  # long enough for the clock to tick with the key open
            shown = len(app.screen_stack)
            await pilot.press("escape")
            await pilot.pause()
            return shown, len(app.screen_stack)

    assert asyncio.run(scenario()) == (2, 1)


def test_one_shot_print_draws_the_same_board(monkeypatch, capsys):
    from src import status_board

    monkeypatch.setenv("COLUMNS", "160")
    monkeypatch.setattr(status_board, "fetch_panel", fake_fetch_factory([]))
    assert status_board.run_once(make_panels(), "TESTHOST") == 0
    lines = [line.rstrip() for line in capsys.readouterr().out.splitlines()]
    assert lines[0].startswith(" test   all ok")
    assert "▌   output  output of one" in lines and "▌   output  output of two" in lines


# %%
# The log pane #


def test_the_log_pane_connects_again_when_the_tunnel_is_garbled(tmp_path, monkeypatch):
    from textual.widgets import RichLog
    from src import status_board

    monkeypatch.setattr(status_board, "fetch_panel", fake_fetch_factory([]))
    mark = tmp_path / "opened"
    script = (
        f"if [ -e {mark} ]; then echo the log; else touch {mark}; "
        "echo 'banner exchange: Connection to UNKNOWN port 65535: invalid format'; exit 255; fi"
    )

    async def scenario():
        app = status_board.build_app(make_panels(), "TESTHOST")()
        async with app.run_test() as pilot:
            await app.push_screen(status_board.build_log_tail_screen()("one", ["sh", "-c", script]))
            await app.workers.wait_for_complete()
            await pilot.pause()
            return [line.text for line in app.screen.query_one(RichLog).lines]

    lines = asyncio.run(scenario())
    assert lines[-1].strip() == "the log"


# %%
