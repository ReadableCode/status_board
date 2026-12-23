# %%
# Imports #

import json
import os
import re
import shlex
import socket
import subprocess
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from urllib.parse import urlparse

import requests
import yaml
from readable_utils.host_stats_tools import (  # noqa: F401 - STATS_MARKER re-exported for callers
    HOST_STATS_COMMAND,
    STATS_MARKER,
    parse_host_stats,
    split_host_stats,
)
from readable_utils.inventory_tools import (
    credentials_context,
    find_credentials_dirs,
    find_host_record,
    find_inventory_paths,
    overlay_context,
)
from readable_utils.ssh_tools import (  # noqa: F401 - options/destination re-exported for callers
    SSH_BASE_OPTIONS,
)
from readable_utils.ssh_tools import build_ssh_argv as build_host_ssh_argv
from readable_utils.ssh_tools import (  # noqa: F401 - options/destination re-exported for callers
    ssh_destination,
)

# %%
# Variables #

PANEL_TYPES = ("ssh_command", "github_prs", "bitbucket_prs", "http_checks", "claude_usage")
# How an ssh_command panel's output is read: a cron board, a deploy report
# (both in board_tools), or shown line by line
VIEWS = ("text", "jobs", "deploys")

# Per-type defaults: refresh interval (seconds) and, where relevant, timeouts
DEFAULT_INTERVALS = {
    "ssh_command": 300, "github_prs": 180, "bitbucket_prs": 180, "http_checks": 120, "claude_usage": 300,
}
DEFAULT_SSH_TIMEOUT = 60
SSH_TRIES = 3  # how often one fetch connects when the tunnel comes up garbled, see tunnel_garbled
DEFAULT_HTTP_TIMEOUT = 30
# http_checks: per-site curl --max-time (seconds), overridable per panel
DEFAULT_PROBE_TIMEOUT = 10
# http_checks probe output markers. curl reads a -w format that STARTS with
# "@" from a file, so neither marker may begin with one (the @@STATS@@ style
# of the host-stats line is not reusable here).
SITE_MARKER = "==SITE=="
HTTP_CHECK_MARKER = "==CHECK=="
# sites pinned to a machine are also looked up by name; one marker line per name
DNS_MARKER = "==DNS=="
IPV4 = re.compile(r"\d{1,3}(\.\d{1,3}){3}")
HEX_COLOR = re.compile(r"#[0-9a-fA-F]{6}")
# the board color of a context whose config sets none
DEFAULT_COLOR = "#9fb0c3"
DEFAULT_GITHUB_API = "https://api.github.com"
# claude_usage: the stdlib-only script piped to `python3 -` on the panel's host
CLAUDE_USAGE_PROBE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "claude_usage_probe.py")
BITBUCKET_API = "https://api.bitbucket.org/2.0"

# PR check columns, in display order. Every check run / commit status on a
# PR's head commit is sorted by name (case-insensitive substring) into one of
# these columns so the board shows "lint ✓  tests ✓  sonar ✗" with the same
# three columns on every row, whatever each repo happens to run. Matching
# runs in CHECK_MATCH_ORDER: sonar first so "SonarQube Code Analysis" never
# lands in tests, then lint before tests so a combined "lint and test" job
# counts as lint. Checks that match no slot still count: a failing one is
# named in the row's "red:" list, so a red docker build is never hidden just
# because it has no column.
CHECK_SLOTS = (
    ("lint", ("lint", "ruff", "isort", "black", "flake8", "pre-commit", "mypy", "eslint", "prettier", "format")),
    ("tests", ("test", "pytest", "unit", "integration")),
    ("sonar", ("sonar", "quality gate")),
)
CHECK_MATCH_ORDER = ("sonar", "lint", "tests")
# Row grouping for the PR panels: a PR is either someone else's (and ready
# for my review or not) or mine (open or still a draft).
GROUP_OTHERS, GROUP_MINE = "others' PRs", "my PRs"
SUB_READY, SUB_NOT_READY, SUB_OPEN, SUB_DRAFTS = "ready for review", "not ready", "open", "drafts"

# The @@STATS@@ probe, its parser, and the ssh plumbing (base options, jump
# hops, identity files, the run-locally short-circuit) live in readable_utils
# so herdstone and this board can't drift apart - this module only keeps the
# panel-level wiring.
_split_host_stats = split_host_stats
_parse_host_stats = parse_host_stats


# %%
# Results #


class PanelResult:
    """
    Outcome of one panel fetch.

    kind is "ansi" (body: raw terminal text), "links" (body: one row per PR,
    see _pr_row), "sites" (body: one row per checked site, see
    http_check_rows) or "claude_usage" (body: the probe's report dict). A
    failed fetch has ok=False and the error text in body. summary is the one
    line the board shows when the mouse rests on a bar. stats is the parsed
    host-stats dict when the panel collects them (None otherwise, or when the
    remote failed to emit/parse them). alert marks a fetch that WORKED but
    found something wrong, such as a site down. refused marks a fetch the
    other end turned away for asking too often, which says nothing about what
    the panel watches: the TUI keeps the numbers it already has.
    """

    def __init__(self, ok, kind, body, summary="", stats=None, alert=False, refused=False):
        self.ok = ok
        self.kind = kind
        self.body = body
        self.summary = summary
        self.stats = stats
        self.alert = alert
        self.refused = refused
        self.fetched_at = time.time()

    @classmethod
    def error(cls, message, refused=False):
        return cls(False, "ansi", str(message), "error", refused=refused)


# %%
# Config discovery #


def discover_statusboard_configs(credentials_root, repo_root=None):
    """
    Locate every statusboard config to load: an optional ``statusboard.yaml``
    in this repo's root (tracked in the public repo, so secrets-free panels
    only) plus, for each sibling ``*_credentials`` repo, an optional
    ``<context>_statusboard.yaml`` - the same overlay pattern the dotfiles
    deploy tooling uses for manifests. Returns a list of
    (config_path, base_dir) pairs, overlays sorted for determinism.
    """
    configs = []
    if repo_root:
        main_config = os.path.join(repo_root, "statusboard.yaml")
        if os.path.exists(main_config):
            configs.append((main_config, repo_root))
    for credentials_dir in find_credentials_dirs(credentials_root):
        overlay = os.path.join(credentials_dir, f"{credentials_context(credentials_dir)}_statusboard.yaml")
        if os.path.exists(overlay):
            configs.append((overlay, credentials_dir))
    return configs


def load_panels(credentials_root, repo_root=None, config_path=None):
    """
    Load every discovered statusboard config, returning (panels, config_paths).
    Each panel is stamped with ``_base_dir`` (its config's repo root, which
    env_file paths resolve against and whose host inventory is searched
    first), ``_config`` (for error messages), and what its config says about
    the whole context: ``_context``, ``_color`` and ``_machines``. Panel names
    must be unique across ALL loaded configs.

    Passing config_path (the --config test escape hatch) loads only that file,
    base_dir its containing directory, skipping discovery.
    """
    if config_path:
        located = [(config_path, os.path.dirname(os.path.abspath(config_path)))]
    else:
        located = discover_statusboard_configs(credentials_root, repo_root)
    panels = []
    seen: dict = {}
    for path, base_dir in located:
        config = _parse_config_file(path)
        for panel in config["panels"]:
            if panel["name"] in seen:
                raise ValueError(
                    f"Duplicate statusboard panel name '{panel['name']}' in {path} "
                    f"(already defined in {seen[panel['name']]})"
                )
            seen[panel["name"]] = path
            panel["_base_dir"] = base_dir
            panel["_config"] = path
            # context token for visual grouping: the credentials repo the
            # panel travels with ("acme", "personal", ...), or this repo's
            # own directory name for the root config
            panel["_context"] = overlay_context(base_dir)
            panel["_color"] = config["color"]
            panel["_machines"] = config["machines"]
            _place_on_machines(panel, credentials_root)
            panels.append(panel)
    return panels, [path for path, _ in located]


def _parse_config_file(config_path):
    """
    Parse and validate one statusboard config: a mapping with the context's
    ``panels`` list, its ``color`` on the board, and optional ``machines``
    (``{name: {about, note}}``, the text shown on a machine's bar).
    """
    with open(config_path, "r", encoding="utf-8") as file_handle:
        config = yaml.safe_load(file_handle) or {}
    if not isinstance(config, dict):
        raise ValueError(f"Statusboard config {config_path} must be a YAML mapping with a 'panels' list")
    unknown = sorted(set(config) - {"color", "machines", "panels"})
    if unknown:
        raise ValueError(f"Statusboard config {config_path} has unknown keys: {', '.join(map(str, unknown))}")
    color = config.get("color") or DEFAULT_COLOR
    if not HEX_COLOR.fullmatch(str(color)):
        raise ValueError(f"Statusboard config {config_path}: color must be a quoted \"#rrggbb\" value: {color}")
    machines = config.get("machines") or {}
    if not isinstance(machines, dict) or not all(isinstance(about, dict) for about in machines.values()):
        raise ValueError(f"Statusboard config {config_path}: machines must map each name to {{about, note}}")
    panels = config.get("panels") or []
    if not isinstance(panels, list):
        raise ValueError(f"Statusboard config {config_path}: panels must be a list")
    for panel in panels:
        _validate_panel(panel, config_path)
        panel.setdefault("interval", DEFAULT_INTERVALS[panel["type"]])
    return {"color": color, "machines": machines, "panels": panels}


def _place_on_machines(panel, credentials_root):
    """
    Resolve which machine's bar a panel's rows go under. An ssh_command panel
    sits on the machine it runs on, a site on its own ``machine`` or its
    panel's. Inventory aliases become the inventory name, so a panel and a
    site that name one box differently still share its bar; a name the
    inventories do not know is kept as written. A site with a ``port`` and no
    address of its own takes its machine's, for the ip:port on its row.
    """
    def locate(token):
        try:
            record = find_host(token, panel["_base_dir"], credentials_root)
        except ValueError:
            return token, None
        return record["name"], record.get("hostname")

    if panel["type"] == "ssh_command":
        panel["machine"] = locate(panel.get("machine") or panel["host"])[0]
    if panel["type"] != "http_checks":
        return
    known: dict = {}
    for site in panel["sites"]:
        token = site.get("machine") or panel.get("machine")
        if not token:
            continue
        if token not in known:
            known[token] = locate(token)
        site["machine"], address = known[token]
        if site.get("port") and IPV4.fullmatch(str(address)):
            site["_address"] = address


def _validate_panel(panel, config_path):
    if not isinstance(panel, dict) or "name" not in panel or "type" not in panel:
        raise ValueError(f"Statusboard panel must be a mapping with 'name' and 'type' keys ({config_path}): {panel}")
    if panel["type"] not in PANEL_TYPES:
        raise ValueError(
            f"Statusboard panel '{panel['name']}' in {config_path} has unknown type '{panel['type']}' "
            f"(expected one of {', '.join(PANEL_TYPES)})"
        )
    required = {
        "ssh_command": ("host", "command"),
        "github_prs": ("token_env",),
        "bitbucket_prs": ("workspace", "username_env", "app_password_env"),
        "http_checks": ("sites",),
        "claude_usage": (),
    }[panel["type"]]
    missing = [key for key in required if not panel.get(key)]
    if panel.get("host_stats"):
        if panel["type"] != "ssh_command":
            raise ValueError(
                f"Statusboard panel '{panel['name']}' in {config_path}: "
                f"host_stats is only supported on ssh_command panels"
            )
        # a stats-only panel is valid: host_stats stands in for the command
        missing = [key for key in missing if key != "command"]
    if missing:
        raise ValueError(
            f"Statusboard panel '{panel['name']}' in {config_path} "
            f"(type {panel['type']}) is missing required keys: {', '.join(missing)}"
        )
    if panel.get("machine") is not None and not isinstance(panel["machine"], str):
        raise ValueError(f"Statusboard panel '{panel['name']}' in {config_path}: machine must be a name")
    if panel.get("view") is not None:
        _validate_view(panel, config_path)
    if panel.get("log_link"):
        _validate_log_link(panel, config_path)
    if panel.get("alert_pattern") is not None:
        _validate_alert_pattern(panel, config_path)
    if panel["type"] == "http_checks":
        _validate_sites(panel, config_path)
    if panel.get("ignore_checks") is not None:
        _validate_ignore_checks(panel, config_path)
    if panel["type"] == "claude_usage" and panel.get("jump") and not panel.get("host"):
        raise ValueError(f"Statusboard panel '{panel['name']}' in {config_path}: jump needs a host to hop to")


def _validate_view(panel, config_path):
    """
    ``view`` says how to read an ssh_command panel's output: ``jobs`` (a cron
    board), ``deploys`` (a deploy report) or ``text`` (the default). A jobs
    view needs an ``alert_pattern``, the one thing that decides which rows
    are failures: without it a failed job would sit among the healthy ones.
    """
    prefix = f"Statusboard panel '{panel['name']}' in {config_path}"
    if panel["type"] != "ssh_command" or not panel.get("command"):
        raise ValueError(f"{prefix}: view is only supported on ssh_command panels with a command")
    if panel["view"] not in VIEWS:
        raise ValueError(f"{prefix}: view must be one of {', '.join(VIEWS)}")
    if panel["view"] == "jobs" and not panel.get("alert_pattern"):
        raise ValueError(f"{prefix}: view: jobs needs an alert_pattern to tell a failed row")


def _validate_ignore_checks(panel, config_path):
    """
    ``ignore_checks`` is a non-empty list of ``{name, repo?}`` rules on a PR
    panel: a failed check whose name contains ``name`` (case-insensitive) in
    a repo whose name contains ``repo`` (any repo when omitted) is shown as
    "ignored" instead of red, and does not make the PR "not ready". For the
    one repo whose quality gate is known to fail on every PR and is merged
    red anyway - the board must agree with the review workflow on that.
    """
    prefix = f"Statusboard panel '{panel['name']}' in {config_path}"
    if panel["type"] not in ("github_prs", "bitbucket_prs"):
        raise ValueError(f"{prefix}: ignore_checks is only supported on github_prs and bitbucket_prs panels")
    rules = panel["ignore_checks"]
    if not isinstance(rules, list) or not rules:
        raise ValueError(f"{prefix}: ignore_checks must be a non-empty list of {{name, repo}} mappings")
    for rule in rules:
        if not isinstance(rule, dict) or not rule.get("name"):
            raise ValueError(f"{prefix}: every ignore_checks rule needs a name (check-name substring): {rule}")


def _validate_sites(panel, config_path):
    """
    ``sites`` is a non-empty list of ``{url, name?, expect?, insecure?,
    resolve?, machine?, port?, ip_link?}`` mappings: ``expect`` is the status
    code (or list of codes) that counts as up (default: any 2xx/3xx),
    ``insecure`` skips certificate verification for self-signed internal
    hosts, ``resolve`` pins the url's host name to that IPv4 address (the box
    the check is about, whatever DNS says today), ``machine`` names the
    machine the site runs on (a panel-level ``machine`` covers every site),
    ``port`` is the app's own port when it differs from the url's (shown and
    linked, never probed), and ``ip_link: false`` shows the ip:port as plain
    text, for a site that only answers to its name. An optional
    ``host``/``jump`` pair moves the probe to that machine (through the usual
    ssh chain) - a jump without a host has nothing to hop to.
    """
    prefix = f"Statusboard panel '{panel['name']}' in {config_path}"
    sites = panel["sites"]
    if not isinstance(sites, list) or not sites:
        raise ValueError(f"{prefix}: sites must be a non-empty list of {{url, name, expect, insecure}} mappings")
    for site in sites:
        _validate_site(site, prefix)
    if panel.get("jump") and not panel.get("host"):
        raise ValueError(f"{prefix}: jump needs a host to hop to")


def _validate_site(site, prefix):
    """One entry of an http_checks panel's ``sites`` list."""
    if not isinstance(site, dict) or not site.get("url"):
        raise ValueError(f"{prefix}: every site needs a url: {site}")
    if not re.match(r"https?://", str(site["url"])):
        raise ValueError(f"{prefix}: site url must start with http:// or https://: {site['url']}")
    expect = site.get("expect")
    if expect is not None:
        codes = expect if isinstance(expect, list) else [expect]
        if not codes or not all(isinstance(code, int) and not isinstance(code, bool) for code in codes):
            raise ValueError(f"{prefix}: site expect must be a status code or list of codes: {site['url']}")
    resolve = site.get("resolve")
    if resolve is not None and not IPV4.fullmatch(str(resolve)):
        raise ValueError(f"{prefix}: site resolve must be an IPv4 address: {site['url']}")
    port = site.get("port")
    if port is not None and (isinstance(port, bool) or not isinstance(port, int)):
        raise ValueError(f"{prefix}: site port must be a port number: {site['url']}")
    if site.get("machine") is not None and not isinstance(site["machine"], str):
        raise ValueError(f"{prefix}: site machine must be a name: {site['url']}")
    if not isinstance(site.get("ip_link", True), bool):
        raise ValueError(f"{prefix}: site ip_link must be true or false: {site['url']}")


def _validate_alert_pattern(panel, config_path):
    """
    ``alert_pattern`` flags lines of an ssh_command panel like a down site: a
    regex matched against each line of the output (colors stripped). A
    matching line is red, turns its machine's dot red and is counted on its
    context's band; on a ``view: jobs`` board it is a failed job.
    """
    prefix = f"Statusboard panel '{panel['name']}' in {config_path}"
    if panel["type"] != "ssh_command":
        raise ValueError(f"{prefix}: alert_pattern is only supported on ssh_command panels")
    if not isinstance(panel["alert_pattern"], str) or not panel["alert_pattern"]:
        raise ValueError(f"{prefix}: alert_pattern must be a non-empty regex string")
    try:
        re.compile(panel["alert_pattern"])
    except re.error as error:
        raise ValueError(f"{prefix}: alert_pattern does not compile: {error}")


def _validate_log_link(panel, config_path):
    """
    ``log_link`` makes an ssh_command panel's output rows clickable: ``pattern``
    is a regex whose first capture group pulls a job token out of each output
    line, and ``command`` is the remote command (with ``{job}`` substituted)
    the TUI streams in a follow pane when the row is clicked.
    """
    prefix = f"Statusboard panel '{panel['name']}' in {config_path}"
    if panel["type"] != "ssh_command":
        raise ValueError(f"{prefix}: log_link is only supported on ssh_command panels")
    log_link = panel["log_link"]
    if not isinstance(log_link, dict) or not log_link.get("pattern") or not log_link.get("command"):
        raise ValueError(f"{prefix}: log_link must be a mapping with 'pattern' and 'command' keys")
    try:
        compiled = re.compile(log_link["pattern"])
    except re.error as error:
        raise ValueError(f"{prefix}: log_link pattern does not compile: {error}")
    if compiled.groups < 1:
        raise ValueError(f"{prefix}: log_link pattern needs a capture group (the job token)")
    if "{job}" not in log_link["command"]:
        raise ValueError(f"{prefix}: log_link command must contain a {{job}} placeholder")


# %%
# Host inventory #


def find_host(token, base_dir, credentials_root):
    """
    Resolve a panel's host token (inventory ``name`` or one of its
    ``aliases``, case-insensitive) to its full inventory record. The config's
    own credentials repo inventory is searched first, then every other sibling
    inventory, so a panel travels with the repo that knows its hosts but can
    still reference machines declared elsewhere.
    """
    inventory_paths = []
    for filename in (f"{credentials_context(base_dir)}_hosts.json", "hosts.json"):
        path = os.path.join(base_dir, filename)
        if os.path.exists(path):
            inventory_paths.append(path)
            break
    inventory_paths += [path for path in find_inventory_paths(credentials_root) if path not in inventory_paths]
    return find_host_record(token, inventory_paths)


def panel_command(panel):
    """
    The remote command an ssh_command panel actually runs: its own command,
    the host-stats one-liner, or both - stats separated from the command's
    output by a blank line so the board reads as output-then-footer.
    """
    if not panel.get("host_stats"):
        return panel["command"]
    if not panel.get("command"):
        return HOST_STATS_COMMAND
    return f"{panel['command']}; echo; {HOST_STATS_COMMAND}"


def build_ssh_argv(panel, credentials_root, local_hostname="", command=None):
    """
    Build the full argv for an ssh_command panel, resolving ``host`` and the
    optional ``jump`` hop from the host inventories. ``command`` overrides
    the panel's own command (same host/hop chain) - used by the log-follow
    pane to stream a tail over the connection the panel already defines.

    The chain semantics (jump-hop injection, skip-the-hop-when-this-machine-
    IS-the-jump, identity_file/port support, and running the command locally
    when the target IS this machine) live in readable_utils.ssh_tools, shared
    with herdstone.
    """
    target = find_host(panel["host"], panel["_base_dir"], credentials_root)
    jump = find_host(panel["jump"], panel["_base_dir"], credentials_root) if panel.get("jump") else None
    return build_host_ssh_argv(
        target, command or panel_command(panel), jump=jump, local_hostname=local_hostname
    )


# %%
# Secrets #


def resolve_secret(panel, key):
    """
    Look up the env var named by panel[key]: the real environment wins, then
    the panel's optional ``env_file`` (path relative to the panel's config
    repo - so tokens live in the gitignored/private env files, never in the
    statusboard configs themselves).
    """
    var_name = panel[key]
    value = os.environ.get(var_name)
    if value:
        return value
    env_file = panel.get("env_file")
    if env_file:
        env_path = os.path.join(panel["_base_dir"], os.path.expanduser(env_file))
        if not os.path.exists(env_path):
            raise ValueError(f"'{panel['name']}': env_file {env_path} does not exist")
        value = _parse_env_file(env_path).get(var_name)
        if value:
            return value
    raise ValueError(
        f"'{panel['name']}': env var {var_name} is not set"
        + (f" and not found in {panel['env_file']}" if panel.get("env_file") else " (no env_file configured)")
    )


def _parse_env_file(path):
    """KEY=value lines (optional ``export``, quotes stripped); comments and non-kv lines ignored."""
    values = {}
    with open(path, "r", encoding="utf-8") as file_handle:
        for line in file_handle:
            line = line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            key, _, value = line.partition("=")
            key = key.replace("export ", "", 1).strip()
            value = value.strip().strip("'\"")
            if key:
                values[key] = value
    return values


# %%
# Fetchers #


def ssh_route(panel, credentials_root):
    """The machine a panel's command runs on, and the one it is reached through, by their inventory names."""
    tokens = [panel[key] for key in ("host", "jump") if panel.get(key)]
    return " through ".join(find_host(token, panel["_base_dir"], credentials_root)["name"] for token in tokens)


def tunnel_garbled(returncode, output):
    """
    Whether ssh gave up on a garbled greeting. A Windows jump host now and
    then loses the first packet of a tunnel it has just opened, the line where
    the machine behind it says which ssh it speaks, so ssh reads the next
    packet as that line and quits. It has not logged in yet, so the command
    has not run.
    """
    return returncode == 255 and "banner exchange" in output and "invalid format" in output


def run_ssh(argv, **kwargs):
    """Run a panel's argv and capture its output, connecting again at once when the tunnel came up garbled."""
    for _ in range(SSH_TRIES):
        completed = subprocess.run(
            # Explicit utf-8, not text=True: the remote output is utf-8 (the
            # board glyphs), and on Windows text mode decodes with the ANSI
            # codepage - the decode error kills subprocess's reader thread and
            # stdout comes back None even on a successful run.
            argv, capture_output=True, encoding="utf-8", errors="replace", **kwargs,
        )
        if not tunnel_garbled(completed.returncode, completed.stderr):
            break
    return completed


def ssh_failure(panel, credentials_root, completed):
    """Why a panel's command brought nothing back: ssh never got there (it exits 255 itself) or the command failed."""
    route = ssh_route(panel, credentials_root)
    detail = completed.stderr.strip() or "no error message"
    if completed.returncode == 255:
        return f"ssh to {route} failed: {detail}"
    return f"the command on {route} exited {completed.returncode}: {detail}"


def fetch_ssh_command(panel, credentials_root, local_hostname=""):
    """Run the panel's command over ssh (through the jump hop if configured) and capture its output."""
    argv = build_ssh_argv(panel, credentials_root, local_hostname)
    timeout = panel.get("timeout", DEFAULT_SSH_TIMEOUT)
    try:
        completed = run_ssh(argv, timeout=timeout, stdin=subprocess.DEVNULL)
    except subprocess.TimeoutExpired:
        return PanelResult.error(f"ssh to {ssh_route(panel, credentials_root)} timed out after {timeout}s")
    except FileNotFoundError:
        return PanelResult.error("ssh not found on PATH")
    if completed.returncode != 0 and not completed.stdout.strip():
        return PanelResult.error(ssh_failure(panel, credentials_root, completed))
    output = completed.stdout.rstrip()
    stats = None
    if panel.get("host_stats"):
        output, stats = _split_host_stats(output)
    summary = f"exit {completed.returncode}"
    alerts = count_alert_lines(output, panel.get("alert_pattern"))
    if alerts:
        summary += f" · {alerts} alert{'s' if alerts > 1 else ''}"
    return PanelResult(True, "ansi", output, summary, stats=stats, alert=alerts > 0)


ANSI_ESCAPE = re.compile(r"\x1b\[[0-9;?]*[A-Za-z]")


def count_alert_lines(output, pattern):
    """How many output lines match the panel's alert_pattern, matched on the text without its colors."""
    if not pattern:
        return 0
    compiled = re.compile(pattern)
    return sum(1 for line in ANSI_ESCAPE.sub("", output).splitlines() if compiled.search(line))


def curl_argv(site, max_time, devnull=os.devnull):
    """
    The curl argv that probes one site: a plain GET with the body discarded,
    no redirect following (a 3xx to a login page means the site IS up), a
    hard per-request deadline, and one machine-readable trailer line
    (``==CHECK== <http_code> <time_total>``) the parser reads back. Errors
    stay on stderr as curl's own ``curl: (N) reason`` line, which the caller
    merges into the same stream. ``devnull`` is the probing host's null
    device (``/dev/null`` when the probe runs over ssh on a POSIX host).
    """
    argv = ["curl", "-sS", "-o", devnull, "--max-time", str(max_time)]
    if site.get("insecure"):
        argv.append("-k")
    if site.get("resolve"):
        parsed = urlparse(str(site["url"]))
        port = parsed.port or (443 if parsed.scheme == "https" else 80)
        argv += ["--resolve", f"{parsed.hostname}:{port}:{site['resolve']}"]
    argv += ["-w", f"{HTTP_CHECK_MARKER} %{{http_code}} %{{time_total}}\\n", str(site["url"])]
    return argv


def http_checks_command(panel):
    """
    One POSIX sh command line that probes every site of an http_checks panel
    from a remote host: each site's curl, prefixed with a ``==SITE== <index>``
    line so the output splits back into per-site blocks. Same curl flags as
    the local probe, so the two vantage points are parsed and rendered
    identically. Requires curl and a POSIX shell on the host (Linux/macOS).
    """
    max_time = panel.get("max_time", DEFAULT_PROBE_TIMEOUT)
    parts = []
    for index, site in enumerate(panel["sites"]):
        argv = curl_argv(site, max_time, devnull="/dev/null")
        parts.append(f"echo '{SITE_MARKER} {index}'; {shlex.join(argv)} 2>&1")
    for name in dns_names(panel["sites"]):
        parts.append(f"echo '{DNS_MARKER} {name}'; getent ahostsv4 {shlex.quote(name)} | awk '{{print $1}}' | sort -u")
    return "; ".join(parts)


def dns_names(sites):
    """
    The host names a panel looks up, in config order: those of the sites
    pinned to a box with ``resolve``, where DNS may be sending the name
    somewhere else. A site probed by its plain url was reached through DNS
    already, so there is nothing to look up.
    """
    names = []
    for site in sites:
        host = urlparse(str(site["url"])).hostname or ""
        if site.get("machine") and site.get("resolve") and not IPV4.fullmatch(host) and host not in names:
            names.append(host)
    return names


def parse_dns_blocks(output):
    """Remote probe output -> {name: [ipv4, ...]} from the ==DNS== blocks (empty list when it does not resolve)."""
    answers: dict = {}
    current = None
    for line in output.splitlines():
        if line.startswith(DNS_MARKER):
            current = line[len(DNS_MARKER):].strip()
            answers[current] = []
        elif line.startswith(SITE_MARKER):
            current = None
        elif current is not None and IPV4.fullmatch(line.strip()):
            answers[current].append(line.strip())
    return answers


def resolve_locally(names):
    """{name: [ipv4, ...]} looked up from this machine, for a board probing locally."""
    answers = {}
    for name in names:
        try:
            answers[name] = sorted(set(socket.gethostbyname_ex(name)[2]))
        except OSError:
            answers[name] = []
    return answers


def site_address(site):
    """
    The IP a site's row shows: the one its check is pinned to, its url's host
    when that is already an IP, else its machine's (see _place_on_machines).
    """
    host = urlparse(str(site["url"])).hostname or ""
    return site.get("resolve") or (host if IPV4.fullmatch(host) else site.get("_address"))


def machine_addresses(sites):
    """{machine: {ip, ...}}: the addresses each machine's sites sit on."""
    addresses: dict = {}
    for site in sites:
        if site.get("machine") and site_address(site):
            addresses.setdefault(site["machine"], set()).add(site_address(site))
    return addresses


def domains_here(sites, dns):
    """
    Per site, whether its domain points at the machine the row sits under:
    True when its DNS answer is one of that machine's addresses, False when it
    points anywhere else or does not resolve, None when there is nothing to
    judge by (the name was not looked up).
    """
    addresses = machine_addresses(sites)
    here = []
    for site in sites:
        host = urlparse(str(site["url"])).hostname or ""
        if not site.get("resolve") or host not in dns:
            here.append(None)
        else:
            here.append(bool(set(dns[host]) & addresses.get(site.get("machine"), set())))
    return here


def split_site_blocks(output):
    """Remote probe output -> {site_index: that site's curl output}, keyed by the ==SITE== lines."""
    blocks: dict = {}
    current = None
    for line in output.splitlines():
        if line.startswith(DNS_MARKER):
            current = None
        elif line.startswith(SITE_MARKER):
            try:
                current = int(line.split()[1])
            except (IndexError, ValueError):
                current = None
                continue
            blocks[current] = []
        elif current is not None:
            blocks[current].append(line)
    return {index: "\n".join(lines) for index, lines in blocks.items()}


def parse_http_check(output):
    """
    One site's merged curl output -> ``{"code", "seconds", "error"}``.
    ``code`` is the HTTP status (0 when no response was received - curl still
    prints its -w trailer on failure), ``error`` curl's own reason line minus
    the ``curl:`` prefix, or a generic one when curl printed nothing at all.
    """
    code, seconds, error = None, None, None
    for line in output.splitlines():
        if line.startswith(HTTP_CHECK_MARKER):
            fields = line.split()
            try:
                code, seconds = int(fields[1]), float(fields[2])
            except (IndexError, ValueError):
                continue
        elif line.startswith("curl:"):
            error = line[len("curl:"):].strip()
    if code is None and error is None:
        error = "no response from curl"
    return {"code": code or 0, "seconds": seconds, "error": error}


def site_is_up(site, check):
    """A site is up when it answered with an expected code (any 2xx/3xx unless ``expect`` narrows it)."""
    code = check["code"]
    if not code:
        return False
    expect = site.get("expect")
    if expect is None:
        return 200 <= code < 400
    return code in (expect if isinstance(expect, list) else [expect])


def site_label(site):
    """The row text for a site: its name, else the url's host (and port)."""
    if site.get("name"):
        return str(site["name"])
    url = str(site["url"])
    return re.sub(r"^https?://", "", url).split("/", 1)[0] or url


def site_endpoint(site):
    """
    ``(ip:port, url)`` for a site with an address: its ``port`` when set, else
    the url's. The url opens the same page straight from that ip:port, and is
    None with ``ip_link: false``. An app's own ``port`` is plain http, the
    proxy in front of it being what adds https.
    """
    address = site_address(site)
    if not address:
        return None, None
    parsed = urlparse(str(site["url"]))
    url_port = parsed.port or (443 if parsed.scheme == "https" else 80)
    port = site.get("port") or url_port
    endpoint = f"{address}:{port}"
    if not site.get("ip_link", True):
        return endpoint, None
    scheme = parsed.scheme if port == url_port else "http"
    return endpoint, parsed._replace(scheme=scheme, netloc=endpoint).geturl()


def http_check_rows(sites, checks, here=None):
    """
    Turn per-site probe results into rows and a summary. Returns (rows,
    summary, down_count). Each row has the site's ``name``, its ``status``
    (the response time when up, the code or DOWN when not), the ``endpoint``
    (ip:port) with the ``ip_url`` it opens, and the ``domain`` with the
    ``url`` it opens - no domain when ``here`` says DNS sends it to another
    box. A down row carries curl's reason, if any, in ``reason``.
    """
    here = here or [None] * len(sites)
    rows, down = [], 0
    for site, check, points_here in zip(sites, checks, here):
        up = site_is_up(site, check)
        if up:
            status = f"{check['seconds'] * 1000:.0f}ms"
        else:
            down += 1
            status = str(check["code"] or "DOWN")
        host = urlparse(str(site["url"])).hostname or ""
        has_domain = bool(host) and not IPV4.fullmatch(host) and points_here is not False
        endpoint, ip_url = site_endpoint(site)
        rows.append({
            "up": up,
            "name": site_label(site),
            "status": status,
            "endpoint": endpoint,
            "ip_url": ip_url,
            "domain": host if has_domain else None,
            "url": str(site["url"]),
            "reason": None if up else check["error"],
            "machine": site.get("machine"),
        })
    up_count = len(sites) - down
    summary = f"all {up_count} up" if not down else f"{up_count} up · {down} DOWN"
    return rows, summary, down


def _run_local_http_checks(sites, max_time):
    """Probe every site from this machine, concurrently - one curl process per site, no shell."""
    def probe(site):
        argv = curl_argv(site, max_time)
        try:
            completed = subprocess.run(
                argv, capture_output=True, encoding="utf-8", errors="replace",
                timeout=max_time + 5, stdin=subprocess.DEVNULL,
            )
        except subprocess.TimeoutExpired:
            return f"curl: (28) no answer within {max_time}s"
        return f"{completed.stdout}\n{completed.stderr}"

    with ThreadPoolExecutor(max_workers=min(8, len(sites))) as pool:
        return dict(enumerate(pool.map(probe, sites)))


def fetch_http_checks(panel, credentials_root, local_hostname=""):
    """
    Probe each site with curl and report up/down per site. With ``host`` set
    the probes run on that machine over the same ssh chain an ssh_command
    panel uses (jump hop included) - the way to watch sites that are only
    reachable from inside a network, from wherever the board happens to run.
    When the chain resolves the host to THIS machine (the board is running
    on the vantage host) or no host is set, curl runs locally per site - no
    shell involved, so a Windows board works too.
    """
    sites = panel["sites"]
    max_time = panel.get("max_time", DEFAULT_PROBE_TIMEOUT)
    argv = None
    if panel.get("host"):
        argv = build_ssh_argv(panel, credentials_root, local_hostname, command=http_checks_command(panel))
    if argv is None or argv[0] != "ssh":
        try:
            outputs = _run_local_http_checks(sites, max_time)
        except FileNotFoundError:
            return PanelResult.error("curl not found on PATH")
        dns = resolve_locally(dns_names(sites))
    else:
        timeout = panel.get("timeout", DEFAULT_SSH_TIMEOUT)
        try:
            completed = run_ssh(argv, timeout=timeout, stdin=subprocess.DEVNULL)
        except subprocess.TimeoutExpired:
            return PanelResult.error(f"ssh to {ssh_route(panel, credentials_root)} timed out after {timeout}s")
        except FileNotFoundError:
            return PanelResult.error("ssh not found on PATH")
        # the script's exit status is the LAST curl's, so a down site makes
        # ssh exit non-zero with the probe output intact - only an empty
        # stdout means the chain itself failed
        if not completed.stdout.strip():
            return PanelResult.error(ssh_failure(panel, credentials_root, completed))
        outputs = split_site_blocks(completed.stdout)
        dns = parse_dns_blocks(completed.stdout)
    checks = [parse_http_check(outputs.get(index, "")) for index in range(len(sites))]
    rows, summary, down = http_check_rows(sites, checks, domains_here(sites, dns))
    if panel.get("host"):
        summary += f" · from {panel['host']}"
    return PanelResult(True, "sites", rows, summary, alert=down > 0)


def run_claude_usage_probe(panel, credentials_root, local_hostname=""):
    """
    Pipe the probe script to python3 on the panel's host over the usual ssh
    chain (jump hop included) and parse the one JSON line it prints. With no
    host, or when the chain resolves the host to THIS machine, the board's
    own interpreter runs the probe - no shell, so a Windows board works too.
    Returns (report, error), error None on success.
    """
    argv = None
    if panel.get("host"):
        argv = build_ssh_argv(panel, credentials_root, local_hostname, command="python3 -")
    if argv is None or argv[0] != "ssh":
        argv = [sys.executable, "-"]
    with open(CLAUDE_USAGE_PROBE, "r", encoding="utf-8") as file_handle:
        script = file_handle.read()
    timeout = panel.get("timeout", DEFAULT_SSH_TIMEOUT)
    try:
        completed = run_ssh(argv, input=script, timeout=timeout)
    except subprocess.TimeoutExpired:
        where = f"ssh to {ssh_route(panel, credentials_root)}" if argv[0] == "ssh" else "the usage probe"
        return None, f"{where} timed out after {timeout}s"
    except FileNotFoundError:
        return None, f"{argv[0]} not found on PATH"
    lines = completed.stdout.strip().splitlines()
    try:
        return json.loads(lines[-1]), None
    except (IndexError, ValueError):
        if argv[0] == "ssh":
            return None, ssh_failure(panel, credentials_root, completed)
        return None, completed.stderr.strip() or completed.stdout.strip() or f"probe exited {completed.returncode}"


def claude_usage_limits(usage):
    """
    The plan limits in a usage-endpoint response, as rows of
    ``{"label", "percent", "resets_at", "severity"}`` (resets_at an aware
    datetime or None). The response's ``limits`` array is authoritative - the
    same rows the desktop app's Usage page draws: session, weekly_all and one
    weekly_scoped row per model or surface with its own cap. The top-level
    five_hour / seven_day dicts carry the same numbers and are only read when
    a response has no limits array. Every other top-level key (the codenamed
    ones) is a feature flag and ignored.
    """
    rows = []
    for limit in usage.get("limits") or []:
        kind = limit.get("kind") or limit.get("group") or "limit"
        scope = limit.get("scope") or {}
        if kind == "session":
            label = "session"
        elif kind == "weekly_all":
            label = "weekly"
        elif kind == "weekly_scoped":
            label = f"weekly {(scope.get('model') or {}).get('display_name') or scope.get('surface') or 'scoped'}"
        else:
            label = kind.replace("_", " ")
        rows.append({
            "label": label,
            "percent": float(limit.get("percent") or 0),
            "resets_at": _parse_reset(limit.get("resets_at")),
            "severity": limit.get("severity"),
        })
    if rows:
        return rows
    for key, label in (("five_hour", "session"), ("seven_day", "weekly")):
        window = usage.get(key)
        if isinstance(window, dict) and window.get("utilization") is not None:
            rows.append({
                "label": label,
                "percent": float(window["utilization"]),
                "resets_at": _parse_reset(window.get("resets_at")),
                "severity": None,
            })
    return rows


def claude_spend(usage):
    """
    The usage-credits row (``{"label", "percent", "used", "limit"}``, money
    already formatted) when the account has credits switched on, else None.
    The amounts are minor units scaled by their exponent.
    """
    spend = usage.get("spend") or {}
    if not spend.get("enabled"):
        return None

    def money(amount):
        if not isinstance(amount, dict) or amount.get("amount_minor") is None:
            return None
        value = f"{amount['amount_minor'] / 10 ** int(amount.get('exponent') or 0):,.2f}".removesuffix(".00")
        currency = amount.get("currency") or ""
        return f"${value}" if currency == "USD" else f"{value} {currency}".strip()

    return {
        "label": "credits",
        "percent": float(spend.get("percent") or 0),
        "used": money(spend.get("used")),
        "limit": money(spend.get("limit")),
    }


def _parse_reset(value):
    """resets_at arrives as ISO-8601 (maybe with a trailing Z) or epoch seconds; None when absent."""
    if value in (None, ""):
        return None
    if isinstance(value, (int, float)):
        return datetime.fromtimestamp(float(value), tz=timezone.utc)
    try:
        parsed = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except ValueError:
        return None
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)


def compact_count(value):
    """Token counts for the board: 874, 16.5k, 841k, 7.2M, 365M, 1.3B."""
    for size, suffix in ((1e9, "B"), (1e6, "M"), (1e3, "k")):
        if value >= size:
            scaled = value / size
            return f"{scaled:.1f}{suffix}" if scaled < 100 else f"{scaled:.0f}{suffix}"
    return str(int(value))


def claude_plan_label(report):
    """claude.ai plan for the panel: the subscription, plus the rate-limit tier when it says more (max 20x)."""
    plan = report.get("subscription") or "claude.ai"
    tier = (report.get("tier") or "").replace("default_claude_", "")
    if tier and tier != plan and tier.startswith(plan):
        plan = tier.replace("_", " ")
    return plan


def fetch_claude_usage(panel, credentials_root, local_hostname=""):
    """
    Claude usage for whatever connection the host's Claude Code is configured
    for (see claude_usage_probe.py): plan limits with what is left and when
    each resets on a claude.ai subscription, or this host's token tally on
    Bedrock, which has no allowance. The probe only reads - it never
    refreshes a token - so a stale login shows as an error until claude next
    runs there.
    """
    report, error = run_claude_usage_probe(panel, credentials_root, local_hostname)
    if error:
        return PanelResult.error(error)
    if report.get("error"):
        where = f" on {report['host']}" if report.get("host") else ""
        plan = claude_plan_label(report) if report.get("mode") == "subscription" else report.get("mode")
        return PanelResult.error(f"{plan}{where}: {report['error']}", refused=report.get("refused", False))
    if report["mode"] == "bedrock":
        today = report["tokens"]["today"]
        summary = f"bedrock · {compact_count(today['output'])} out today"
        return PanelResult(True, "claude_usage", report, summary)
    limits = claude_usage_limits(report.get("usage") or {})
    summary = claude_plan_label(report)
    if limits:
        top = max(limits, key=lambda row: row["percent"])
        summary += f" · {top['label']} {top['percent']:.0f}% used"
    return PanelResult(True, "claude_usage", report, summary, alert=any(row["percent"] >= 100 for row in limits))


def fetch_github_prs(panel):
    """
    Every open PR the token's account is waiting on or waited for, across all
    repos the token can see (search-wide - no per-repo config): PRs whose
    review is requested, PRs already reviewed (badged "waiting on author" when
    the account's latest review requested changes or commented and nothing was pushed
    since), and the account's own open PRs with their aggregate review status.
    """
    token = resolve_secret(panel, "token_env")
    api = panel.get("api_url", DEFAULT_GITHUB_API).rstrip("/")
    headers = {
        "Authorization": f"Bearer {token}",
        "Accept": "application/vnd.github+json",
        "X-GitHub-Api-Version": "2022-11-28",
    }
    login, login_error = _github_login(api, headers)
    if login_error:
        return PanelResult.error(login_error)

    # A fine-grained token only surfaces repos it was granted, so a panel's
    # scope is primarily the TOKEN's repo selection; the optional ``search``
    # qualifiers refine on top (e.g. -repo:owner/name to keep two panels of
    # the same account from overlapping when one token sees everything).
    def search(qualifiers):
        query = f"is:open is:pr archived:false {qualifiers} {panel.get('search', '')}".strip()
        response = requests.get(
            f"{api}/search/issues",
            params={"q": query, "sort": "updated", "per_page": 50},
            headers=headers,
            timeout=DEFAULT_HTTP_TIMEOUT,
        )
        if response.status_code != 200:
            raise ValueError(f"GitHub search returned {response.status_code}: {response.text[:200]}")
        return response.json().get("items", [])

    requested = search(f"review-requested:{login}")
    reviewed = search(f"reviewed-by:{login} -author:{login}")
    mine = search(f"author:{login}")
    review_states, review_commits = {}, {}
    for item in {i["html_url"]: i for i in requested + reviewed + mine}.values():
        states, commits = _pr_review_states(api, headers, item)
        review_states[item["html_url"]] = states
        review_commits[item["html_url"]] = commits
    # One PR-detail call per PR: the search items carry no head sha, and the
    # sha is what the checks (check runs + legacy commit statuses) hang off.
    # The same detail answers the two signals that unstick a
    # changes-requested PR: appearing in requested_reviewers again means the
    # author explicitly re-requested me (submitting a review clears me from
    # that list, and a team request matches the search but not the list); a
    # head sha that moved past the sha my review was submitted against means
    # the author pushed since - GitHub keeps my blocking review active across
    # pushes, so without this the PR would sit at "you requested changes"
    # forever.
    rerequested, updated_since, checks = set(), set(), {}
    requested_urls = {i["html_url"] for i in requested}
    ignore = panel.get("ignore_checks") or []
    for item in {i["html_url"]: i for i in requested + reviewed + mine}.values():
        url = item["html_url"]
        repo = item["repository_url"].split("/repos/", 1)[-1]
        response = requests.get(
            f"{api}/repos/{repo}/pulls/{item['number']}", headers=headers, timeout=DEFAULT_HTTP_TIMEOUT
        )
        if response.status_code != 200:
            continue
        detail = response.json()
        head_sha = (detail.get("head") or {}).get("sha")
        if head_sha:
            checks[url] = _github_checks(api, headers, repo, head_sha, ignore)
        if review_states.get(url, {}).get(login) not in ("CHANGES_REQUESTED", "COMMENTED"):
            continue
        reviewers = [user.get("login") for user in detail.get("requested_reviewers", [])]
        reviewed_sha = review_commits.get(url, {}).get(login)
        if url in requested_urls and login in reviewers:
            rerequested.add(url)
        elif head_sha and reviewed_sha and head_sha != reviewed_sha:
            updated_since.add(url)
    rows, summary = classify_github_prs(
        login, requested, reviewed, mine, review_states, rerequested, updated_since, checks
    )

    # SAML orgs silently drop their repos from search results (a plain 200
    # with fewer items, no marker header) until the token is SSO-authorized -
    # probe each org the account belongs to, or an unauthorized token looks
    # like an empty review queue forever.
    blocked = _github_sso_blocked_orgs(api, headers)
    if blocked:
        return PanelResult.error(
            f"search results exclude SAML org(s) {', '.join(blocked)} - authorize the PAT "
            f"(github.com -> Settings -> Developer settings -> your token -> Configure SSO); "
            f"{len(rows)} PRs visible without them ({login})"
        )
    return PanelResult(True, "links", rows, f"{summary} ({login})")


def _github_checks(api, headers, repo, sha, ignore=()):
    """
    Every check on a PR head, folded into the board's columns: the check-runs
    API (GitHub Actions, apps such as SonarQube) plus the legacy combined
    commit status (CI that still posts statuses). A fine-grained token
    without ``Checks: Read`` gets a 403 from check-runs - reported as hidden
    rather than read as green, since a PR with no visible checks is not the
    same as a PR whose checks passed.
    """
    entries, hidden = [], False
    response = requests.get(
        f"{api}/repos/{repo}/commits/{sha}/check-runs", params={"per_page": 100}, headers=headers,
        timeout=DEFAULT_HTTP_TIMEOUT,
    )
    if response.status_code == 403:
        hidden = True
    elif response.status_code == 200:
        for run in response.json().get("check_runs", []):
            entries.append({"name": run.get("name") or "", "bucket": _bucket_check_run(run)})
    response = requests.get(f"{api}/repos/{repo}/commits/{sha}/status", headers=headers, timeout=DEFAULT_HTTP_TIMEOUT)
    if response.status_code == 200:
        for status in response.json().get("statuses", []):
            entries.append({"name": status.get("context") or "", "bucket": _bucket_commit_status(status)})
    return summarize_checks(entries, repo, ignore, hidden)


def _bucket_check_run(run):
    if run.get("status") != "completed":
        return "pending"
    conclusion = (run.get("conclusion") or "").lower()
    if conclusion in ("success", "neutral"):
        return "pass"
    if conclusion in ("skipped", "cancelled"):
        return "skip"
    return "fail"  # failure, timed_out, action_required, startup_failure, stale


def _bucket_commit_status(status):
    state = (status.get("state") or "").lower()
    if state == "success":
        return "pass"
    if state == "pending":
        return "pending"
    return "fail"  # failure, error


def check_slot(name):
    """The board column a check name belongs to, or None when it has none."""
    lowered = name.lower()
    needles_by_slot = dict(CHECK_SLOTS)
    for slot in CHECK_MATCH_ORDER:
        if any(needle in lowered for needle in needles_by_slot[slot]):
            return slot
    return None


def check_is_ignored(name, repo, rules):
    """True when an ``ignore_checks`` rule covers this check in this repo."""
    for rule in rules or ():
        if rule["name"].lower() in name.lower() and (not rule.get("repo") or rule["repo"].lower() in repo.lower()):
            return True
    return False


def summarize_checks(entries, repo="", ignore=(), hidden=False):
    """
    Fold a PR head's checks (``[{name, bucket}]``, bucket one of pass / fail /
    pending / skip) into the board's columns. Returns ``{"slots": [(slot,
    state)...], "red": [names], "ignored": [names], "hidden": bool}`` where
    each slot's state is the worst of its checks: fail > pending > ignored >
    pass > none ("none" = this repo runs nothing that matches) - a waved
    failure outranks a sibling pass so the column never claims green for a
    gate that actually failed. ``red``
    names every failed check whatever its slot - that list is exactly what
    the review workflow skips a PR for - and ``ignored`` the failures an
    ``ignore_checks`` rule waved through. ``hidden`` (the token cannot see
    check runs) blanks every slot to "hidden" instead of faking green.
    """
    rank = {"none": 0, "pass": 1, "ignored": 2, "pending": 3, "fail": 4}
    states = {slot: "none" for slot, _ in CHECK_SLOTS}
    red, ignored = [], []
    for entry in entries:
        name, bucket = entry["name"], entry["bucket"]
        if bucket == "skip":
            continue
        if bucket == "fail" and check_is_ignored(name, repo, ignore):
            ignored.append(name)
            bucket = "ignored"
        elif bucket == "fail":
            red.append(name)
        slot = check_slot(name)
        if slot and rank[bucket] > rank[states[slot]]:
            states[slot] = bucket
    if hidden:
        states = {slot: "hidden" for slot in states}
    return {
        "slots": [(slot, states[slot]) for slot, _ in CHECK_SLOTS], "red": red, "ignored": ignored, "hidden": hidden,
    }


def _github_login(api, headers):
    """
    The account behind the token, asking the token itself - no login in any
    panel config. REST /user stays the primary probe (its status code is the
    only thing that tells a dead token apart from a dead endpoint), with
    GraphQL's ``viewer`` as fallback: a separate backend that kept serving the
    login through a /user 503 while search and the PR endpoints - everything
    else this panel needs - stayed healthy. Returns (login, error), error None
    on success.
    """
    user_response = requests.get(f"{api}/user", headers=headers, timeout=DEFAULT_HTTP_TIMEOUT)
    if user_response.status_code == 200:
        return user_response.json()["login"], None
    code = user_response.status_code
    # A revoked or expired token fails every endpoint alike, so don't bother
    # GraphQL - and keep saying "token" only for the codes that mean it.
    if code in (401, 403):
        return None, f"GitHub /user returned {code} (bad/expired token?)"
    # GitHub Enterprise splits the two APIs as /api/v3 and /api/graphql;
    # github.com hangs GraphQL off the same api.github.com host.
    graphql_url = f"{api[: -len('/api/v3')]}/api/graphql" if api.endswith("/api/v3") else f"{api}/graphql"
    viewer_response = requests.post(
        graphql_url, json={"query": "{viewer{login}}"}, headers=headers, timeout=DEFAULT_HTTP_TIMEOUT
    )
    if viewer_response.status_code == 200:
        viewer = ((viewer_response.json().get("data") or {}).get("viewer") or {}).get("login")
        if viewer:
            return viewer, None
    hint = " (GitHub-side, not your token)" if code >= 500 else ""
    return None, (
        f"GitHub /user returned {code}{hint}; GraphQL viewer returned {viewer_response.status_code}"
    )


def _pr_review_states(api, headers, item):
    """
    Latest submitted review state per reviewer login for one search item
    (chronological walk, so later reviews overwrite earlier ones; a DISMISSED
    review resets that reviewer to no active state). Returns
    (states, commit_ids): commit_ids maps each active reviewer to the head
    sha their latest review was submitted against, so callers can tell
    whether the branch has moved since.
    """
    repo = item["repository_url"].split("/repos/", 1)[-1]
    response = requests.get(
        f"{api}/repos/{repo}/pulls/{item['number']}/reviews",
        params={"per_page": 100},
        headers=headers,
        timeout=DEFAULT_HTTP_TIMEOUT,
    )
    if response.status_code != 200:
        return {}, {}
    states: dict = {}
    commits: dict = {}
    for review in response.json():
        user = (review.get("user") or {}).get("login")
        state = review.get("state")
        # PENDING = the caller's own unsubmitted draft (the API never shows
        # anyone else's) - kept so the board can flag it: the author cannot
        # see a draft, so it reads as "no review yet" to everyone else.
        if not user or state not in ("APPROVED", "CHANGES_REQUESTED", "COMMENTED", "DISMISSED", "PENDING"):
            continue
        states[user] = None if state == "DISMISSED" else state
        commits[user] = review.get("commit_id")
    active = {user: state for user, state in states.items() if state}
    return active, {user: commits.get(user) for user in active}


def classify_github_prs(login, requested, reviewed, mine, review_states, rerequested=frozenset(),
                        updated_since=frozenset(), checks=None):
    """
    Turn the three searches into ordered, badged, grouped link rows. Returns
    (rows, summary). ``rerequested`` is the set of PR urls where I appear in
    requested_reviewers DESPITE having a changes-requested review - only an
    explicit re-request by the author puts me back there, so those PRs return
    to "needs my review". ``updated_since`` is the set of PR urls whose head
    moved past the sha my changes-requested review was submitted against -
    the author pushed something (maybe an unrelated merge, but a second look
    beats never seeing it again), so those also return to "needs my review";
    an explicit re-request wins when both signals are present. ``checks``
    maps PR url to its summarize_checks() result. Groups, in display order:

    others' PRs / ready for review - what the review workflow would actually
    review:
    - my UNSUBMITTED draft review (state PENDING): flagged loudest - a draft
      is invisible to the author, so until I hit "Submit review" nobody knows
      I responded and everyone is waiting on everyone;
    - review requested and I have not reviewed it yet - including
      re-requests and new pushes after my changes-requested or commented
      review, marked so I know it's round two.
    others' PRs / not ready - nothing for me to do yet, and why:
    - any of the above with a failed check (the review workflow skips red
      CI: the author has work to do that will change the diff);
    - "changes requested" or commented by me, not re-requested (a
      team-level request matches the search without putting me back
      personally) and nothing pushed since: waiting on the AUTHOR;
    - someone else's draft.
    my PRs / open - with the aggregate verdict of everyone else's reviews;
    my PRs / drafts.

    Approved-by-me PRs with no new request are dropped - nothing is waited on.
    """
    checks = checks or {}
    unsubmitted, ready, red, waiting, their_drafts, own, own_drafts = [], [], [], [], [], [], []
    seen = set()
    for item in requested + reviewed:
        url = item["html_url"]
        if url in seen:
            continue
        seen.add(url)
        pr_checks = checks.get(url)
        if item.get("draft"):
            their_drafts.append(
                _github_row(item, "◌", "dim", "draft", pr_checks, GROUP_OTHERS, SUB_NOT_READY, dim=True)
            )
            continue
        my_state = review_states.get(url, {}).get(login)
        is_requested = any(i["html_url"] == url for i in requested)
        if my_state == "PENDING":
            bucket, badge, style = unsubmitted, "✏", "bold red"
            note = "UNSUBMITTED draft review - the author can't see it"
        elif my_state in ("CHANGES_REQUESTED", "COMMENTED") and url in rerequested:
            bucket, badge, style, note = ready, "●", "bold cyan", f"re-requested after your {_my_review_noun(my_state)}"
        elif my_state in ("CHANGES_REQUESTED", "COMMENTED") and url in updated_since:
            bucket, badge, style = ready, "●", "bold cyan"
            note = f"updated since your {_my_review_noun(my_state)} - re-review?"
        elif my_state == "CHANGES_REQUESTED":
            waiting.append(
                _github_row(item, "✋", "bold yellow", "you requested changes", pr_checks, GROUP_OTHERS, SUB_NOT_READY)
            )
            continue
        elif my_state == "COMMENTED":
            waiting.append(
                _github_row(item, "💬", "dim", "you commented", pr_checks, GROUP_OTHERS, SUB_NOT_READY)
            )
            continue
        elif is_requested:
            bucket, badge, style, note = ready, "●", "bold cyan", None
        else:
            continue
        if bucket is ready and pr_checks and pr_checks["red"]:
            red.append(_github_row(item, badge, style, note, pr_checks, GROUP_OTHERS, SUB_NOT_READY))
        else:
            bucket.append(_github_row(item, badge, style, note, pr_checks, GROUP_OTHERS, SUB_READY))
    for item in mine:
        pr_checks = checks.get(item["html_url"])
        if item.get("draft"):
            own_drafts.append(_github_row(item, "◌", "dim", "your draft", pr_checks, GROUP_MINE, SUB_DRAFTS, dim=True))
            continue
        others = {u: s for u, s in review_states.get(item["html_url"], {}).items() if u != login}
        own.append(
            _github_row(
                item, "⬆", "bold magenta", f"your PR · {_own_pr_verdict(others)}", pr_checks, GROUP_MINE, SUB_OPEN
            )
        )
    rows = unsubmitted + ready + red + waiting + their_drafts + own + own_drafts
    summary = pr_summary(
        len(unsubmitted) + len(ready), len(red) + len(waiting) + len(their_drafts), len(own), len(own_drafts)
    )
    if unsubmitted:
        summary = f"{len(unsubmitted)} UNSUBMITTED · {summary}"
    return rows, summary


def _my_review_noun(state):
    """How a re-review note names my earlier review: "changes" or "comments"."""
    return "changes" if state == "CHANGES_REQUESTED" else "comments"


def pr_summary(ready, not_ready, own, own_drafts):
    """One count per group, drafts only when there are any."""
    summary = f"{ready} ready · {not_ready} not ready · {own} yours"
    if own_drafts:
        summary += f" · {own_drafts} drafts"
    return summary


def _own_pr_verdict(others):
    """Aggregate verdict of everyone else's reviews on one of my own PRs."""
    if "CHANGES_REQUESTED" in others.values():
        return "✗ changes requested"
    if "APPROVED" in others.values():
        return "✓ approved"
    return "⧗ awaiting review"


def _github_row(item, badge, badge_style, note, checks=None, group=None, subgroup=None, dim=False):
    repo = item["repository_url"].split("/repos/", 1)[-1]
    return _pr_row(
        badge, badge_style, f"{repo}#{item['number']}", item["title"], item["html_url"],
        item["user"]["login"], item["updated_at"], note, checks, group, subgroup, dim,
    )


def _pr_row(badge, badge_style, ref, title, url, author, updated_at, note, checks, group, subgroup, dim):
    """
    One PR row: ``ref`` is its repo#number and ``meta`` its author, age and
    note. ``checks`` is the summarize_checks() result (None when the head's
    checks were not fetched), drawn as the lint/tests/sonar columns ahead of
    ``meta``. ``group``/``subgroup`` say whose move it is: the bar counts
    them and the rows are ordered by them.
    """
    meta = f"{author} · {_age(updated_at)}"
    if note:
        meta += f" · {note}"
    return {
        "badge": badge,
        "badge_style": badge_style,
        "ref": ref,
        "title": title,
        "url": url,
        "meta": meta,
        "checks": checks,
        "group": group,
        "subgroup": subgroup,
        "dim": dim,
    }


def _github_sso_blocked_orgs(api, headers):
    """
    Org logins whose SAML SSO blocks this token. GitHub returns the account's
    org memberships regardless, but a direct org-resource request 403s with an
    ``X-GitHub-SSO: required`` header until the token is authorized - the only
    reliable signal, since filtered search responses carry no marker.
    """
    orgs_response = requests.get(f"{api}/user/orgs", headers=headers, timeout=DEFAULT_HTTP_TIMEOUT)
    if orgs_response.status_code != 200:
        return []
    blocked = []
    for org in orgs_response.json():
        probe = requests.get(
            f"{api}/orgs/{org['login']}/repos", params={"per_page": 1}, headers=headers,
            timeout=DEFAULT_HTTP_TIMEOUT,
        )
        if probe.status_code == 403 and probe.headers.get("X-GitHub-SSO", "").startswith("required"):
            blocked.append(org["login"])
    return blocked


def _bitbucket_status_hint(code):
    """
    The status code plus who owns it. Only 401/403 mean the credentials; a 5xx
    is Bitbucket's own (an outage answers 503 even to unauthenticated calls),
    so it must not send me off to rotate a working app password.
    """
    if code in (401, 403):
        return f"{code} (bad app password?)"
    if code >= 500:
        return f"{code} (Bitbucket-side, not your app password)"
    return str(code)


def fetch_bitbucket_prs(panel):
    """
    Open PRs that involve the app-password's account - either as a reviewer or
    as the AUTHOR (the github_prs panel shows both, so this one must too) -
    across the panel's ``repos`` list (or every repo in ``workspace`` when
    omitted - slower, one API call per repo page).

    Involvement is decided CLIENT-SIDE from the plain ``state="OPEN"`` listing
    rather than a ``q=author.uuid/reviewers.uuid`` filter: Bitbucket's PR search
    index lags and mishandles those fields (an ``author.uuid`` match flips
    between 1 and 0 across seconds, and OR-ing it with ``reviewers.uuid`` drops
    both halves to 0), so a server-side filter silently hides your own PRs. The
    unfiltered listing is consistent. ``participants``/``reviewers`` are not in
    the list endpoint's default serialization, so they are requested
    explicitly - ``reviewers`` to tell whether I'm a requested reviewer,
    ``participants`` for who has already voted.
    """
    auth = (resolve_secret(panel, "username_env"), resolve_secret(panel, "app_password_env"))
    user_response = requests.get(f"{BITBUCKET_API}/user", auth=auth, timeout=DEFAULT_HTTP_TIMEOUT)
    if user_response.status_code != 200:
        return PanelResult.error(f"Bitbucket /user returned {_bitbucket_status_hint(user_response.status_code)}")
    uuid = user_response.json()["uuid"]
    workspace = panel["workspace"]
    repos = panel.get("repos") or _bitbucket_workspace_repos(workspace, auth)
    found = []
    for repo in repos:
        url = f"{BITBUCKET_API}/repositories/{workspace}/{repo}/pullrequests"
        params = {
            "state": "OPEN",
            "pagelen": 50,
            "fields": "+values.participants,+values.reviewers,+values.draft",
        }
        response = requests.get(url, params=params, auth=auth, timeout=DEFAULT_HTTP_TIMEOUT)
        if response.status_code != 200:
            hint = _bitbucket_status_hint(response.status_code)
            return PanelResult.error(f"Bitbucket {workspace}/{repo} returned {hint}")
        for pr in response.json().get("values", []):
            if _bitbucket_involves(uuid, pr):
                found.append((repo, pr))
    ignore = panel.get("ignore_checks") or []
    checks = {}
    for repo, pr in found:
        sha = ((pr.get("source") or {}).get("commit") or {}).get("hash")
        if sha:
            checks[pr["links"]["html"]["href"]] = _bitbucket_checks(workspace, repo, sha, auth, ignore)
    # Bitbucket keeps my vote (or my bare "participated" entry after a
    # comment) for good, so it only settles a PR until the author pushes:
    # any non-merge commit dated after my participation puts it back in front
    # of me. Approved PRs stay dropped, matching the github_prs panel.
    updated_since = set()
    for repo, pr in found:
        me = _bitbucket_my_participation(uuid, pr)
        if not me or not me.get("participated_on") or me.get("state") == "approved" or pr.get("draft"):
            continue
        if (pr.get("author") or {}).get("uuid") == uuid:
            continue
        reviewed_at = _parse_iso(me["participated_on"])
        if _bitbucket_commits_after(workspace, repo, pr["id"], reviewed_at, auth):
            updated_since.add(pr["links"]["html"]["href"])
    rows, summary = classify_bitbucket_prs(uuid, found, checks, updated_since)
    return PanelResult(True, "links", rows, f"{summary} ({workspace})")


def _bitbucket_my_participation(uuid, pr):
    """My participants entry on the PR, or None."""
    for participant in pr.get("participants") or []:
        if (participant.get("user") or {}).get("uuid") == uuid:
            return participant
    return None


def _bitbucket_my_state(uuid, pr):
    """My vote, "commented" for a participation with no vote, or None if I have not taken part."""
    participation = _bitbucket_my_participation(uuid, pr) or {}
    return participation.get("state") or ("commented" if participation.get("participated_on") else None)


def _parse_iso(stamp):
    return datetime.fromisoformat(stamp.replace("Z", "+00:00"))


def _bitbucket_commits_after(workspace, repo, pr_id, reviewed_at, auth):
    """
    Non-merge commits on the PR dated after ``reviewed_at``. A merge of the
    base branch changes nothing I read, so merge commits are not counted.
    """
    count = 0
    url = (
        f"{BITBUCKET_API}/repositories/{workspace}/{repo}/pullrequests/{pr_id}/commits"
        "?pagelen=50&fields=next,values.date,values.parents.hash"
    )
    while url:
        response = requests.get(url, auth=auth, timeout=DEFAULT_HTTP_TIMEOUT)
        if response.status_code != 200:
            return 0
        payload = response.json()
        for commit in payload.get("values", []):
            if len(commit.get("parents") or []) < 2 and _parse_iso(commit["date"]) > reviewed_at:
                count += 1
        url = payload.get("next")
    return count


def _bitbucket_checks(workspace, repo, sha, auth, ignore=()):
    """
    Every commit status on a PR head (Pipelines, Sonar, anything else that
    posts a build status), folded into the board's columns. Bitbucket has one
    status system, so nothing is hidden by token type; a non-200 listing is
    reported as hidden rather than read as green.
    """
    entries = []
    url = f"{BITBUCKET_API}/repositories/{workspace}/{repo}/commit/{sha}/statuses?pagelen=100"
    while url:
        response = requests.get(url, auth=auth, timeout=DEFAULT_HTTP_TIMEOUT)
        if response.status_code != 200:
            return summarize_checks([], repo, ignore, hidden=True)
        payload = response.json()
        for status in payload.get("values", []):
            name = status.get("name") or status.get("key") or ""
            entries.append({"name": name, "bucket": _bucket_bitbucket_status(status)})
        url = payload.get("next")
    return summarize_checks(entries, repo, ignore)


def _bucket_bitbucket_status(status):
    state = (status.get("state") or "").upper()
    if state == "SUCCESSFUL":
        return "pass"
    if state == "INPROGRESS":
        return "pending"
    if state == "STOPPED":
        return "skip"
    return "fail"  # FAILED / ERROR


def _bitbucket_involves(uuid, pr):
    """True when I authored the PR or am one of its requested reviewers."""
    if (pr.get("author") or {}).get("uuid") == uuid:
        return True
    return any(reviewer.get("uuid") == uuid for reviewer in pr.get("reviewers") or [])


def classify_bitbucket_prs(uuid, found, checks=None, updated_since=frozenset()):
    """
    Turn (repo_slug, pr) pairs into ordered, badged, grouped link rows - the
    Bitbucket counterpart of classify_github_prs, using the same badges and
    groups so both panels read the same way. ``checks`` maps PR url to its
    summarize_checks() result. ``updated_since`` is the set of PR urls with
    non-merge commits after my comment or changes-requested vote - the
    author pushed, so it is back in front of me. Groups, in display order:

    - others' PRs / ready for review: review requested and I have not
      commented or voted, or pushed to since my comments or requested
      changes; no failed check;
    - others' PRs / not ready: a failed check, or I requested changes or
      commented and nothing was pushed since (waiting on the AUTHOR), or
      someone else's draft;
    - my PRs / open, with the aggregate verdict of everyone else's votes;
    - my PRs / drafts.

    PRs I already approved are dropped (nothing is waited on). Bitbucket has
    no "commented" participant state: a participants entry of mine with
    ``participated_on`` set and no vote means I commented, shown as the
    GitHub 💬 row. There is no unsubmitted-draft-review state to flag.
    """
    checks = checks or {}
    ready, red, waiting, their_drafts, own, own_drafts = [], [], [], [], [], []
    for repo, pr in found:
        author_uuid = (pr.get("author") or {}).get("uuid")
        participants = pr.get("participants") or []
        mine = author_uuid == uuid
        pr_checks = checks.get(pr["links"]["html"]["href"])
        if pr.get("draft"):
            if mine:
                own_drafts.append(
                    _bitbucket_row(repo, pr, "◌", "dim", "your draft", pr_checks, GROUP_MINE, SUB_DRAFTS, dim=True)
                )
            else:
                their_drafts.append(
                    _bitbucket_row(repo, pr, "◌", "dim", "draft", pr_checks, GROUP_OTHERS, SUB_NOT_READY, dim=True)
                )
            continue
        if mine:
            others = [p for p in participants if (p.get("user") or {}).get("uuid") != uuid]
            own.append(_bitbucket_row(
                repo, pr, "⬆", "bold magenta", f"your PR · {_bitbucket_verdict(others)}", pr_checks,
                GROUP_MINE, SUB_OPEN,
            ))
            continue
        my_state = _bitbucket_my_state(uuid, pr)
        if my_state == "approved":
            continue
        url = pr["links"]["html"]["href"]
        note = None
        if my_state in ("changes_requested", "commented") and url in updated_since:
            noun = "changes" if my_state == "changes_requested" else "comments"
            note = f"updated since your {noun} - re-review?"
        elif my_state == "changes_requested":
            waiting.append(_bitbucket_row(
                repo, pr, "✋", "bold yellow", "you requested changes", pr_checks, GROUP_OTHERS, SUB_NOT_READY
            ))
            continue
        elif my_state == "commented":
            waiting.append(_bitbucket_row(
                repo, pr, "💬", "dim", "you commented", pr_checks, GROUP_OTHERS, SUB_NOT_READY
            ))
            continue
        if pr_checks and pr_checks["red"]:
            red.append(_bitbucket_row(repo, pr, "●", "bold cyan", note, pr_checks, GROUP_OTHERS, SUB_NOT_READY))
        else:
            ready.append(_bitbucket_row(repo, pr, "●", "bold cyan", note, pr_checks, GROUP_OTHERS, SUB_READY))
    rows = ready + red + waiting + their_drafts + own + own_drafts
    summary = pr_summary(len(ready), len(red) + len(waiting) + len(their_drafts), len(own), len(own_drafts))
    return rows, summary


def _bitbucket_verdict(others):
    """Aggregate verdict of everyone else's votes on one of my own PRs."""
    states = [participant.get("state") for participant in others]
    if "changes_requested" in states:
        return "✗ changes requested"
    if "approved" in states:
        return "✓ approved"
    return "⧗ awaiting review"


def _bitbucket_row(repo, pr, badge, badge_style, note, checks=None, group=None, subgroup=None, dim=False):
    return _pr_row(
        badge, badge_style, f"{repo}#{pr['id']}", pr["title"], pr["links"]["html"]["href"],
        pr["author"]["display_name"], pr["updated_on"], note, checks, group, subgroup, dim,
    )


def _bitbucket_workspace_repos(workspace, auth):
    """Every repo slug in the workspace (paged)."""
    repos, url = [], f"{BITBUCKET_API}/repositories/{workspace}?pagelen=100&fields=next,values.slug"
    while url:
        response = requests.get(url, auth=auth, timeout=DEFAULT_HTTP_TIMEOUT)
        response.raise_for_status()
        payload = response.json()
        repos += [value["slug"] for value in payload.get("values", [])]
        url = payload.get("next")
    return repos


def fetch_panel(panel, credentials_root, local_hostname=""):
    """Dispatch one panel fetch; never raises - errors come back as PanelResult.error."""
    try:
        if panel["type"] == "ssh_command":
            return fetch_ssh_command(panel, credentials_root, local_hostname)
        if panel["type"] == "github_prs":
            return fetch_github_prs(panel)
        if panel["type"] == "http_checks":
            return fetch_http_checks(panel, credentials_root, local_hostname)
        if panel["type"] == "claude_usage":
            return fetch_claude_usage(panel, credentials_root, local_hostname)
        return fetch_bitbucket_prs(panel)
    except Exception as error:  # noqa: BLE001 - a panel must never take the board down
        return PanelResult.error(f"{type(error).__name__}: {error}")


def _age(iso_timestamp):
    """ISO timestamp -> compact age string ("5m", "3h", "2d")."""
    clean = iso_timestamp.replace("Z", "+00:00")
    try:
        seconds = int(time.time() - datetime.fromisoformat(clean).timestamp())
    except ValueError:
        return "?"
    if seconds < 3600:
        return f"{max(seconds, 0) // 60}m"
    if seconds < 86400:
        return f"{seconds // 3600}h"
    return f"{seconds // 86400}d"


# %%
