# %%
# Imports #

import argparse
import platform
import shlex
import subprocess
import sys
import time
import webbrowser
from concurrent.futures import ThreadPoolExecutor
from functools import partial
from itertools import groupby

from config import grandparent_dir, parent_dir
from readable_utils.host_tools import get_uppercase_hostname
from rich.console import Console
from rich.text import Text
from utils.board_tools import context_bars
from utils.render_tools import Lines, band_lines, bar_block, key_bar, key_lines
from utils.statusboard_tools import (
    SSH_TRIES,
    build_ssh_argv,
    fetch_panel,
    load_panels,
    tunnel_garbled,
)

# %%
# Variables #

REPO_ROOT = parent_dir
CREDENTIALS_ROOT = grandparent_dir
RETRY_SECONDS = 60  # how soon a panel whose fetch failed is tried again

# Panel `browser:` values -> platform-specific launch names. Anything not in
# this table is passed through as the app/binary name verbatim.
BROWSER_APPS = {
    "edge": {"Darwin": "Microsoft Edge", "Windows": "msedge", "Linux": "microsoft-edge"},
    "chrome": {"Darwin": "Google Chrome", "Windows": "chrome", "Linux": "google-chrome"},
    "firefox": {"Darwin": "Firefox", "Windows": "firefox", "Linux": "firefox"},
    "safari": {"Darwin": "Safari"},
}


# %%
# Browser launching #


def browser_open_argv(browser, url, system=None):
    """
    The argv that opens url in the named browser on this platform, or None
    when no browser is named (caller falls back to the OS default handler).
    """
    if not browser:
        return None
    system = system or platform.system()
    app = BROWSER_APPS.get(browser.lower(), {}).get(system, browser)
    if system == "Darwin":
        return ["open", "-a", app, url]
    if system == "Windows":
        # `start` resolves app-execution aliases like msedge/chrome
        return ["cmd", "/c", "start", "", app, url]
    return [app, url]


def open_link(url, browser=None):
    """Open url in the panel's configured browser, or the OS default when none is set."""
    argv = browser_open_argv(browser, url)
    if argv is None:
        webbrowser.open(url)
        return
    subprocess.Popen(argv, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)


# %%
# TUI #


def target_bar(app):
    """The bar widget under the mouse, else the focused one, else None."""
    try:
        position = app.mouse_position
    except AttributeError:  # no mouse events yet / headless
        position = None
    # a bar's region runs on past the edge of the scrolled board, so the
    # mouse has to be on the board too
    on_board = position is not None and any(board.region.contains(*position) for board in app.query("#board"))
    for widget in app.query("Bar"):
        if on_board and widget.region.contains(*position):
            return widget
    return app.focused if app.focused in list(app.query("Bar")) else None


def target_title(app):
    """What the line of keys calls the target bar: a machine's own name, else with its context. None without one."""
    widget = target_bar(app)
    if widget is None:
        return None
    context = widget.bar["panels"][0]["_context"].replace("_", " ")
    return widget.bar["name"] if widget.bar["kind"] == "machine" else f"{context} {widget.bar['name']}"


def build_log_tail_screen():
    """
    Construct the log-follow Screen class lazily (same reason as build_app:
    --once and the unit tests never import textual).
    """
    from textual.app import ComposeResult
    from textual.screen import Screen
    from textual.widgets import Footer, Header, RichLog

    class LogTailScreen(Screen):
        """
        Full-screen live follow of one remote log, pushed when a log-linked
        row on the board is clicked. Streams the panel's log_link command
        (a tail -F) over the same ssh chain the panel itself uses; escape/q
        pops back to the board and kills the ssh.
        """

        BINDINGS = [("escape", "app.pop_screen", "back to board"), ("q", "app.pop_screen", "back to board")]

        def __init__(self, title, argv):
            super().__init__()
            self.tail_title = title
            self.argv = argv
            self.process = None

        def compose(self) -> ComposeResult:
            yield Header(show_clock=True)
            log = RichLog(highlight=False, markup=False, wrap=True, auto_scroll=True)
            log.border_title = self.tail_title
            yield log
            yield Footer()

        def on_mount(self):
            self.sub_title = self.tail_title
            self.run_worker(self._stream, thread=True)

        def _stream(self):
            log = self.query_one(RichLog)

            def write(line):
                self.app.call_from_thread(log.write, line)

            try:
                for _ in range(SSH_TRIES):
                    self.process = subprocess.Popen(
                        self.argv,
                        stdout=subprocess.PIPE,
                        stderr=subprocess.STDOUT,
                        stdin=subprocess.DEVNULL,
                        encoding="utf-8",  # remote logs are utf-8; Windows text mode would decode as cp1252
                        errors="replace",
                    )
                    line = ""
                    for line in self.process.stdout:
                        write(Text.from_ansi(line.rstrip("\n")))
                    code = self.process.wait()
                    if not tunnel_garbled(code, line) or not self.is_attached:
                        break
                if code != 0:
                    write(Text(f"[stream exited {code}]", style="red"))
            except FileNotFoundError:
                write(Text("ssh not found on PATH", style="red"))
            except RuntimeError:
                pass  # screen was popped mid-write; the process is being torn down anyway

        def on_unmount(self):
            if self.process and self.process.poll() is None:
                self.process.terminate()

    return LogTailScreen


def build_key_screen():
    """Construct the key popup class lazily (same reason as build_app)."""
    from textual.app import ComposeResult
    from textual.containers import VerticalScroll
    from textual.screen import ModalScreen
    from textual.widgets import Static

    class KeyScreen(ModalScreen):
        """What the marks, colors and keys mean, over the board. Any of its keys closes it."""

        BINDINGS = [(key, "app.pop_screen", "back to board") for key in ("escape", "question_mark", "q")]

        def compose(self) -> ComposeResult:
            with VerticalScroll(id="key"):
                yield Static(Text("\n").join(key_lines()))

    return KeyScreen


def needs_retry(result):
    """Whether a panel's last fetch failed, or was refused and left older numbers standing."""
    return not result.ok or result.refused


def latest_result(earlier, result):
    """What a panel shows after a fetch: the new result, or its earlier numbers, marked, when the fetch was refused."""
    if result.refused and earlier and earlier.ok:
        earlier.refused = True
        return earlier
    return result


def fetch_note(panel, result):
    """One line on a panel's last fetch: its name, what came back, when, and how often it polls."""
    fetched_at = time.strftime("%H:%M:%S", time.localtime(result.fetched_at))
    again = f"trying again every {RETRY_SECONDS}s" if needs_retry(result) else f"every {panel['interval']}s"
    return f"{panel['name']} · {result.summary or 'ok'} · {fetched_at} · {again}"


def build_bar_widget(local_hostname):
    """Construct the Bar widget class lazily (same reason as build_app)."""
    from textual.widgets import Static

    class Bar(Static):
        """
        One bar and the rows under it, drawn from whatever its context's
        results hold for the panels that feed it. Bars are focusable (tab /
        shift+tab cycle them, clicking one focuses it) so the single-bar
        refresh has a target when the mouse isn't over any. Resting the mouse
        on one says which panels feed it and how each went.
        """

        can_focus = True

        def __init__(self, bar, results):
            super().__init__(markup=False)
            self.auto_links = False  # links keep the look the rows give them
            self.bar = bar
            self.results = results

        def on_mount(self):
            self.redraw()

        # Textual sets has_focus and mouse_hover only after these have run
        def on_focus(self):
            self.call_later(self.pointed_at)

        def on_blur(self):
            self.call_later(self.pointed_at)

        def on_enter(self):
            self.call_later(self.pointed_at)

        def on_leave(self):
            self.call_later(self.pointed_at)

        def pointed_at(self):
            """The mouse or the focus came or went: light up what `u` would refresh, and name it by the keys."""
            self.redraw()
            self.app.show_keys()

        def redraw(self):
            lit = self.has_focus or self.mouse_hover
            self.update(Lines(lambda width: bar_block(
                self.bar, self.results, width, tui=True, focused=lit, local_hostname=local_hostname
            )))
            self.tooltip = Text("\n".join(
                fetch_note(panel, self.results[panel["name"]])
                for panel in self.bar["panels"] if panel["name"] in self.results
            )) or None

    return Bar


def build_context_widget(local_hostname):
    """Construct the Context widget class lazily (same reason as build_app)."""
    from textual.app import ComposeResult
    from textual.containers import Vertical
    from textual.widgets import Static

    Bar = build_bar_widget(local_hostname)

    class Context(Vertical):
        """
        One context: its band, then its bars. Contexts never share a row. It
        fetches its own panels, each in a worker thread on its own interval,
        and redraws the bars a panel feeds when that panel comes back. One
        that failed is tried again after RETRY_SECONDS, not a full interval.
        """

        def __init__(self, panels):
            super().__init__()
            self.panels = panels
            self.bars = context_bars(panels)
            self.results = {}  # panel name -> its latest PanelResult
            self.fetching = set()  # names of the panels being fetched right now
            self.retrying = set()  # names of the panels with another try on its way

        def compose(self) -> ComposeResult:
            yield Static(markup=False, classes="band")
            for bar in self.bars:
                yield Bar(bar, self.results)

        def on_mount(self):
            for panel in self.panels:
                self.refresh_panel(panel)
                self.set_interval(panel["interval"], partial(self.refresh_panel, panel))

        def refresh_panel(self, panel):
            self.fetching.add(panel["name"])
            self.redraw_band()
            self.run_worker(partial(self._fetch, panel), thread=True, group=panel["name"], exclusive=True)

        def _fetch(self, panel):
            result = fetch_panel(panel, CREDENTIALS_ROOT, local_hostname)
            self.app.call_from_thread(self._show, panel, result)

        def _show(self, panel, result):
            result = latest_result(self.results.get(panel["name"]), result)
            self.results[panel["name"]] = result
            if needs_retry(result) and panel["name"] not in self.retrying:
                self.retrying.add(panel["name"])
                self.set_timer(RETRY_SECONDS, partial(self._retry, panel))
            self.fetching.discard(panel["name"])
            self.redraw_band()
            for widget in self.query(Bar):
                if panel in widget.bar["panels"]:
                    widget.redraw()

        def _retry(self, panel):
            self.retrying.discard(panel["name"])
            if needs_retry(self.results[panel["name"]]):
                self.refresh_panel(panel)

        def redraw_band(self):
            self.query_one(".band", Static).update(Lines(lambda width: band_lines(
                self.panels, self.bars, self.results, width, self.fetching
            )))

    return Context


def panels_by_context(panels):
    """The panels of each context, in config-discovery order (one config's panels are contiguous)."""
    return [list(group) for _, group in groupby(panels, key=lambda panel: panel["_context"])]


def build_app(panels, local_hostname):
    """
    Construct the Textual app class lazily so --once (and the unit tests)
    never need textual imported at module import time.
    """
    from readable_utils.design_tokens import terminal_navy_textual_theme
    from textual.app import App, ComposeResult
    from textual.containers import VerticalScroll
    from textual.widgets import Static

    panels_by_name = {panel["name"]: panel for panel in panels}
    LogTailScreen = build_log_tail_screen()
    KeyScreen = build_key_screen()
    Context = build_context_widget(local_hostname)

    class StatusBoardApp(App):
        TITLE = "status board"
        BINDINGS = [
            ("q", "quit", "quit"),
            ("r", "refresh_all", "refresh all"),
            ("u", "refresh_pane", "refresh one"),
            ("question_mark", "show_key", "key"),
        ]
        CSS = """
        #keys { height: 1; }
        #board { height: 1fr; scrollbar-size-vertical: 1; }
        Context { height: auto; margin-bottom: 1; }
        Context Static { height: auto; }
        KeyScreen { align: center middle; }
        #key {
            width: 90;
            max-width: 100%;
            height: auto;
            max-height: 100%;
            border: round $primary;
            background: $surface;
            padding: 1 2;
        }
        LogTailScreen RichLog {
            border: round $primary;
            border-title-color: $accent;
            padding: 0 1;
        }
        """

        def __init__(self, *args, **kwargs):
            super().__init__(*args, **kwargs)
            # the shared readablecode "terminal navy" palette (same theme
            # herdstone's TUI registers), so the two boards read as one family
            self.register_theme(terminal_navy_textual_theme())
            self.theme = "terminal-navy"

        def compose(self) -> ComposeResult:
            with VerticalScroll(id="board"):
                for context_panels in panels_by_context(panels):
                    yield Context(context_panels)
            yield Static(markup=False, id="keys")

        def on_mount(self):
            self.query_one("#keys", Static).auto_links = False
            self.show_keys()
            self.set_interval(1.0, self.show_keys)

        def show_keys(self):
            """Redraw the line of keys, with the time and the bar `u` would refresh right now."""
            clock, target = time.strftime("%H:%M:%S"), target_title(self)
            # on the board itself, which may be under a popup or a log
            self.screen_stack[0].query_one("#keys", Static).update(
                Lines(lambda width: [key_bar(width, clock, target)])
            )

        def action_refresh_all(self):
            for context in self.query(Context):
                for panel in context.panels:
                    context.refresh_panel(panel)

        def action_refresh_pane(self):
            """
            Refresh the panels behind ONE bar: the bar under the mouse wins,
            else the focused one (tab cycles focus through the bars, and
            clicking one focuses it).
            """
            target = target_bar(self)
            if target is None:
                self.notify("point at a bar, or click it or tab to it, then press u")
                return
            for panel in target.bar["panels"]:
                target.parent.refresh_panel(panel)

        def action_show_key(self):
            self.push_screen(KeyScreen())

        def action_open_link(self, url, browser=None):
            open_link(url, browser)

        def action_view_log(self, panel_name, job):
            panel = panels_by_name[panel_name]
            command = panel["log_link"]["command"].format(job=shlex.quote(job))
            argv = build_ssh_argv(panel, CREDENTIALS_ROOT, local_hostname, command=command)
            self.push_screen(LogTailScreen(f"{panel_name} · {job}", argv))

    return StatusBoardApp


# %%
# Main #


def run_once(panels, local_hostname):
    """
    Fetch every panel concurrently and print the same board once (sanity
    check / headless use) - the herdstone fan-out idea, so it takes as long as
    the slowest panel instead of the sum of them.
    """
    console = Console()
    with ThreadPoolExecutor(max_workers=min(8, len(panels))) as pool:
        fetched = pool.map(lambda panel: fetch_panel(panel, CREDENTIALS_ROOT, local_hostname), panels)
        results = {panel["name"]: result for panel, result in zip(panels, fetched)}
    for context_panels in panels_by_context(panels):
        bars = context_bars(context_panels)
        lines = band_lines(context_panels, bars, results, console.width)
        for bar in bars:
            lines += bar_block(bar, results, console.width, local_hostname=local_hostname)
        console.print(*lines, sep="\n", end="\n\n")
    return 0


def parse_args(argv=None):
    parser = argparse.ArgumentParser(
        description="Long-lived TUI status board; panels come from <context>_statusboard.yaml "
        "configs discovered in sibling *_credentials repos (plus an optional "
        "statusboard.yaml in this repo)."
    )
    parser.add_argument("--once", action="store_true", help="fetch every panel once, print, and exit (no TUI)")
    parser.add_argument(
        "--add",
        action="store_true",
        help="interactive wizard: add a new panel to one of the statusboard configs",
    )
    parser.add_argument(
        "--config",
        default=None,
        help="load only this statusboard config file, skipping discovery (for testing)",
    )
    return parser.parse_args(argv)


def main(argv=None):
    args = parse_args(argv)
    if args.add:
        from utils.wizard_tools import run_wizard
        return run_wizard(CREDENTIALS_ROOT, REPO_ROOT)
    panels, config_paths = load_panels(CREDENTIALS_ROOT, REPO_ROOT, config_path=args.config)
    if not panels:
        print(
            "No statusboard panels found - add a <context>_statusboard.yaml to a sibling "
            "*_credentials repo, or run with --add to create one (see README.md)"
        )
        return 1
    local_hostname = get_uppercase_hostname() or ""
    print(f"configs: {', '.join(config_paths)}")
    if args.once:
        return run_once(panels, local_hostname)
    app_class = build_app(panels, local_hostname)
    app_class().run()
    return 0


if __name__ == "__main__":
    sys.exit(main())


# %%
