# status_board

A terminal dashboard for the workday. One long-lived
[Textual](https://textual.textualize.io/) TUI shows, one section per work
context:

- each machine with its cpu, memory and disk meters, and under it only what
  runs there: cron jobs, sites, deployed repos, fetched over SSH (through
  jump hosts where needed);
- whether each of your sites is up, probed from wherever they are reachable;
- how much Claude allowance each login has left;
- PRs waiting on you or on others, across several GitHub accounts and
  Bitbucket, with lint, tests and sonar check columns on every row.

It exists so the things that need attention across several machines,
networks and accounts sit in one terminal window instead of a dozen browser
tabs and ssh sessions. Panel definitions travel with the private repos that
own them, so there is no central registry to edit: clone a context's
credentials repo on a machine and its panels appear.

![status board with sample panels](docs/screenshots/status_board.png)

*Rendered from fake sample data.*

## Quick start

```bash
cd ~/GitHub/status_board
uv sync
uv run python src/status_board.py           # the live board
uv run python src/status_board.py --once    # one static render, no TUI (sanity check)
uv run python src/status_board.py --add     # wizard: add a new panel to a config
uv run python src/status_board.py --config path/to/statusboard.yaml  # load only this file, skip discovery
```

The TUI uses the readablecode "terminal navy" theme (shared with herdstone
via `readable-utils`). `--once` fetches every panel concurrently and prints
the same board.

## How it works

- Panels are declared in YAML configs (see
  [Where panels come from](#where-panels-come-from)). Each panel has a type,
  and each type has one fetcher.
- A config is a **context**: one full-width section in its own `color`, never
  sharing a row with another. Its band names it, counts what is wrong
  (`2 jobs failed`, `1 site down`, `disk 87%`) or says `all ok`, and shows
  when its oldest panel was last refreshed.
- Under the band sit **bars**: pull requests, Claude, one per machine, then
  any sites that belong to no machine. Panels about the same machine share its
  bar, so a cron panel and a sites panel are one block. What is indented under
  a machine runs on that machine.
- A bar's dot is its worst problem: red for a failed job, a site down, a disk
  at 93% or a fetch that brought nothing back, amber for a disk at 85% or a
  deploy that is off, green otherwise. Resting the mouse on a bar lists the
  panels behind it, what each returned and when.
- Every panel polls on its own `interval`, in a worker thread. One that fails
  is tried again after a minute.
- A panel that brought nothing back says what is missing and why, in the place
  its rows would be: `crons  not loaded: ssh to vm-01 through LAPTOP-1 failed:
  ...` is the cron panel, not the sites on that machine.
- Remote work (`ssh_command`, remote `http_checks`, remote `claude_usage`)
  runs over plain `ssh`, with the jump chain built from the host inventories.
  When the board runs on the target or jump machine itself, the hop or the
  ssh call is skipped.
- The layout follows the terminal's width: cron jobs fill as many columns as
  fit, sites two or one, and below 150 columns a bar's meters move under its
  name.

## Keys

| Key | Action |
|-----|--------|
| `q` | quit |
| `r` | refresh **everything** now |
| `u` | refresh **one** bar now: the bar under the mouse, else the focused one. The bar it would refresh is lit, and named beside the key |
| `tab` / `shift+tab` | move focus between bars (clicking a bar also focuses it) |
| `?` | what the marks and colors mean, and these keys |
| `esc` / `q` (in a log-follow pane) | back to the board |

The keys are on the bottom line of the board and can be clicked too.

PR titles, site addresses and job names are clickable. A site has two links,
its `ip:port` and its domain; an address in plain grey is shown only. A job
name follows its log. Inside the TUI the click is handled by the app itself
(Textual owns the mouse, so terminal-native hyperlinks don't fire) and opens
the panel's `browser:` if set. For example, `browser: edge` sends a work
account's PRs to Edge while everything else uses the OS default. Recognized
names: `edge`, `chrome`, `firefox`, `safari`;
anything else is passed through as the app/binary name. In `--once` output
the links are plain OSC 8 hyperlinks handled by the terminal (iTerm2,
WezTerm, Kitty, recent Windows Terminal), which always use the OS default
browser.

## Where panels come from

This repo is designed to be cloned **next to** one or more private
`*_credentials` repos, all under the same parent directory:

```
~/GitHub/
├── status_board/                 <- this repo (public: code + secrets-free examples)
│   └── statusboard.yaml          <- optional, tracked: SECRETS-FREE panels only
├── personal_credentials/         <- private repo
│   ├── personal_statusboard.yaml <- panel definitions for this context
│   ├── personal_hosts.json       <- host inventory (SSH targets & jump hosts)
│   └── personal.env              <- gitignored tokens the panels reference
└── acme_credentials/             <- one private repo per work context
    ├── acme_statusboard.yaml
    ├── acme_hosts.json
    └── acme.env
```

On startup the board loads, in order:

1. `statusboard.yaml` in this repo's root, if present. It is tracked in the
   public repo, so **secrets-free panels only**;
2. `<context>_statusboard.yaml` in every sibling `*_credentials` repo
   (e.g. `acme_credentials/acme_statusboard.yaml`).

`--config <file>` loads only that file and skips discovery, for testing.

A machine only shows the panels of the credentials repos it has cloned:
clone a context's credentials repo and its panels appear. Panel names must
be unique across all loaded configs.

A config is a mapping:

```yaml
color: "#6ea8fe"            # this context's color on the board (quoted)

machines:                   # optional: what a machine's bar says after its name
  vm-01:
    about: Linux jobs
  acme-web:
    about: 10.0.0.30 · shared web server
    note: every site is on port 80, so open them by name

panels:                     # keep this last, the wizard appends to it
- name: acme_vm_cron_jobs
  ...
```

Panels are **grouped by the repo they came from**: each config's panels make
one section titled with the context (`acme`, `personal`, ...), so one glance
separates one context's world from another's.

An `ssh_command` panel goes on the bar of the machine it runs on, and a site
on the machine named by its `machine` key (or its panel's). Names resolve
through the host inventory, so an alias and the inventory name are the same
machine. A `machine` the inventory does not know, such as a cluster, gets a bar
of its own.

Copy-paste-ready starting points for all three files live in
[`examples/`](examples/):

- [`statusboard.example.yaml`](examples/statusboard.example.yaml): every
  panel type with every option, commented;
- [`hosts.example.json`](examples/hosts.example.json): the host inventory
  schema;
- [`example.env`](examples/example.env): where tokens go (never in the yaml).

## The add-panel wizard

```bash
uv run python src/status_board.py --add
```

walks through adding a panel interactively: pick which config file it lives
in (any sibling credentials repo, where the file is created if it doesn't
exist yet, or this repo's tracked `statusboard.yaml`, flagged as public),
pick the panel type, and answer its fields. Host and jump tokens are checked
against the inventories as you type, `log_link` patterns are compile-checked,
and the final YAML is previewed before anything is written. The wizard
**appends** to the `panels` list of existing configs, so hand-written
formatting and comments are preserved; a file that does not end with that list
is left alone. The board picks the new panel up on next launch.

## Panel types

Every panel takes `name`, `type`, optional `interval` (seconds between
refreshes) and `note`.

| Type | Shows |
|------|-------|
| [`ssh_command`](#ssh_command-run-a-command-on-a-remote-machine-and-show-its-output) | a machine's cron jobs, deployed repos or plain command output, its meters, clickable logs |
| [`http_checks`](#http_checks-is-each-site-up) | up/down per site under the machine that runs it, probed locally or from a remote host |
| [`claude_usage`](#claude_usage-claude-allowance-left-for-whatever-the-host-is-set-up-to-use) | Claude plan limits left, or Bedrock token totals |
| [`github_prs`](#github_prs-prs-awaiting-your-review-one-panel-per-account) | open PRs for one GitHub account, a line each, with check columns |
| [`bitbucket_prs`](#bitbucket_prs-open-prs-listing-you-as-reviewer) | the same for Bitbucket repos |

### `ssh_command`: run a command on a remote machine and show its output

```yaml
- name: acme_vm_cron_jobs
  type: ssh_command
  host: sshacmevm          # inventory name or alias
  jump: sshacme            # optional jump hop (inventory name or alias)
  command: "bash ~/scripts/job_status.sh"
  view: jobs
  alert_pattern: '^● FAIL'
  interval: 300
  timeout: 90
```

`host` and `jump` resolve against the host inventories
(`<context>_hosts.json`): the config's own credentials repo is searched
first, then every other sibling inventory. The jump hop is injected on the
command line as `ssh -J user@host:port`, so the chain lives entirely in
config + inventory (**deliberately not in any machine's `~/.ssh/config`**)
and the board behaves identically on any machine with the credentials repos
cloned. When the board runs on the jump machine itself, the hop is skipped
automatically; when the *target* is the machine the board runs on, the
command runs locally with no ssh at all. An inventory host's
`identity_file` is passed as `-i`. This chain logic lives in the shared
`readable-utils` package (git-pinned in `[tool.uv.sources]`), the same code
the herdstone repo uses, so the two can't drift.

Requirements: non-interactive key auth to every hop (connections use
`BatchMode=yes`, so a password prompt means instant failure), and
`AllowTcpForwarding` enabled on the jump host's sshd (the default; needed
because `-J` tunnels through it; this works on Windows OpenSSH Server too).
A Windows jump host now and then loses the first packet of a tunnel it opens,
and ssh stops at `banner exchange: ... invalid format` before it has logged in.
The board connects again at once, up to three times, before it shows the error.

#### `view`: how the output is read

`view: text`, the default, shows the output line by line in its own colors.

`view: jobs` reads a cron board. The output has a title line, any notes, a
header, one aligned row per job and a closing tally:

```
cron job status  (2026-07-22 08:27:51)
STATUS  JOB            LAST        RUNS             INFO
● FAIL  mail_report    6d21h ago   ■■■■■■■■■■       Traceback (most recent call last)
● ok    git_pull       2m36s ago   ■■■■■■■■■■■■■■■  Done.
1 ok - 1 failed
```

The header needs those five columns in that order, two or more spaces apart
(the last three may be named otherwise). Rows matching `alert_pattern`, which
this view requires, have failed: they come first, each on its own line with
its age, history and info. The rest keep the color of their own dot and fold
into a grid of name and age, except on a board of 8 jobs or fewer, where every
job keeps its line. Notes are shown above the jobs.

`view: deploys` reads a report of what a machine has deployed, one
`label  value` line per check:

```
crontab            ok, matches cron.web-01.sh
repo app           main at 5d6e7f8, wants main
database app       db.acme.internal Orders
containers app     1 running
```

It folds into one line: each repo's commit and database, then how many
containers run and how many checks said `ok`. Any line that says something
else (a repo off its branch, `0 running`, `MISSING`, a line the board does not
know) is shown in full in amber and counted on the band. `host`, `timezone`,
`docker` and `root filesystem` lines only describe the machine and are left
out unless they say something is missing.

#### `host_stats`: disk / cpu / memory meters for the machine

Add `host_stats: true` to any `ssh_command` panel to get the machine's meters
on its bar, cpu and memory first and then one disk meter per physical drive
with the space left:

```
● vm-01  Linux jobs     cpu █░░░░░   4%  mem █░░░░░  13%   disk ██████░░  80%   12G left   disk ███████░  93%  930G left storage
```

Meters are green, amber from 85% and red from 93%; only a full 100% draws a
full bar. An amber or red disk also gets a chip on the context's band.

Everything comes from numbers the kernel already maintains; nothing is
installed or tracked on the host. Disks are **physical drives, not mounts**:
every `df` row is walked back to the drive it lives on (partition, LVM and
md on Linux, APFS container to physical store on macOS) and summed per
drive, so a boot ssd plus an 8T data drive is two meters, while the dozen
partitions and system volumes an OS mounts off one drive fold into that
drive's single figure. Loop devices, zram and mounted disk images are not
drives and never appear; macOS's `/System/Volumes/*` and Recovery volumes
belong to the OS and are skipped. The boot drive leads, and every other drive
is labeled with the last part of its shortest mount point.
CPU is `/proc/loadavg` (the same 1/5/15-minute averages `top`'s header
shows, so a panel on a 5-minute `interval` reads the 5-minute column as its
per-refresh average; the cpu meter is the 5-minute load over the core
count), memory is `free -m`, with `sysctl` and `vm_stat` standing in on
macOS. Neither kernel keeps a memory average, so the `mem` figure is a
point-in-time reading at fetch. Linux and macOS hosts.

A panel can also be **stats-only**: set `host_stats: true` and omit
`command` entirely for a host that has nothing else to report:

```yaml
- name: acme_vm_stats
  type: ssh_command
  host: sshacmevm
  host_stats: true
  interval: 300
```

#### `log_link`: click a row to follow its log

An `ssh_command` panel whose rows correspond to log files (like a cron
board) can make each row clickable:

```yaml
  log_link:
    pattern: '^[●○] \S+ +(\S+)'          # first capture group = the job token
    command: "tail -n 200 -F ~/logs/{job}.log"
```

`pattern` is matched against every line of the panel's output; the **first
capture group** is the job token. On a `view: jobs` board the job's name
becomes clickable, in plain text output the token itself does. Clicking
pushes a full-screen follow pane that runs `command` (with `{job}` replaced by
the captured, shell-quoted token) over the **same host/jump chain the panel
already uses**, streaming output live; `tail -F` keeps following across log rotation. Press `esc` or `q`
to return to the board (the remote tail is killed on exit). `--once` output
is unaffected: a terminal can't host the follow pane, so the rows stay
plain text there.

#### `alert_pattern`: which lines mean something is wrong

```yaml
  alert_pattern: '^● FAIL'
```

A regex matched against each line of the output, with its colors stripped. On
a `view: jobs` board a matching row is a failed job. In plain text output a
matching line turns red and puts an alert on the band. Without it, plain
output only counts as a problem when the ssh call itself fails.

### `http_checks`: is each site up?

```yaml
- name: acme_sites
  type: http_checks
  machine: sshacmevm            # the bar these go under (a site can name its own)
  sites:
    - name: intranet
      url: https://intranet.acme.internal/
      insecure: true            # self-signed cert
      port: 5001                # the app's own port, for the ip:port link
    - url: http://10.0.0.20:8000/api/health
    - name: sso portal
      url: https://portal.acme.internal/
      expect: [200, 302, 401]   # codes that count as up
    - name: wiki
      url: http://wiki.acme.internal/
      machine: acme-web
      resolve: 10.0.0.30        # check it on this box, whatever DNS says
      ip_link: false            # its ip:port alone does not open it
  host: sshacmevm               # optional: probe from this host
  jump: sshacme                 #   through this hop
  interval: 120
```

One `curl` GET per site, body discarded, redirects **not** followed (a 3xx
to a login page means the site is up, so SSO fronts count as alive), a hard
per-site deadline (`max_time`, default 10s). A site is up when it answers
with any 2xx/3xx, or with one of its `expect` codes when that is set (e.g.
`expect: 401` for an API that demands auth on its root). Rows render as

```
sites   ● api health DOWN  10.0.0.20:8000  (7) Failed to connect to 10.0.0.20 port 8000
        ● intranet   14ms  10.0.0.20:5001  intranet.acme.internal    ● sso portal 88ms  portal.acme.internal
```

down sites first, those with a curl error on their own line so it reads in
full, then the rest in two columns where the width fits them. A down site
turns its machine's dot red and is counted on the band.

Each address is its own link, opened in the panel's `browser:` if set:

- **`ip:port`** opens the site straight from the machine. The address is the
  site's `resolve`, its url's own IP, or, for a site with a `port`, its
  machine's address from the host inventory. `port` is the app's own port when
  a proxy sits in front of it; it is linked as plain http and never probed.
  Set `ip_link: false` for a site that only answers to its name (several
  sites on one port, or a shared proxy): the address still shows, as plain
  text.
- **the domain** opens the site's `url`. For a site pinned with `resolve` it
  shows only while DNS sends that name to the same machine, looked up from the
  probing host on every refresh, so the same site on an old and a new box
  carries its domain on the one that is live.

`resolve` pins the check to one box (`curl --resolve`), which keeps a row
about that box when DNS moves.

**Where the probe runs is the point.** With no `host`, the sites are probed
from the machine running the board, which is right for public sites.
Internal sites are usually reachable only from inside a network the board
machine isn't on, so `host` (plus an optional `jump`) moves the probe onto
that machine over the **same ssh chain an `ssh_command` panel uses**: the
board sends a single sh one-liner that curls every site and reads the
results back, so the sites are checked exactly the way their users reach
them (DNS, cert and all). A remote vantage host needs `curl` and a POSIX
shell (Linux/macOS). When the board happens to run *on* the vantage host,
the ssh hop is skipped and curl runs locally with no shell involved, so a
board on Windows works too. `timeout` (default 60s) bounds the ssh round
trip when probing remotely. `insecure: true` skips certificate verification
for a site with a self-signed or internal-CA cert.

### `claude_usage`: Claude allowance left, for whatever the host is set up to use

```yaml
- name: acme_claude_usage
  type: claude_usage
  host: sshacmelaptop       # optional: the machine whose Claude Code to report
  jump: sshacme             #   through this hop
  interval: 300
```

Reports the connection the host's Claude Code is **configured** for, read
from `~/.claude/settings.json` on that host, so switching a machine between
a claude.ai login and AWS Bedrock shows up on the next poll with nothing to
change here:

```
● claude  max 20x     session █░░░░░░░░░   2% resets 12:00   weekly ████░░░░░░  45% resets Sat 04:00   weekly Fable ████████░░  77% resets Sat 04:00
```

- **claude.ai subscription** (Pro, Max, Team, Enterprise): one meter per
  plan limit (the 5-hour session, the weekly allowance, and each
  model-scoped weekly), with how much is used and when it resets (said once
  when they all reset together), plus usage credits when they are switched
  on. The numbers come from the
  account-metadata endpoint behind Claude Code's `/usage` screen, read with
  the host's stored login (`~/.claude/.credentials.json`, or the login
  keychain on macOS). No tokens are spent.
- **Bedrock** (`CLAUDE_CODE_USE_BEDROCK` set): pay per token, so there is
  no allowance and nothing resets. The panel shows the configured model and
  region and that host's Claude Code token totals for today and the last 7
  days, tallied from its transcripts under `~/.claude/projects`.

The probe is read-only. It never refreshes the login, because refresh tokens
rotate and a second refresher racing `claude` could strand the stored pair,
and it never touches the settings. A login whose access token has lapsed
reads as an error until `claude` next runs on that host (or something there
that already refreshes it, like a cron poller). A limit at 100% puts a red
chip on the band.

Claude limits how often one login's usage may be read and answers HTTP 429
past that. Every open board and anything else reading the same login counts,
so give the panel a longer `interval` when several do. The board keeps the
numbers it has through a refusal, marked `as of 09:20`; one that has none yet
says so until a read gets through.

The probe is a stdlib-only script (`src/utils/claude_usage_probe.py`) piped
to `python3 -` over the same ssh chain an `ssh_command` panel uses, so the
host needs only `python3`. The login never leaves the host; only the
numbers come back. With no `host`, or when the board runs on that host, the
board's own interpreter runs it locally.

### `github_prs`: PRs awaiting your review, one panel per account

```yaml
- name: github_personal_prs
  type: github_prs
  token_env: GH_PAT_PERSONAL
  env_file: personal.env    # optional, relative to the config's repo
  interval: 180
```

Shows every open PR the account is waiting on or being waited for: three
account-wide searches (`review-requested:`, `reviewed-by:`, `author:`), so
new repos are covered automatically. Each PR's reviews are then fetched to
badge the rows:

- `✏` you have an **unsubmitted draft review**: you wrote comments but never
  clicked "Submit review", so the author cannot see them. Shown first and
  loudest because everyone is silently waiting on everyone
- `●` review requested: genuinely needs your review. When the author
  re-requests you after a changes-requested review, the PR returns here
  marked "re-requested after your changes"
- `✋` you requested changes: waiting on the author, not on you (a
  team-level request keeps a PR searchable without putting it back in your
  personal queue)
- `💬` you commented without approving/blocking and no request is pending
- `⬆` your own open PR, with the aggregate verdict of everyone else's
  reviews (`✓ approved` / `✗ changes requested` / `⧗ awaiting review`)
- `◌` draft PR: greyed, nothing to approve until it's marked ready

PRs you approved with nothing further pending are dropped.

All of a context's PR panels share one bar, which counts them, and every PR
has its own line below it, what waits on you first:

```
● pull requests  1 waiting on you     1 waiting on others · 1 of yours open · 1 draft of yours
  ●  acme/app#412  weekly overview export      lint ✓  tests ✓  sonar ✓   alice · 2h
  ✋  acme/app#401  reconciliation job           lint ✗  tests ✓  sonar –   alice · 1d · you requested changes · red: ruff
  ⬆  acme/app#420  move the loader             lint ✓  tests ✓  sonar ✓   you · 2h · your PR · ⧗ awaiting review
  ◌  acme/app#91   retry on 429                lint ✓  tests ✗  sonar –   you · 5h · your draft · red: pytest
```

**Waiting on you** is exactly the set a review workflow would review: not a
draft, no failed check. **Waiting on others** holds the rest and says why: a
failed check, your own changes-requested review the author has not answered,
or someone else's draft. Your own PRs split on the draft flag only.

Every PR's head commit is checked (check runs plus legacy commit statuses on
GitHub, commit statuses on Bitbucket) and folded into three fixed columns so
they line up on every row whatever a repo runs: **lint** (ruff, isort,
black, flake8, pre-commit, mypy, eslint, prettier, anything with "lint" in
the name), **tests** (pytest, test, unit, integration) and **sonar**
(SonarQube, quality gate). Each column shows the worst of its checks: `✗`
failed, `⧗` still running (running is not red; the PR stays ready), `✓`
passed, `–` the repo runs nothing that matches, `?` the token cannot see
check runs. A failed check with no column (a docker build, a deploy) still
turns the PR red and is named in the row's `red:` list, so the board agrees
with the review workflow on what "skip, red CI" means.

A repo whose quality gate fails on every PR and is merged red anyway can be
waved through with `ignore_checks` on the panel: a failed check whose name
contains `name` (case-insensitive) in a repo whose name contains `repo`
(every repo when omitted) shows as `ignored` instead of `✗` and does not
make the PR not ready. Keep this list in the credentials repo's config,
next to the panel it belongs to:

```yaml
  ignore_checks:
    - repo: some-repo
      name: SonarQube
```

The account is whoever the token belongs to, so two accounts means two
panels with different `token_env` names. Two panels can also share ONE
account with different fine-grained tokens: the search only returns repos a
token was granted, so a client repo hosted under a personal account gets its
own panel via a single-repo PAT (which then lives in that client's
credentials repo). Add optional `search:` qualifiers (e.g.
`-repo:owner/name`) to keep an all-repos panel from overlapping a
single-repo one. Tokens resolve from the real environment first, then the
`env_file`; tokens never go in the statusboard config itself. Putting the
token in the credentials repo's env file is the intended setup: any machine
with the repo cloned gets a working board, no shell exports or gh CLI
needed.

The PAT only needs **read** access:

- fine-grained token (recommended): `Pull requests: Read` (`Metadata: Read`
  is included automatically), granted on the repos you review in (or all
  repos of the account);
- classic token: `repo` scope if any repo is private (classic has no
  read-only option); no scopes for public-only.

Org tokens must be SSO-authorized or searches silently return nothing. The
board probes for this and shows which orgs are blocked instead of quietly
rendering an empty queue.

### `bitbucket_prs`: open PRs listing you as reviewer

```yaml
- name: acme_bitbucket_prs
  type: bitbucket_prs
  workspace: some-workspace
  repos: [repo-a, repo-b]   # omit to scan every repo in the workspace (slower)
  username_env: BB_USERNAME
  app_password_env: BB_APP_PASSWORD
  env_file: acme.env
```

Auth is a Bitbucket app password (Account settings > App passwords, scopes:
Account read + Pull requests read). Bitbucket has no cross-workspace
"review requested" search, so the board queries per repo; list the repos you
care about to keep it fast. Rows use the same badges, groups and check
columns as `github_prs` (Bitbucket has no "commented" state and no
unsubmitted-draft-review state, so `💬` and `✏` never appear); checks come
from the head commit's build statuses, so a Pipelines run that posts one
status for the whole pipeline shows up by name in the `red:` list rather than
in a column. `ignore_checks` works the same way, matching `repo` against the
repo slug.

## Viewing from a personal device

The board runs wherever the credentials/keys live and you view it from
anywhere on the LAN: e.g. run it in tmux on one machine and attach from a
phone or tablet over SSH (Blink/Termius render Textual fine). Textual can
also serve any app as a web page
(`uv run textual serve "python src/status_board.py"`, needs `textual-dev`)
if a browser tab ever beats a terminal.

## Development

```bash
uv sync
uv run pytest            # unit tests - no network, no credentials needed
uv run flake8 .
uv run isort .
uv run mypy .
```

Layout:

- `src/status_board.py`: CLI and the Textual app
- `src/utils/statusboard_tools.py`: config discovery, validation and one
  fetcher per panel type
- `src/utils/board_tools.py`: which bars a context has, reading cron boards
  and deploy reports, and what counts as a problem
- `src/utils/render_tools.py`: drawing bars and bands at any width
- `src/utils/claude_usage_probe.py`: the stdlib-only probe piped to a host
  for `claude_usage`
- `src/utils/wizard_tools.py`: the `--add` wizard
- `examples/`: secrets-free starting configs
