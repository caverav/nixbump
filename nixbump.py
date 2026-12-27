#!/usr/bin/env python3
"""Track outdated nixpkgs packages and r-ryantm, and prepare update PRs. No LLM.

  nixbump.py serve                 dashboard on http://127.0.0.1:8377; can do all of the below
  nixbump.py refresh               update the local cache once
  nixbump.py prepare [ATTR...]     bump, build and test in a worktree; submits nothing
                                   (default: every outdated package you maintain)
  nixbump.py check ATTR            re-test a worktree after you fixed it by hand
  nixbump.py submit ATTR           show you the diff, ask, open a draft PR, start nixpkgs-review-gha
  nixbump.py add WORKTREE          put a branch of your own in the dashboard, to test and submit it there
  nixbump.py mail                  send a test email

Submitting needs a person on purpose, at a terminal or in the dashboard. The nixpkgs
automation policy forbids automated contributions without manual review:
https://github.com/NixOS/nixpkgs/blob/master/CONTRIBUTING.md#automationai-policy

Needs: git, gh (logged in), nix, brotli.
Environment: NIXBUMP_NIXPKGS (clone with `origin` = your fork, `upstream` = NixOS),
NIXBUMP_WORKTREES, NIXBUMP_CACHE. To serve it on another host name than localhost, put
Cloudflare Access in front and set NIXBUMP_ACCESS_TEAM (you.cloudflareaccess.com),
NIXBUMP_ACCESS_AUD (the application's audience tag) and NIXBUMP_ACCESS_EMAILS (who may
prepare and submit updates, separated by spaces).

To get emails about new versions of packages you maintain, comments on your PRs and
finished reviews: NIXBUMP_MAIL_TO,
NIXBUMP_SMTP_HOST (smtp.example.org:587), NIXBUMP_SMTP_USER, NIXBUMP_SMTP_PASSWORD_FILE,
and NIXBUMP_URL for the links to the dashboard. `nixbump.py mail` sends a test.
"""

import argparse
import base64
import datetime as dt
import hashlib
import itertools
import json
import os
import pathlib
import platform
import re
import shlex
import shutil
import signal
import smtplib
import sqlite3
import ssl
import subprocess
import sys
import tempfile
import threading
import time
import traceback
import urllib.error
import urllib.parse
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from email.message import EmailMessage
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import latest
from latest import newer

HOME = pathlib.Path.home()
NIXPKGS = pathlib.Path(os.environ.get("NIXBUMP_NIXPKGS", HOME / "nixpkgs/nixpkgs"))
WORKTREES = pathlib.Path(os.environ.get("NIXBUMP_WORKTREES", HOME / "prs/worktrees"))
CACHE = pathlib.Path(os.environ.get("NIXBUMP_CACHE", HOME / ".cache/nixbump"))
PREPARED = CACHE / "prepared"
JOBS = CACHE / "jobs"
REVIEWS = CACHE / "reviews"
REVIEW_TRIES = 8  # each one waits up to 15 minutes for a macOS machine

ACCESS_TEAM = os.environ.get("NIXBUMP_ACCESS_TEAM", "")
ACCESS_AUD = os.environ.get("NIXBUMP_ACCESS_AUD", "")
ACCESS_EMAILS = os.environ.get("NIXBUMP_ACCESS_EMAILS", "").lower().split()

MAIL_TO = os.environ.get("NIXBUMP_MAIL_TO", "")
SMTP_HOST = os.environ.get("NIXBUMP_SMTP_HOST", "")
SMTP_USER = os.environ.get("NIXBUMP_SMTP_USER", "")
SMTP_PASSWORD_FILE = os.environ.get("NIXBUMP_SMTP_PASSWORD_FILE", "")
DASHBOARD = os.environ.get("NIXBUMP_URL", "http://127.0.0.1:8377").rstrip("/")

LOGS = "https://nixpkgs-update-logs.nixos.org"
PACKAGES = "https://channels.nixos.org/nixos-unstable/packages.json.br"
REFRESH_EVERY = 3600
LOG_DAYS = 14  # one r-ryantm cycle is about 11.5 days
BRANCH = "branch+"  # records of your own branches; other records are named after their package
ATTR_RE = re.compile(r"[A-Za-z0-9_+.\-]+")

SCHEMA = """
CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT);
CREATE TABLE IF NOT EXISTS pkg (attr TEXT PRIMARY KEY, pname TEXT, version TEXT, maintainers TEXT,
  description TEXT, homepage TEXT, changelog TEXT, file TEXT);
CREATE TABLE IF NOT EXISTS pr (number INTEGER PRIMARY KEY, title TEXT, author TEXT, draft INTEGER);
CREATE TABLE IF NOT EXISTS run (attr TEXT PRIMARY KEY, day TEXT, new TEXT, outcome TEXT, reason TEXT);
CREATE TABLE IF NOT EXISTS seen (file TEXT PRIMARY KEY);
CREATE TABLE IF NOT EXISTS master (attr TEXT PRIMARY KEY, version TEXT, url TEXT, tag TEXT, rev TEXT);
CREATE TABLE IF NOT EXISTS notified (attr TEXT, version TEXT, PRIMARY KEY (attr, version));
CREATE TABLE IF NOT EXISTS upstream (site TEXT, project TEXT, answer TEXT, checked INTEGER, PRIMARY KEY (site, project));
CREATE TABLE IF NOT EXISTS row (attr TEXT PRIMARY KEY, version TEXT, master TEXT, latest TEXT, how TEXT, bulk INTEGER, maintainers TEXT, description TEXT,
  homepage TEXT, changelog TEXT, file TEXT, newest TEXT, newest_url TEXT, state TEXT, reason TEXT,
  tried TEXT, last_run INTEGER, eta INTEGER, pos INTEGER,
  pr INTEGER, pr_title TEXT, pr_author TEXT, pr_draft INTEGER);
"""


def die(msg):
    sys.exit(f"nixbump: {msg}")


def db():
    CACHE.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(CACHE / "cache.db", timeout=60)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    if conn.execute("PRAGMA user_version").fetchone()[0] < 2:  # these tables got new columns; refresh fills them again
        conn.executescript("DROP TABLE IF EXISTS row; DROP TABLE IF EXISTS master; PRAGMA user_version = 2;" + SCHEMA)
        conn.execute("DELETE FROM meta WHERE key IN ('updated', 'master_rev')")
        conn.commit()
    conn.executescript(SCHEMA)
    return conn


def get_meta(conn, key):
    row = conn.execute("SELECT value FROM meta WHERE key = ?", (key,)).fetchone()
    return row and row[0]


def set_meta(conn, key, value):
    conn.execute("INSERT OR REPLACE INTO meta VALUES (?, ?)", (key, str(value)))


def fetch(url, headers=None):
    req = urllib.request.Request(url, headers={"User-Agent": "nixbump", **(headers or {})})
    return urllib.request.urlopen(req, timeout=120)


# ---------------------------------------------------------------- pure logic


NOOP = re.compile(
    r"diff was empty|no update necessary|version did not change|is not newer than"
    r"|Source url did not change|No rewrites performed|cause no rebuilds"
)
PENDING = re.compile(r"auto update branch exists|already be an open PR|Too many open PRs")
SKIPPED = re.compile(
    r"opts-out|not to edit|Do not update|not to update|asked to not|too many package rebuilds"
    r"|not compatible with|lockstep|currently skipped|bundlerEnv",
    re.I,
)


def classify(reason):
    # ponytail: matches r-ryantm's English messages; unknown text counts as a failure
    for outcome, pattern in (("noop", NOOP), ("pending", PENDING), ("skipped", SKIPPED)):
        if pattern.search(reason):
            return outcome
    return "failed"


RESULT = re.compile(r"\[result\] (Failed to update|Success updating) (\S+) (\S+) -> (\S+)")


def parse_worker_log(lines):
    """Yield (attr, new version or None, outcome, reason) for each finished job."""
    prev = ""
    for line in lines:
        line = line.strip()
        if m := RESULT.match(line):
            ok = m[1].startswith("Success")
            # updateScript jobs are logged as the placeholder "0 -> 1"
            new = None if (m[3], m[4]) == ("0", "1") else m[4]
            yield m[2], new, "success" if ok else classify(prev), "" if ok else prev[:300]
        elif re.search("[A-Za-z]{3}", line):  # skip closing braces and other debris
            prev = line


def pr_attrs(title):
    """Attribute names in an update PR title such as 'foo, bar: 1.0 -> 1.1'."""
    m = re.match(r"([\w.+\-, {}]+): \S+ (?:->|→) \S+", title)
    if not m:
        return []
    prefix, brace, inner = m[1].partition("{")
    names = inner.rstrip("} ") if brace else m[1]
    return [
        re.sub(r"^python3\d+Packages\.", "python3Packages.", (prefix if brace else "") + n.strip())
        for n in names.split(",")
        if n.strip()
    ]


def read_supervisor(path):
    """Read r-ryantm's own database: (candidates, log, {attr: (position, eta)}, running)."""
    conn = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
    # The bare columns come from the row holding max(), like the bot's own dequeue query.
    queue = conn.execute(
        """SELECT attr_path, f.name, payload, is_dequeued, last_started, order_jitter,
                  max(fetcher_run_started)
           FROM queue JOIN fetchers f USING (fetcher_id) GROUP BY fetcher_id, attr_path"""
    ).fetchall()
    log = {r[0]: r[1:] for r in conn.execute("SELECT attr_path, started, finished, exit_code FROM log")}
    conn.close()

    now = max((max(s, f or 0) for s, f, _ in log.values()), default=int(time.time()))
    running = {a for a, (s, f, _) in log.items() if f is None and s > now - 43200}
    candidates, pending = {}, {}
    for attr, fetcher, payload, dequeued, started, jitter, _ in queue:
        if fetcher != "updatescript" and (fetcher == "github" or attr not in candidates):
            _, new, *url = payload.split(" ")
            candidates[attr] = (new, url[0] if url else None)
        if not dequeued and attr not in running:
            pending[attr] = (started is not None, started or 0, jitter or 0, attr)

    # ponytail: assumes the last 3 days' pace continues. Good to a day or so, not to the hour.
    per_day = max(sum(s > now - 3 * 86400 for s, _, _ in log.values()) / 3, 1)
    order = {
        attr: (i, int(now + i / per_day * 86400))
        for i, attr in enumerate(sorted(pending, key=pending.get), 1)
    }
    return candidates, log, order, running


def decide_state(version, newest, run, pr, is_running, tracked, master=None):
    """Return (state, reason). `run` is (new version, outcome, reason) or None."""
    if pr:
        return "pr", ""
    if master and newer(master, version) and not (newest and newer(newest, master)):
        return "landed", "Waiting for nixos-unstable to catch up"
    version = master or version  # the bot and `prepare` work on master
    if is_running:
        return "running", ""
    if not tracked:
        return "untracked", ""
    tried, outcome, reason = run or (None, None, "")
    if tried and not newer(tried, version):
        tried, outcome, reason = None, None, ""  # that update has landed since
    if newest and (outcome is None or tried and tried != newest):
        return "waiting", f"Tried {tried}: {reason or outcome}" if tried else ""
    if outcome in ("failed", "skipped"):
        return outcome, reason
    if outcome == "pending":
        return "skipped", reason  # an old bot branch blocks the bot, but no PR is open
    if newest:
        # On "noop" the bot ran and saw no update, although GitHub or Repology list one.
        return ("closed", "") if outcome == "success" else ("missed", reason)
    return "current", reason


# ------------------------------------------------------------------- refresh


def stream_packages(stream):
    """Yield (attr, package) from '{"packages":{...' piecewise; whole, it takes 4 GB of memory."""
    decode = json.JSONDecoder().raw_decode
    buf, start = "", '"packages":{'
    while start not in buf:
        chunk = stream.read(1 << 20)
        if not chunk:
            raise ValueError("no packages in the package index")
        buf += chunk
    pos = buf.index(start) + len(start)
    while True:
        try:
            attr, end = decode(buf, pos)
            package, end = decode(buf, end + 1)
            last = buf[end] != ","
        except (ValueError, IndexError):  # cut off mid-entry: read more
            chunk = stream.read(1 << 20)
            if not chunk:
                raise ValueError("package index ended early") from None
            buf, pos = buf[pos:] + chunk, 0
            continue
        yield attr, package
        if last:
            return
        pos = end + 1


def refresh_packages(conn):
    etag = get_meta(conn, "etag")
    try:
        resp = fetch(PACKAGES, {"If-None-Match": etag} if etag else None)
    except urllib.error.HTTPError as e:
        if e.code == 304:
            return
        raise

    def first(x):
        return x[0] if isinstance(x, list) and x else x or None

    def row(attr, p):
        meta = p.get("meta", {})
        people = " ".join(m["github"].lower() for m in meta.get("maintainers", []) if m.get("github"))
        return (
            attr, p.get("pname"), p.get("version") or "", f" {people} ", meta.get("description"),
            first(meta.get("homepage")), first(meta.get("changelog")), meta.get("position"),
        )

    with tempfile.TemporaryFile() as packed:
        shutil.copyfileobj(resp, packed)
        packed.seek(0)
        with conn, subprocess.Popen(["brotli", "-dc"], stdin=packed, stdout=subprocess.PIPE, encoding="utf-8") as p:
            conn.execute("DELETE FROM pkg")
            conn.executemany(
                "INSERT OR REPLACE INTO pkg VALUES (?,?,?,?,?,?,?,?)", itertools.starmap(row, stream_packages(p.stdout))
            )
    with conn:
        # r-ryantm says python3Packages, the channel index says python314Packages
        python = conn.execute("SELECT version FROM pkg WHERE attr = 'python3'").fetchone()[0]
        prefix = "python" + "".join(python.split(".")[:2]) + "Packages."
        conn.execute(
            "UPDATE pkg SET attr = 'python3Packages.' || substr(attr, ?) WHERE substr(attr, 1, ?) = ?",
            (len(prefix) + 1, len(prefix), prefix),
        )
        set_meta(conn, "etag", resp.headers.get("ETag") or "")


# The walk of pkgs/top-level/packages-info.nix, which makes the channel's package index, for versions and sources.
MASTER_VERSIONS = """{ tree }:
let
  pkgs = import (/. + tree) { config = import (/. + tree + "/pkgs/top-level/packages-config.nix"); };
  inherit (pkgs) lib;
  text = x: if builtins.isString x then builtins.unsafeDiscardStringContext x else null;
  source = src: if !(lib.isAttrs src) then [ ] else map text [
    (src.url or (if src.urls or [ ] != [ ] then lib.head src.urls else null)) (src.tag or null) (src.rev or null)
  ];
  try = value: let result = builtins.tryEval (builtins.deepSeq value value); in if result.success then result.value else [ ];
  walk = path: value:
    if path == [ "AAAAAASomeThingsFailToEvaluate" ] || !(lib.isAttrs value) then [ ]
    else if lib.isDerivation value then
      [ { name = lib.showAttrPath path; value = [ (value.version or "") ] ++ try (source (value.src or null)); } ]
    else if value.recurseForDerivations or false then
      lib.concatLists (lib.mapAttrsToList (name: walk (path ++ [ name ])) value)
    else [ ];
in
builtins.toJSON (lib.listToAttrs (walk [ ] (lib.recurseIntoAttrs pkgs)))"""


def python_alias(versions):
    """r-ryantm and people say python3Packages, the index says python314Packages."""
    prefix = "python" + "".join(versions["python3"][0].split(".")[:2]) + "Packages."
    return {("python3Packages." + a[len(prefix):] if a.startswith(prefix) else a): v for a, v in versions.items()}, prefix


def refresh_master(conn):
    """Read every version in master, where updates are merged days before they reach the channel."""
    if not NIXPKGS.exists() or not shutil.which("nix-instantiate"):
        return  # optional: without a clone and Nix the dashboard shows the channel only
    tree = CACHE / "master"
    try:
        run("git", "fetch", "--quiet", "upstream", "master", cwd=NIXPKGS, capture=True)
        rev = run("git", "rev-parse", "upstream/master", cwd=NIXPKGS, capture=True)
        if rev == get_meta(conn, "master_rev"):
            return
        if tree.exists():
            run("git", "checkout", "--quiet", "--force", "--detach", rev, cwd=tree, capture=True)
        else:
            run("git", "worktree", "add", "--quiet", "--force", "--detach", tree, rev, cwd=NIXPKGS, capture=True)
        versions, prefix = python_alias(json.loads(run(
            "nix-instantiate", *restricted(tree), "--eval", "--raw", "--argstr", "tree", tree, "--expr", MASTER_VERSIONS,
            capture=True,
        )))
    except subprocess.CalledProcessError as e:
        return print(f"keeping the old versions of master: {describe(e)}", file=sys.stderr, flush=True)
    with conn:
        conn.execute("DELETE FROM master")
        conn.executemany("INSERT INTO master VALUES (?,?,?,?,?)", ((a, *(v + [None] * 3)[:4]) for a, v in versions.items()))
        set_meta(conn, "master_rev", rev)
        set_meta(conn, "python_prefix", prefix)


def repology_name(conn, attr):
    return attr.replace("python3Packages.", get_meta(conn, "python_prefix") or "python3Packages.")


def where_to_ask(conn, m):
    """The sites that can know the newest version of a row of `master`, best first: [(site, project, tag)]."""
    src = (m["url"], m["tag"], m["rev"])
    site, project, tag = latest.source(m["attr"], src)
    if site == "repology":
        project = repology_name(conn, project)
    listed = latest.from_index(m["attr"], m["version"], src)
    return ([(*listed, None)] if listed else []) + [(site, project, tag)]


def save_answers(conn, site, answers):
    now = int(time.time())
    with conn:
        conn.executemany("INSERT OR REPLACE INTO upstream VALUES (?,?,?,?)", ((site, p, json.dumps(a), now) for p, a in answers.items()))


def refresh_upstream(conn, seconds=300):
    """Ask upstream sites about projects not checked for a day, for a limited time. Takes a few hours to get around once."""
    refresh_repology(conn, time.time() + seconds / 3)
    stop, old = time.time() + seconds, time.time() - 86400
    checked = {(r["site"], r["project"]): r["checked"] for r in conn.execute("SELECT site, project, checked FROM upstream")}
    for site in filter(None, dict.fromkeys(latest.SETS.values())):
        if int(get_meta(conn, f"index_{site}") or 0) < old:
            try:
                answers = latest.index(site)
            except Exception as e:  # the old answers stay; other sites still get their turn
                print(f"{site} index: {describe(e)}: {e}", file=sys.stderr, flush=True)
                continue
            save_answers(conn, site, answers)
            checked.update({(site, p): time.time() for p in answers})
            with conn:
                set_meta(conn, f"index_{site}", int(time.time()))
    mine = {r[0] for r in conn.execute("SELECT attr FROM pkg WHERE instr(maintainers, ?)", (f" {login(conn).lower()} ",))}
    due = {}
    for m in conn.execute("SELECT * FROM master"):
        places = where_to_ask(conn, m)
        if m["attr"] in mine:  # yours are checked at every refresh, so that you hear about new versions soon
            if checked.get(places[-1][:2], 0) < time.time() - 1800:
                due[places[-1][:2]] = (-1, 0)
            continue
        if len(places) == 2 and places[0][:2] in checked:
            continue
        place, bulk = places[-1][:2], m["attr"].partition(".")[0] in latest.SETS
        if place[0] != "repology" and checked.get(place, 0) < old:
            due[place] = min(due.get(place, (2, 0)), (int(bulk), checked.get(place, 0)))
    due_order = {place: order[0] for place, order in due.items()}
    due = sorted(due, key=due.get)  # what you can update comes first, then the longest unchecked
    github = [p for site, p in due if site == "github"]
    # one site after the other, so that a slow one does not hold up the rest
    others = sorted((place for place in due if place[0] != "github"), key=lambda place: (due_order[place], place[0]))

    tired = set()  # sites that asked us to slow down; they get a rest until the next refresh

    def one(place):
        return {place[1]: latest.ask(*place)}

    def work(jobs, ask, workers):
        with ThreadPoolExecutor(workers) as pool:
            for start in range(0, len(jobs), workers * 4):
                if time.time() > stop:
                    return
                part = [job for job in jobs[start: start + workers * 4] if job[0] not in tired]
                for (site, _), future in [(job, pool.submit(ask, job[1] if site_is_batch(job) else job)) for job in part]:
                    try:
                        save_answers(conn, site, future.result())
                    except Exception as e:
                        if getattr(e, "code", None) == 429:
                            tired.add(site)
                        print(f"{site}: {type(e).__name__}: {str(e)[:150]}", file=sys.stderr, flush=True)

    def site_is_batch(job):
        return isinstance(job[1], list)

    work([("github", github[i: i + 50]) for i in range(0, len(github), 50)], latest.ask_github, 4)
    work(others, one, 6)


def refresh_repology(conn, stop):
    """Go through Repology's list of nixpkgs once a day, over several refreshes. It knows what no other site does."""
    at = get_meta(conn, "repology_at") or ""
    if not at and int(get_meta(conn, "repology_done") or 0) > time.time() - 86400:
        return
    try:
        while time.time() < stop:
            answers, at = latest.repology_page(at)
            save_answers(conn, "repology", answers)
            with conn:
                set_meta(conn, "repology_at", at)
                if not at:
                    set_meta(conn, "repology_done", int(time.time()))
            if not at:
                return
            time.sleep(1)  # they allow one request per second
    except Exception as e:
        print(f"repology: {type(e).__name__}: {str(e)[:150]}", file=sys.stderr, flush=True)


NAMES = {"github": "GitHub", "pypi": "PyPI", "npm": "npm", "crates": "crates.io", "gnome": "GNOME", "gem": "RubyGems", "repology": "Repology",
         "cran": "CRAN and Bioconductor", "hackage": "Hackage", "typst": "Typst", "cpan": "CPAN", "emacs": "MELPA and ELPA",
         "quicklisp": "Quicklisp"}


def look_up(conn, m, answers):
    """(newest version, site, project) for a row of `master` from the saved answers, or None."""
    for site, project, tag in [*where_to_ask(conn, m), ("repology", repology_name(conn, m["attr"]), None)]:
        answer = answers.get((site, project))
        if site == "cran" and not answer and ("cran", "ggplot2") in answers:
            return m["version"], "CRAN, which removed it", project
        if answer and (found := latest.pick(m["attr"], m["version"], tag, json.loads(answer))):
            return found, NAMES.get(site) or site.partition(":")[2], project
    return None


def newest_known(version, master, own, candidate, run):
    """Return (latest version or None if unknown, how we know). Our own answer wins: it knows the source nixpkgs uses."""
    if own:
        return own[0], own[1]
    if candidate and newer(candidate, master or version):
        return candidate, "r-ryantm"
    if run and run[1] in ("noop", "success"):
        return master or version, "r-ryantm"
    return None, None


def refresh_worker_logs(conn):
    today = dt.datetime.now(dt.timezone.utc).date()
    oldest = str(today - dt.timedelta(days=LOG_DAYS))
    index = fetch(f"{LOGS}/~workers/").read().decode()
    seen = {r[0] for r in conn.execute("SELECT file FROM seen")}
    names = sorted(set(re.findall(r'"(\d{4}-\d\d-\d\d-worker\d+\.stdout\.log)"', index)))
    names = [n for n in names if n[:10] >= oldest and n not in seen]

    def load(name):
        with fetch(f"{LOGS}/~workers/{name}") as resp:
            return name, list(parse_worker_log(line.decode(errors="replace") for line in resp))

    with ThreadPoolExecutor(4) as pool:
        for name, results in pool.map(load, names):
            with conn:
                conn.executemany(
                    """INSERT INTO run VALUES (?,?,?,?,?) ON CONFLICT DO UPDATE SET day = excluded.day,
                       new = excluded.new, outcome = excluded.outcome, reason = excluded.reason
                       WHERE excluded.day >= run.day""",
                    [(attr, name[:10], new, outcome, reason) for attr, new, outcome, reason in results],
                )
                if name[:10] < str(today):  # today's files still grow
                    conn.execute("INSERT OR IGNORE INTO seen VALUES (?)", (name,))


PR_QUERY = """query($after: String) { repository(owner: "NixOS", name: "nixpkgs") {
  pullRequests(first: 100, after: $after, %s) { pageInfo { hasNextPage endCursor }
    nodes { number title isDraft state updatedAt baseRefName author { login } } } } }"""


def refresh_prs(conn):
    """List every open PR once, then only read what changed since."""
    since = get_meta(conn, "prs_synced")
    started = dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    query = PR_QUERY % (
        "orderBy: {field: UPDATED_AT, direction: DESC}" if since
        else "states: OPEN, orderBy: {field: CREATED_AT, direction: ASC}"
    )
    after = None
    with conn:
        while True:
            cmd = ["gh", "api", "graphql", "-f", f"query={query}"] + (["-f", f"after={after}"] if after else [])
            out = subprocess.run(cmd, capture_output=True, text=True, check=True).stdout
            page = json.loads(out)["data"]["repository"]["pullRequests"]
            for n in page["nodes"]:
                conn.execute("DELETE FROM pr WHERE number = ?", (n["number"],))
                if n["state"] == "OPEN" and not n["baseRefName"].startswith("release-"):
                    author = (n["author"] or {}).get("login", "ghost")
                    conn.execute("INSERT INTO pr VALUES (?,?,?,?)", (n["number"], n["title"], author, n["isDraft"]))
            after = page["pageInfo"]["endCursor"]
            reached_known = since and page["nodes"] and page["nodes"][-1]["updatedAt"] < since
            if not page["pageInfo"]["hasNextPage"] or reached_known:
                break
        set_meta(conn, "prs_synced", started)


def rebuild(conn, state_db):
    candidates, log, order, running = read_supervisor(state_db)
    runs = {r["attr"]: (r["new"], r["outcome"], r["reason"]) for r in conn.execute("SELECT * FROM run")}
    prs = {}
    for r in conn.execute("SELECT * FROM pr ORDER BY number"):
        for attr in pr_attrs(r["title"]):
            prs[attr] = r
    packages = {r["attr"]: dict(r) for r in conn.execute("SELECT * FROM pkg")}
    masters = {r["attr"]: r for r in conn.execute("SELECT * FROM master")}
    answers = {(r["site"], r["project"]): r["answer"] for r in conn.execute("SELECT * FROM upstream")}
    for attr in order.keys() - packages.keys():  # queued by the bot, but not in the channel index
        packages[attr] = {"attr": attr, "version": ""}
    tracked = {(p.get("file"), p.get("pname")): a for a, p in packages.items() if a in log or a in order}

    rows, known = [], {}
    for attr, p in packages.items():
        version, m = p["version"], masters.get(attr)
        master = m and m["version"]
        candidate, url = candidates.get(attr, (None, None))
        own = look_up(conn, m, answers) if m else None
        known[attr] = (*newest_known(version, master, own, candidate, runs.get(attr)), own, url)
    better = {
        (packages[a].get("file"), masters[a]["version"]): a for a, k in known.items()
        if k[1] and k[1] not in ("Repology", "r-ryantm") and packages[a].get("file") and a in masters
    }
    for attr, p in packages.items():
        version, m = p["version"], masters.get(attr)
        master = m and m["version"]
        newest, how, own, url = known[attr]
        if how == "Repology" and (other := better.get((p.get("file"), master))):  # git knows more than git-doc
            newest, how = known[other][0], f"{known[other][1]}, as {other}"
        twin = tracked.get((p.get("file"), p.get("pname"))) if p.get("file") else None
        if not newest and twin and known[twin][0] and masters.get(twin) and masters[twin]["version"] == master:
            newest, how = known[twin][0], f"{known[twin][1]}, as {twin}"
        found = newest
        if own and own[1] == "GitHub":
            url = f"https://github.com/{own[2]}/releases"
        if not newest or not newer(newest, version):
            newest = url = None
        pr = prs.get(attr)
        is_tracked = attr in log or attr in order
        state, reason = decide_state(version, newest, runs.get(attr), pr, attr in running, is_tracked, master)
        if state == "landed":
            newest = newest or master
        if state == "untracked" and twin:
            reason = f"Same package as {twin}"
        pos, eta = order.get(attr, (None, None))
        rows.append((
            attr, version, master, found, how, attr.partition(".")[0] in latest.SETS or None, p.get("maintainers"), p.get("description"), p.get("homepage"), p.get("changelog"),
            p.get("file"), newest, url, state, reason, (runs.get(attr) or [None])[0],
            log[attr][0] if attr in log else None, eta, pos,
            *((pr["number"], pr["title"], pr["author"], pr["draft"]) if pr else (None,) * 4),
        ))
    with conn:
        conn.execute("DELETE FROM row")
        conn.executemany(f"INSERT INTO row VALUES ({','.join('?' * 23)})", rows)
        set_meta(conn, "updated", int(time.time()))


def login(conn):
    user = get_meta(conn, "login")
    if not user:
        user = subprocess.run(
            ["gh", "api", "user", "--jq", ".login"], capture_output=True, text=True, check=True
        ).stdout.strip()
        with conn:
            set_meta(conn, "login", user)
    return user


def send_mail(subject, text, thread=None):
    if not (MAIL_TO and SMTP_HOST and SMTP_USER and SMTP_PASSWORD_FILE):
        raise RuntimeError("set NIXBUMP_MAIL_TO, NIXBUMP_SMTP_HOST, NIXBUMP_SMTP_USER and NIXBUMP_SMTP_PASSWORD_FILE first")
    message = EmailMessage()
    message["Subject"], message["From"], message["To"] = " ".join(subject.split()), f"nixbump <{SMTP_USER}>", MAIL_TO
    if thread:  # mail programs group everything about one PR
        message["References"] = message["In-Reply-To"] = f"<{re.sub(r'[^A-Za-z0-9]+', '-', thread)}@nixbump>"
    message.set_content(text)
    host, _, port = SMTP_HOST.partition(":")
    with smtplib.SMTP(host, int(port or 587), timeout=60) as smtp:
        smtp.starttls(context=ssl.create_default_context())
        smtp.login(SMTP_USER, pathlib.Path(SMTP_PASSWORD_FILE).read_text().strip())
        smtp.send_message(message)


def new_versions(conn):
    """Packages you maintain with a newer version that is not in master and that you were not told about."""
    return conn.execute(
        # one attribute per definition: semgrep, not also python3Packages.semgrep
        """SELECT *, min(length(attr)) FROM row WHERE instr(maintainers, ?) AND newest IS NOT NULL AND state != 'landed'
           AND bulk IS NULL AND NOT EXISTS (SELECT 1 FROM notified n WHERE n.attr = row.attr AND n.version = row.newest)
           GROUP BY coalesce(file, attr) ORDER BY attr""", (f" {login(conn).lower()} ",)
    ).fetchall()


def describe_version(r):
    lines = [f"{r['attr']}: {r['master'] or r['version']} -> {r['newest']}", f"  Found by: {r['how']}"]
    if r["newest_url"]:
        lines.append(f"  Releases: {r['newest_url']}")
    if r["pr"]:
        lines.append(f"  Open PR:  https://github.com/NixOS/nixpkgs/pull/{r['pr']} ({r['pr_title']}, by {r['pr_author']})")
    if r["eta"]:
        lines.append(f"  The bot tries it around {time.strftime('%b %d', time.localtime(r['eta']))}")
    return "\n".join([*lines, f"  Update it: {DASHBOARD}/#update={urllib.parse.quote(r['attr'])}"])


def notify(conn):
    if not MAIL_TO or not (news := new_versions(conn)):
        return
    one = f"{news[0]['attr']} {news[0]['newest']} is out"
    try:
        send_mail(one if len(news) == 1 else f"New versions of {len(news)} packages you maintain", "\n\n".join(map(describe_version, news)))
    except (OSError, RuntimeError, smtplib.SMTPException) as e:  # not marked as told, so the next refresh tries again
        return print(f"mail: {type(e).__name__}: {str(e)[:200]}", file=sys.stderr, flush=True)
    with conn:
        # every name of each package, or its twin would be announced next time
        conn.execute("INSERT OR IGNORE INTO notified SELECT attr, newest FROM row WHERE newest IS NOT NULL AND state != 'landed'"
                     " AND instr(maintainers, ?)", (f" {login(conn).lower()} ",))


COMMENTS = """query($search: String!) { search(query: $search, type: ISSUE, first: 50) { nodes { ... on PullRequest {
  number title url
  comments(last: 30) { nodes { id url createdAt body author { login __typename } } }
  reviews(last: 30) { nodes { id url createdAt state body author { login __typename }
    comments(first: 30) { nodes { path body } } } } } } } }"""
COMMENTED_REPOS = ("NixOS/nixpkgs", "Defelo/nixpkgs-review-gha")


def mail_comments(conn):
    """Email what other people wrote on your PRs since this was turned on, one message per PR."""
    if not MAIL_TO:
        return
    now, me = dt.datetime.now(dt.timezone.utc), login(conn)
    since = get_meta(conn, "comments_since")
    if not since:
        since = now.strftime("%Y-%m-%dT%H:%M:%SZ")
        with conn:
            set_meta(conn, "comments_since", since)
    recent = max(since[:10], str(now.date() - dt.timedelta(days=14)))
    search = " ".join(["is:pr", f"author:{me}", f"updated:>={recent}", *(f"repo:{r}" for r in COMMENTED_REPOS)])
    out = run("gh", "api", "graphql", "-f", f"query={COMMENTS}", "-f", f"search={search}", capture=True)
    told = {r[0] for r in conn.execute("SELECT attr FROM notified WHERE version = 'comment'")}
    for pr in json.loads(out)["data"]["search"]["nodes"]:
        new = [
            c for c in pr["comments"]["nodes"] + pr["reviews"]["nodes"]
            if c["createdAt"] >= since and c["id"] not in told
            and c["author"] and c["author"]["login"] != me and c["author"]["__typename"] != "Bot"
        ]
        if not new:
            continue
        new.sort(key=lambda c: c["createdAt"])
        parts = []
        for c in new:
            did = {"APPROVED": "approved", "CHANGES_REQUESTED": "asked for changes", "DISMISSED": "had a review dismissed"}
            notes = [c["body"], *(f"{n['path']}:\n{n['body']}" for n in c.get("comments", {}).get("nodes", []))]
            text = "\n\n".join(n.strip() for n in notes if n.strip())
            parts.append(f"{c['author']['login']} {did.get(c.get('state'), 'commented')}:\n\n{text[:4000]}\n\n{c['url']}")
        people = ", ".join(dict.fromkeys(c["author"]["login"] for c in new))
        send_mail(f"{people} on {pr['title']} (#{pr['number']})", "\n\n----\n\n".join(parts), pr["url"])
        with conn:
            conn.executemany("INSERT OR IGNORE INTO notified VALUES (?, 'comment')", ((c["id"],) for c in new))


def mail_review(key, state):
    """Email the result of a finished review."""
    info = load_record(key)
    report = state.get("report") or ""
    body = report.partition("\n---\n")[2] or report  # without the technical header
    result = "stopped before it was done" if state["state"] == "stopped" else "all good" if ":white_check_mark:" in report[:40] else "has failures"
    plain = re.sub(r"\n{3,}", "\n\n", re.sub(r"<[^>]+>|[*`]", "", re.sub(r"^ +", "", body, flags=re.M)))
    icons = {":white_check_mark:": "OK:", ":x:": "FAILED:", ":warning:": "!", ":fast_forward:": "Skipped:", ":grey_question:": "?"}
    for icon, word in icons.items():
        plain = plain.replace(icon, word)
    links = f"PR:        {info['pr_url']}\nRun:       {state['url']}\nDashboard: {DASHBOARD}/#update={urllib.parse.quote(key)}"
    send_mail(f"Review {result}: {info['title']} (#{state['pr']})", f"{links}\n\n{plain}".strip(), info["pr_url"])


def refresh(**limits):
    conn = db()
    login(conn)
    steps = (("package index", refresh_packages), ("master", refresh_master), ("r-ryantm results", refresh_worker_logs), ("open PRs", refresh_prs),
             ("upstream versions", lambda conn: refresh_upstream(conn, **limits)))
    for name, step in steps:
        t = time.time()
        print(f"refresh: {name}...", end=" ", flush=True)
        step(conn)
        print(f"{time.time() - t:.0f}s", flush=True)
    with tempfile.TemporaryDirectory() as tmp:
        path = pathlib.Path(tmp) / "state.db"
        path.write_bytes(fetch(f"{LOGS}/~supervisor/state.db").read())
        rebuild(conn, path)
    notify(conn)
    print("refresh: done", flush=True)


# ----------------------------------------------------------------- dashboard

SORTS = {"attr": "attr COLLATE NOCASE", "last_run": "last_run", "eta": "eta", "state": "state", "pr": "pr"}


def prepared():
    out = {}
    for path in PREPARED.glob("*.json"):
        info = json.loads(path.read_text())
        out[path.stem] = {k: info.get(k) for k in ("ok", "pr_url", "branch", "title")}
    return out


def query_rows(conn, params):
    where, args = ["1"], []
    if q := params.get("q", "").strip():
        where.append("(attr LIKE ? OR description LIKE ?)")
        args += [f"%{q}%"] * 2
    if params.get("mine"):
        where.append("instr(maintainers, ?)")
        args.append(f" {(get_meta(conn, 'login') or '').lower()} ")
    if params.get("outdated"):
        where.append("newest IS NOT NULL AND state != 'landed' AND bulk IS NULL")
    scope = " AND ".join(where)
    counts = dict(conn.execute(f"SELECT state, count(*) FROM row WHERE {scope} GROUP BY state", args).fetchall())
    if state := params.get("state"):
        scope += " AND state = ?"
        args.append(state)
    sort = SORTS.get(params.get("sort"), SORTS["attr"])
    direction = "DESC" if params.get("dir") == "desc" else "ASC"
    rows = conn.execute(
        f"SELECT * FROM row WHERE {scope} ORDER BY {sort} IS NULL, {sort} {direction}, attr LIMIT 100 OFFSET ?",
        [*args, max(int(params.get("offset", 0)), 0)],
    ).fetchall()
    ready = prepared()
    return {
        "login": get_meta(conn, "login"), "updated": int(get_meta(conn, "updated") or 0),
        "has_master": bool(get_meta(conn, "master_rev")),
        "counts": counts, "rows": [{**dict(r), "prepared": ready.get(r["attr"])} for r in rows],
        "branches": [{**info, "key": key} for key, info in sorted(ready.items()) if info["branch"]],
    }


def latest_log(conn, attr):
    if not conn.execute("SELECT 1 FROM row WHERE attr = ?", (attr,)).fetchone():
        return {"error": "Unknown package"}
    base = f"{LOGS}/{urllib.parse.quote(attr, safe='')}/"
    try:
        names = sorted(re.findall(r'"(\d{4}-\d\d-\d\d\.log)"', fetch(base).read().decode()))
        if not names:
            return {"error": "No r-ryantm log kept for this package"}
        lines = fetch(base + names[-1]).read().decode(errors="replace").strip().splitlines()
    except urllib.error.HTTPError as e:
        return {"error": f"No r-ryantm log (HTTP {e.code})"}
    return {"url": base + names[-1], "tail": "\n".join(lines[-40:])}


# Updates started from the dashboard run as `nixbump.py prepare|check ATTR` in the background.
# ponytail: one at a time, because a build already uses every core
JOB = None
JOB_LOCK = threading.Lock()


def running_job():
    return JOB if JOB and JOB["proc"].poll() is None else None


def start_job(cmd, attr, data):
    global JOB
    options = []
    if version_cmd := str(data.get("version_cmd") or "").strip():
        options.append(f"--version-cmd={version_cmd}")
    if data.get("no_smoke"):
        options.append("--no-smoke")
    with JOB_LOCK:
        if busy := running_job():
            raise RuntimeError(f"{busy['attr']} is still running. Wait for it or cancel it.")
        JOBS.mkdir(parents=True, exist_ok=True)
        with open(JOBS / f"{attr}.log", "wb") as log:
            proc = subprocess.Popen(
                [sys.executable, "-u", __file__, cmd, *options, attr], stdin=subprocess.DEVNULL,
                stdout=log, stderr=subprocess.STDOUT, start_new_session=True,
            )
        JOB = {"attr": attr, "cmd": cmd, "proc": proc, "started": int(time.time()), "cancelled": False}


def check_latest(attr, _):
    """Look for the newest version of one package right now."""
    conn = db()
    m = conn.execute("SELECT * FROM master WHERE attr = ?", (attr,)).fetchone()
    if not m:
        raise RuntimeError("this needs a nixpkgs clone and a package that is still in master")
    found = None
    for site, project, tag in dict.fromkeys([where_to_ask(conn, m)[-1], ("repology", repology_name(conn, attr), None)]):
        try:
            answer = latest.ask_github([project])[project] if site == "github" else latest.ask(site, project)
        except (OSError, RuntimeError) as e:
            raise RuntimeError(f"{NAMES.get(site, site)} did not answer: {str(e)[:200]}") from None
        save_answers(conn, site, {project: answer})
        if version := latest.pick(attr, m["version"], tag, answer):
            found = version, NAMES.get(site) or site.partition(":")[2]
            break
    if not found:
        return {"note": "Could not find out: neither the source of this package nor Repology lists its versions."}
    row = conn.execute("SELECT * FROM row WHERE attr = ?", (attr,)).fetchone()
    last = conn.execute("SELECT new, outcome, reason FROM run WHERE attr = ?", (attr,)).fetchone()
    newest = found[0] if newer(found[0], row["version"]) else None
    state, reason = decide_state(
        row["version"], newest, last and tuple(last), row["pr"], row["state"] == "running", row["state"] != "untracked", m["version"]
    )
    with conn:
        conn.execute("UPDATE row SET latest = ?, how = ?, newest = ?, state = ?, reason = ? WHERE attr = ?",
                     (*found, newest, state, reason if state != "untracked" else row["reason"], attr))
    return {"note": f"{found[1]}: " + (f"{found[0]} is newer" if newer(found[0], m["version"]) else f"{found[0]} is the latest")}


def cancel_job(attr, _):
    job = running_job()
    if not job or job["attr"] != attr:
        raise RuntimeError("nothing is running")
    # Ctrl-C first, so that `prepare` removes its worktree; the second time, make it stop.
    os.killpg(job["proc"].pid, signal.SIGKILL if job["cancelled"] else signal.SIGINT)
    job["cancelled"] = True


def discard(attr, _):
    with JOB_LOCK:
        if (busy := running_job()) and busy["attr"] == attr:
            raise RuntimeError("cancel the running job first")
        if not attr.startswith(BRANCH) and (tree := tree_path(attr)).exists():  # your own worktree stays
            run("git", "worktree", "remove", "--force", tree, cwd=NIXPKGS)
        record_path(attr).unlink(missing_ok=True)
        (REVIEWS / f"{attr}.json").unlink(missing_ok=True)
        (JOBS / f"{attr}.log").unlink(missing_ok=True)


# Also inside the Nix sandbox, see SMOKE. Nix can be set to fall back to no sandbox, hence the guard.
TRY = """{ tree, attr, command }:
let
  pkgs = import (/. + tree) { config.allowUnfree = true; };
  package = pkgs.lib.getAttrFromPath (pkgs.lib.splitString "." attr) pkgs;
in
pkgs.runCommand "nixbump-try" { nativeBuildInputs = [ package pkgs.cacert ]; inherit command; } ''
  if [ -e /home ]; then echo "refusing to run outside the Nix sandbox"; exit 1; fi
  export HOME=$TMPDIR
  status=0
  timeout 60 bash -c "$command" > $out 2>&1 < /dev/null || status=$?
  echo "[exit status $status]" >> $out
''"""


def try_command(attr, data):
    info = load_record(attr)
    command = str(data.get("command") or "").strip()
    if not info.get("built") or not command:
        raise RuntimeError("build the package first" if command else "enter a command")
    out = run(
        "nix", "build", "--no-link", "--print-out-paths", *restricted(info["tree"]), "--impure", "--expr", TRY,
        "--argstr", "tree", info["tree"],
        "--argstr", "attr", info["attr"], "--argstr", "command", command, capture=True,
    )
    return {"output": tail(out, 20_000)}


def editable(info):
    """The files next to the ones the update changed, because the fix often belongs in another one."""
    tree = pathlib.Path(info["tree"])
    changed = run("git", "diff", "--name-only", f"{info['base']}..HEAD", cwd=tree, capture=True).splitlines()
    beside = [f":(glob){d}/*" for d in {os.path.dirname(name) for name in changed} if d]
    if not beside:
        return []
    # ponytail: existing files only. To add one, such as a patch, use a terminal.
    names = [
        name for name in run("git", "ls-files", "--", *beside, cwd=tree, capture=True).splitlines()
        if (tree / name).is_file() and not (tree / name).is_symlink() and (tree / name).stat().st_size < 300_000
    ]
    row = db().execute("SELECT file FROM row WHERE attr = ?", (info["attr"],)).fetchone()
    definition = ((row and row[0]) or "").rpartition(":")[0]
    return sorted(names, key=lambda name: (name != definition, name not in changed, name))


def read_file(info, name):
    if name not in editable(info):
        raise RuntimeError("this file cannot be edited here")
    text = pathlib.Path(info["tree"], name).read_bytes().decode()
    return {"file": name, "text": text, "sha": hashlib.sha256(text.encode()).hexdigest()}


def load_for_edit(attr):
    if (busy := running_job()) and busy["attr"] == attr:
        raise RuntimeError("wait for the running job")
    return load_record(attr)


def commits(info):
    ids = run("git", "rev-list", "--reverse", f"{info['base']}..HEAD", cwd=info["tree"], capture=True).split()
    return [
        {"id": i, "message": run("git", "log", "-1", "--format=%B", i, cwd=info["tree"], capture=True)} for i in ids
    ]


def reword(attr, data):
    """Change one commit message. The code stays the same, so passed checks still count."""
    with JOB_LOCK:
        info, message = load_for_edit(attr), data.get("message")
        tree, existing = info["tree"], commits(info)
        ids = [c["id"] for c in existing]
        if data.get("id") not in ids:
            raise RuntimeError("the commits changed since you opened them; copy your text and open the update again")
        if not isinstance(message, str) or not message.strip():
            raise RuntimeError("a commit needs a message")
        message = message.replace("\r\n", "\n").strip()
        at = ids.index(data["id"])
        if message == existing[at]["message"]:
            return {}
        # Rebuild this commit and the ones after it, with the same files, authors and dates.
        parent = None
        for old in ids[at:]:
            header, _, text = run("git", "cat-file", "commit", old, cwd=tree, capture=True).partition("\n\n")
            header = re.sub(r"^gpgsig.*\n(?: .*\n?)*", "", header + "\n", flags=re.M).rstrip("\n")
            if parent:
                header = re.sub(r"^parent .*$", f"parent {parent}", header, count=1, flags=re.M)
            raw = f"{header}\n\n{message if old == data['id'] else text}\n"
            parent = run("git", "hash-object", "-t", "commit", "-w", "--stdin", cwd=tree, capture=True, stdin=raw)
        run("git", "reset", "--soft", "--quiet", parent, cwd=tree)
        if info.get("head") == ids[-1]:
            info["head"] = parent
        if info["title"] == existing[at]["message"].splitlines()[0]:
            info["title"] = message.splitlines()[0]  # nixpkgs wants the PR title to match
        save_record(info)
        return {}


MAINTAINER_TITLE = re.compile(r"[^:]+: add \S+ (to maintainers|as (a )?maintainer)")
MAINTAINERS = """p: {
  build = p.drvPath;
  github = map (m: m.github or "") (p.meta.maintainers or [ ]);
  position = p.meta.maintainersPosition or null;
}"""


def maintainer_commit(existing):
    return next((c["id"] for c in existing if MAINTAINER_TITLE.fullmatch(c["message"].splitlines()[0])), None)


def main_commit(existing):
    """Where edits belong unless you say otherwise: the last commit that is not only about maintainers."""
    others = [c["id"] for c in existing if c["id"] != maintainer_commit(existing)]
    return (others or [existing[-1]["id"]])[-1]


def add_to_maintainers(text, line, handle):
    """Add a handle to the list that starts on this line, or return None if it is not a plain list."""
    start = sum(len(part) for part in text.splitlines(True)[: line - 1])
    m = re.compile(r"( *)maintainers = (?:with ([\w.]+);\s*)?\[([^\[\]()]*)\];").match(text, start)
    if not m:
        return None
    names = re.sub(r"#.*", "", m[3]).split()
    if m[2]:
        item = f"maintainers.{handle}" if m[2] == "lib" else handle
    elif names:
        item = names[-1].rpartition(".")[0] + "." * ("." in names[-1]) + handle
    else:
        return text[: m.end(1)] + f"maintainers = with lib.maintainers; [ {handle} ];" + text[m.end():]
    return f"{text[: m.end(3)]} {item} {text[m.end(3):]}"


def maintainers(info):
    return json.loads(run("nix", "eval", "--json", *in_tree(info["tree"]), info["attr"], "--apply", MAINTAINERS, capture=True))


def maintain(attr, data):
    """Add you to the package's maintainers in a commit of its own, or drop that commit again."""
    with JOB_LOCK:
        info = load_for_edit(attr)
        tree, existing = info["tree"], commits(info)
        mine, head = maintainer_commit(existing), existing[-1]["id"]
        if bool(data.get("on")) == bool(mine):
            return {}
        if run("git", "status", "--porcelain", cwd=tree, capture=True):
            raise RuntimeError(f"uncommitted changes in {tree}; commit them first")
        before = maintainers(info)
        try:
            if mine:
                run("git", "rebase", "--quiet", "--onto", f"{mine}~1", mine, cwd=tree, capture=True)
            else:
                add_me(info, before)
            after = maintainers(info)
        except (RuntimeError, subprocess.CalledProcessError):
            run("git", "rebase", "--abort", cwd=tree, check=False)
            run("git", "reset", "--quiet", "--hard", head, cwd=tree)
            raise
        if after["build"] != before["build"]:
            info.update(ok=False, built=False, edited=True)
        elif info.get("head") == head:  # the same build, so passed checks still count
            info["head"] = run("git", "rev-parse", "HEAD", cwd=tree, capture=True)
        save_record(info)
        return {}


def add_me(info, before):
    tree, user = info["tree"], login(db())
    if user.lower() in [name.lower() for name in before["github"]]:
        raise RuntimeError("you maintain this package already")
    find = f"all: builtins.filter (h: (all.${{h}}.github or \"\") == {json.dumps(user)}) (builtins.attrNames all)"
    handles = json.loads(run("nix", "eval", "--json", *in_tree(tree), "lib.maintainers", "--apply", find, capture=True))
    if not handles:
        raise RuntimeError(
            f"no entry with github = \"{user}\" in maintainers/maintainer-list.nix. nixpkgs wants that first, "
            "in a commit of its own titled 'maintainers: add <handle>'. Add it in a terminal."
        )
    position, by_hand = before["position"], "Add yourself in the editor instead."
    path = pathlib.Path(position["file"]) if position else None
    if not path or not path.resolve().is_relative_to(pathlib.Path(tree).resolve()):
        raise RuntimeError(f"could not find this package's list of maintainers. {by_hand}")
    text = add_to_maintainers(path.read_text(), position["line"], handles[0])
    if text is None:
        raise RuntimeError(f"the maintainers in {path.relative_to(tree)} are not a plain list. {by_hand}")
    path.write_text(text)
    name = str(path.relative_to(tree))
    format_files(tree, [name])
    if user.lower() not in [n.lower() for n in maintainers(info)["github"]]:
        raise RuntimeError(f"editing the list of maintainers did not work. {by_hand}")
    run("git", "add", "--", name, cwd=tree)
    run("git", "commit", "--quiet", "-m", f"{info['attr']}: add {handles[0]} to maintainers", cwd=tree, capture=True)


def in_master(info):
    return run("git", "merge-base", "--is-ancestor", info["base"], "upstream/master", cwd=info["tree"], check=False)


def rebase(attr, _):
    """Move a branch onto the current master, unless it already starts there."""
    with JOB_LOCK:
        info = load_for_edit(attr)
        tree = info["tree"]
        if not info.get("branch"):
            raise RuntimeError("only for your own branches")
        if run("git", "status", "--porcelain", cwd=tree, capture=True):
            raise RuntimeError(f"uncommitted changes in {tree}; commit them first")
        run("git", "fetch", "--quiet", "upstream", "master", cwd=tree, capture=True)
        if in_master(info):
            return {"note": "It already starts from a commit in master, so there is nothing to rebase."}
        onto = run("git", "rev-parse", "upstream/master", cwd=tree, capture=True)
        try:
            run("git", "rebase", "--quiet", "--onto", onto, info["base"], cwd=tree, capture=True)
        except subprocess.CalledProcessError:
            run("git", "rebase", "--abort", cwd=tree, check=False)
            raise RuntimeError(
                "It does not apply to master, so nothing was changed. If it builds on another update, "
                "get that one merged first. Otherwise resolve the conflicts in a terminal."
            ) from None
        info.update(base=onto, ok=False, built=False, edited=True)
        save_record(info)
        return {"note": "Rebased. Test it again before you submit."}


def save_file(attr, data):
    """Write one file, format it, and fold it into one of the update's commits."""
    with JOB_LOCK:
        info, name, text = load_for_edit(attr), data.get("file"), data.get("text")
        before = read_file(info, name)
        if data.get("sha") != before["sha"]:
            raise RuntimeError("the file changed on disk since you opened it; copy your edit and open it again")
        if not isinstance(text, str) or not text.strip():
            raise RuntimeError("refusing to save an empty file")
        tree, text = info["tree"], text.replace("\r\n", "\n").rstrip("\n") + "\n"
        if text == before["text"]:
            return before  # nothing to save, so the passed checks still count
        existing = commits(info)
        into = data.get("into") or main_commit(existing)
        if into not in [c["id"] for c in existing]:
            raise RuntimeError("the commits changed since you opened them; copy your edit and open the update again")
        if into != existing[-1]["id"] and run("git", "status", "--porcelain", cwd=tree, capture=True):
            raise RuntimeError(f"uncommitted changes in {tree}; commit them first")
        path = pathlib.Path(tree, name)
        path.write_text(text)
        try:
            format_files(tree, [name])  # also catches syntax errors
        except subprocess.CalledProcessError as e:
            path.write_text(before["text"])
            raise RuntimeError(f"Not saved.\n{(e.stderr or '').strip()[-900:]}") from None
        if path.read_bytes().decode() == before["text"]:
            return before  # the formatter undid the edit
        run("git", "add", "--", name, cwd=tree)
        if into == existing[-1]["id"]:
            run("git", "commit", "--amend", "--no-edit", "--quiet", cwd=tree, capture=True)
        else:
            run("git", "commit", "--quiet", f"--fixup={into}", cwd=tree, capture=True)
            try:
                run("git", "-c", "sequence.editor=:", "rebase", "--quiet", "-i", "--autosquash", info["base"], cwd=tree, capture=True)
            except subprocess.CalledProcessError:
                run("git", "rebase", "--abort", cwd=tree, check=False)
                run("git", "reset", "--quiet", "--hard", existing[-1]["id"], cwd=tree)
                raise RuntimeError("Not saved: a later commit changes the same lines. Add the edit to that commit.") from None
        info.update(ok=False, built=False, edited=True)
        save_record(info)
        return read_file(info, name)


def pr_number(info):
    return info["pr_url"].rsplit("/", 1)[-1]


def pr_status(info):
    """The PR as it is on GitHub now, with the newest nixpkgs-review report and run."""
    user = login(db())
    pr = json.loads(run("gh", "pr", "view", info["pr_url"], "--json", "state,isDraft,headRefOid,comments", capture=True))
    report = None
    for c in pr["comments"]:
        # Read the report itself: the workflow run also counts as successful when packages failed to build.
        found = re.match(r"## :(\w+): `nixpkgs-review` result.*?^Commit: \[`([0-9a-f]{40})`", c["body"], re.S | re.M)
        if found and (c["author"] or {}).get("login") in (user, "nixpkgs-review-gha"):
            report = {"ok": found[1] == "white_check_mark", "current": found[2] == pr["headRefOid"], "url": c["url"]}
    runs = json.loads(run(
        "gh", "run", "list", "-R", f"{user}/nixpkgs-review-gha", "--workflow", "review.yml", "--limit", "30",
        "--json", "displayTitle,status,url", capture=True,
    ))
    mine = [r for r in runs if re.search(rf"#{pr_number(info)}\b", r["displayTitle"])]
    return {
        "state": pr["state"], "draft": pr["isDraft"], "head": pr["headRefOid"], "report": report,
        "running": next((r["url"] for r in mine if r["status"] != "completed"), None),
    }


def require_open(info):
    if not info.get("pr_url"):
        raise RuntimeError("not submitted yet")
    pr = pr_status(info)
    if pr["state"] != "OPEN":
        raise RuntimeError(f"the PR is {pr['state'].lower()}")
    return pr


def push(attr, data):
    """Replace the PR's commits with the tested ones from the worktree."""
    with JOB_LOCK:
        info = load_for_edit(attr)
        pr, tree = require_open(info), info["tree"]
        if not info["ok"] or changed_since_test(info):
            raise RuntimeError("test your changes before you push them")
        if data.get("head") != info["head"]:
            raise RuntimeError("the update changed since you opened it; review it again")
        if pr["head"] == info["head"]:
            raise RuntimeError("the PR has these commits already")
        if not run("git", "cat-file", "-e", pr["head"], cwd=tree, check=False):
            raise RuntimeError("someone else pushed to this PR. Get their commits in a terminal first; nothing was pushed")
        branch = f"refs/heads/{branch_name(info)}"
        run("git", "push", f"--force-with-lease={branch}:{pr['head']}", "origin", f"HEAD:{branch}", cwd=tree, capture=True)
        if review_active(attr):  # it is about the old commits
            old = load_review(attr)
            save_review(attr, {**old, "state": "outdated"})
            run("gh", "run", "cancel", old["run"], "-R", f"{login(db())}/nixpkgs-review-gha", check=False)
        return {"note": "Pushed. Run the review again to get a report for the new commits."}


def review(attr, _):
    with JOB_LOCK:
        info = load_for_edit(attr)
        if (pr := require_open(info))["running"] or review_active(attr):
            raise RuntimeError(f"a review of this PR is running already: {pr['running'] or load_review(attr)['url']}")
        start_review(info)
        return {"note": "Review started. nixbump comments on the PR when every platform is done."}


# Reviews run without posting. GitHub often has no macOS machine and cancels that job after 15 minutes, so
# nixbump starts it again until it gets one, and only then posts the report, once.


def load_review(key):
    path = REVIEWS / f"{key}.json"
    return json.loads(path.read_text()) if path.exists() else None


def save_review(key, state):
    # Not in the update's record, because a running check would overwrite it.
    REVIEWS.mkdir(parents=True, exist_ok=True)
    (REVIEWS / f"{key}.json").write_text(json.dumps(state, indent=2))


def review_active(key):
    return (load_review(key) or {}).get("state") in ("running", "waiting")


def start_review(info):
    out = run(*review_command(info), capture=True)
    found = re.search(r"https://\S+/actions/runs/(\d+)", out)
    if not found:
        raise RuntimeError("the review started, but gh did not say which run it is. A newer gh does")
    save_review(info.get("key", info["attr"]), {
        "run": found[1], "url": found[0], "pr": pr_number(info), "state": "running", "try": 1, "started": int(time.time()),
    })


def follow_review(key, state):
    repo = f"{login(db())}/nixpkgs-review-gha"
    api = f"repos/{repo}/actions/runs/{state['run']}"

    def get(path):
        return json.loads(run("gh", "api", path, capture=True))

    if time.time() - state["started"] > 86400:
        return save_review(key, {**state, "state": "stopped"})
    current = get(api)
    if current["status"] != "completed" or current["run_attempt"] < state["try"]:
        return
    jobs = get(f"{api}/jobs?filter=latest&per_page=100")["jobs"]
    if not any(j["name"] == "report" and j["conclusion"] == "success" for j in jobs):
        return save_review(key, {**state, "state": "stopped"})  # cancelled by hand, or broken
    # No runner: the job never started. A job that ran and failed is not started again.
    missing = [j for j in jobs if j["name"].startswith("review (") and j["conclusion"] == "cancelled" and not j["runner_name"]]
    if missing and state["try"] < REVIEW_TRIES:
        run("gh", "run", "rerun", "-R", repo, "--job", missing[0]["id"], capture=True)
        waiting_for = re.sub(r"review \((.*)\)", r"\1", missing[0]["name"])
        return save_review(key, {**state, "state": "waiting", "try": state["try"] + 1, "waiting_for": waiting_for})
    reports = [a for a in get(f"{api}/artifacts?per_page=100")["artifacts"] if a["name"] == "report.md"]
    report = run("gh", "api", f"repos/{repo}/actions/artifacts/{max(reports, key=lambda a: a['created_at'])['id']}/zip", capture=True)
    pr = json.loads(run("gh", "pr", "view", state["pr"], "-R", "NixOS/nixpkgs", "--json", "state,headRefOid", capture=True))
    if pr["state"] != "OPEN" or pr["headRefOid"] not in report:
        return save_review(key, {**state, "state": "outdated"})
    run("gh", "pr", "comment", state["pr"], "-R", "NixOS/nixpkgs", "--body-file", "-", capture=True, stdin=report)
    save_review(key, {**state, "state": "posted", "report": report})


def follow_reviews():
    for path in REVIEWS.glob("*.json"):
        key = path.stem
        try:
            if review_active(key):
                follow_review(key, load_review(key))
            state = load_review(key)
            if MAIL_TO and state["state"] in ("posted", "stopped") and not state.get("mailed"):
                mail_review(key, state)
                save_review(key, {**state, "mailed": True})
        except Exception:
            traceback.print_exc()  # GitHub or the mail server is unreachable or not ready; try again in a minute


def submit_from_dashboard(attr, data):
    with JOB_LOCK:  # also stops a double click from opening two PRs
        if (busy := running_job()) and busy["attr"] == attr:
            raise RuntimeError("wait for the running job")
        info = ready_to_submit(attr)
        if data.get("head") != info["head"]:
            raise RuntimeError("the update changed since you opened it; review it again")
        if str(data.get("confirm")).strip() != confirm_word(info):
            raise RuntimeError(f"type {confirm_word(info)} to confirm; nothing was sent")
        title, body = str(data.get("title") or "").strip(), str(data.get("body") or "").strip()
        if not title or "\n" in title or not body:
            raise RuntimeError("the pull request needs a one-line title and a description")
        if info.get("branch") and body.startswith("## Things done"):
            raise RuntimeError("say what the branch changes and why, in your own words")
        info["title"] = title
        return {"review_started": open_draft_pr(info, body)}


def tail(path, size=64_000):
    try:
        with open(path, "rb") as f:
            f.seek(max(os.path.getsize(path) - size, 0))
            text = f.read().decode(errors="replace")
    except FileNotFoundError:
        return ""
    return re.sub(r"\x1b\[[0-9;?]*[A-Za-z]", "", text).replace("\r\n", "\n").replace("\r", "\n")


def update_view(attr):
    """Everything the update dialog shows."""
    job = JOB if JOB and JOB["attr"] == attr else None
    busy = running_job()
    view = {
        "attr": attr, "log": tail(JOBS / f"{attr}.log"), "has_tree": tree_path(attr).exists(),
        "busy": busy["attr"] if busy and busy is not job else None,
        "job": job and {
            "cmd": job["cmd"], "started": job["started"], "cancelled": job["cancelled"], "code": job["proc"].poll(),
        },
    }
    if (job and job["proc"].poll() is None) or not record_path(attr).exists():
        return view
    info = view["record"] = load_record(attr)
    if info.get("pr_url"):
        view["review"] = load_review(attr)
        try:
            view["pr"] = pr_status(info)
        except subprocess.CalledProcessError as e:
            view["pr"] = {"error": describe(e)}
    if view["has_tree"]:
        if (head := view.get("pr", {}).get("head")) and head != run(
            "git", "rev-parse", "HEAD", cwd=info["tree"], capture=True
        ):
            view["unpushed"] = True
        view["changed"] = info["ok"] and changed_since_test(info)
        view["diff"] = run(
            "git", "log", "--reverse", "--stat", "-p", f"{info['base']}..HEAD", cwd=info["tree"], capture=True
        )[:300_000]
        view["files"] = editable(info)
        view["commits"] = commits(info)
        view["into"] = main_commit(view["commits"])
        row = db().execute("SELECT maintainers FROM row WHERE attr = ?", (info["attr"],)).fetchone()
        if f" {login(db()).lower()} " not in ((row and row[0]) or ""):
            view["maintain"] = bool(maintainer_commit(view["commits"]))
        view["branch"] = f"{login(db())}:{branch_name(info)}"
        view["confirm"] = confirm_word(info)
        if info.get("branch") and not info.get("pr_url") and not in_master(info):
            view["waits_for"] = run("git", "log", "-1", "--format=%s", info["base"], cwd=info["tree"], capture=True)
        if info["ok"] and not info.get("pr_url"):
            view["body"] = compose(info)
    return view


ACCESS_KEYS = {}
ACCESS_KEYS_READ = 0


def access_key(kid):
    """Cloudflare rotates its keys: read them again for an unknown one, at most once a minute."""
    global ACCESS_KEYS, ACCESS_KEYS_READ
    if kid not in ACCESS_KEYS and time.time() - ACCESS_KEYS_READ > 60:
        ACCESS_KEYS_READ = time.time()
        with fetch(f"https://{ACCESS_TEAM}/cdn-cgi/access/certs") as resp:
            ACCESS_KEYS = {k["kid"]: (unbase64(k["n"]), unbase64(k["e"])) for k in json.load(resp)["keys"]}
    n, e = ACCESS_KEYS[kid]
    return int.from_bytes(n, "big"), int.from_bytes(e, "big")


def unbase64(text):
    return base64.urlsafe_b64decode(text + "=" * (-len(text) % 4))


def access_email(token):
    """The email in a Cloudflare Access token, or None unless Cloudflare signed it for this application."""
    if not (ACCESS_TEAM and ACCESS_AUD and token):
        return None
    try:
        signed, _, signature = token.rpartition(".")
        header, claims = (json.loads(unbase64(part)) for part in signed.split("."))
        n, e = access_key(header["kid"])
        size = (n.bit_length() + 7) // 8
        # RS256: rebuild the only valid padded SHA-256 block and compare all of it
        digest = bytes.fromhex("3031300d060960864801650304020105000420") + hashlib.sha256(signed.encode()).digest()
        expected = b"\0\1" + b"\xff" * (size - len(digest) - 3) + b"\0" + digest
        signature = unbase64(signature)
        valid = (
            header["alg"] == "RS256"
            and len(signature) == size
            and pow(int.from_bytes(signature, "big"), e, n).to_bytes(size, "big") == expected
            and claims["iss"] == f"https://{ACCESS_TEAM}"
            and ACCESS_AUD in claims["aud"]
            and claims["exp"] > time.time()
        )
        return claims["email"].lower() if valid else None
    except (ValueError, KeyError, TypeError, AttributeError, OSError) as e:
        print(f"access token refused: {type(e).__name__}", file=sys.stderr, flush=True)
        return None


ACTIONS = {
    "/api/prepare": lambda attr, data: start_job("prepare", attr, data),
    "/api/check": lambda attr, data: start_job("check", attr, data),
    "/api/latest": check_latest,
    "/api/cancel": cancel_job,
    "/api/discard": discard,
    "/api/try": try_command,
    "/api/save": save_file,
    "/api/reword": reword,
    "/api/rebase": rebase,
    "/api/push": push,
    "/api/maintain": maintain,
    "/api/review": review,
    "/api/submit": submit_from_dashboard,
}


class Handler(BaseHTTPRequestHandler):
    def who(self):
        """'local', or the email that Cloudflare Access verified, or None for nobody."""
        port = self.server.server_port
        if self.headers.get("Host") in (f"127.0.0.1:{port}", f"localhost:{port}") and "Cf-Ray" not in self.headers:
            return "local"
        return access_email(self.headers.get("Cf-Access-Jwt-Assertion"))

    def reply(self, body, status=200, kind="application/json"):
        if kind == "application/json":
            body = json.dumps(body).encode()
        self.send_response(status)
        self.send_header("Content-Type", kind)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Content-Security-Policy", "frame-ancestors 'none'")
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        url = urllib.parse.urlsplit(self.path)
        params = dict(urllib.parse.parse_qsl(url.query))
        attr = params.get("attr", "")
        who = self.who()
        if not who:
            return self.reply({"error": "Cloudflare Access login could not be verified"}, 403)
        try:
            if url.path == "/":
                page = pathlib.Path(__file__).with_name("index.html").read_bytes()
                self.reply(page, kind="text/html; charset=utf-8")
            elif url.path == "/api/rows":
                me = {"who": who, "can_act": who == "local" or who in ACCESS_EMAILS}
                self.reply({**query_rows(db(), params), **me})
            elif url.path == "/api/log":
                self.reply(latest_log(db(), attr))
            elif url.path == "/api/update" and known(attr):
                self.reply(update_view(attr))
            elif url.path == "/api/preview" and known(attr):
                self.reply({"body": compose(load_record(attr), params.get("summary", "").strip(), "ran" in params)})
            elif url.path == "/api/file" and known(attr):
                self.reply(read_file(load_record(attr), params.get("file")))
            else:
                self.reply({"error": "Not found"}, 404)
        except Exception as e:
            traceback.print_exc()
            self.reply({"error": describe(e)}, 500)

    def do_POST(self):
        who, host = self.who(), self.headers.get("Host")
        if who != "local" and who not in ACCESS_EMAILS:
            return self.reply({"error": f"{who or 'This login'} may not run updates"}, 403)
        # Other websites must not be able to use your login: browsers always send the real Origin.
        if self.headers.get("Origin") != f"{'http' if who == 'local' else 'https'}://{host}":
            return self.reply({"error": "Request from another site refused"}, 403)
        length = int(self.headers.get("Content-Length") or 0)
        if self.headers.get("Content-Type") != "application/json" or not 0 < length <= 1_000_000:
            return self.reply({"error": "Expected a small JSON body"}, 400)
        try:
            data = json.loads(self.rfile.read(length))
            attr, action = data["attr"], ACTIONS.get(self.path)
            if not action or not known(attr):
                return self.reply({"error": "Not found"}, 404)
            print(f"{who}: {self.path} {attr}", file=sys.stderr, flush=True)
            self.reply(action(attr, data) or {})
        except (RuntimeError, subprocess.CalledProcessError) as e:
            self.reply({"error": describe(e)}, 409)
        except Exception as e:
            traceback.print_exc()
            self.reply({"error": type(e).__name__}, 500)

    def log_message(self, *_):
        pass


def known(attr):
    if attr.startswith(BRANCH):
        return bool(ATTR_RE.fullmatch(attr)) and record_path(attr).exists()
    found = db().execute("SELECT 1 FROM row WHERE attr = ?", (attr,)).fetchone()
    return bool(found and ATTR_RE.fullmatch(attr))


def serve(port):
    def keep_fresh():
        while True:
            age = time.time() - int(get_meta(db(), "updated") or 0)
            if age >= REFRESH_EVERY:
                try:
                    refresh()
                except Exception:
                    traceback.print_exc()  # keep serving the old data, try again in 5 minutes
                    time.sleep(300)
                    continue
                age = 0
            time.sleep(REFRESH_EVERY - age)

    def watch_reviews():
        for minute in itertools.count():
            follow_reviews()
            if minute % 5 == 0:
                try:
                    mail_comments(db())
                except Exception:
                    traceback.print_exc()
            time.sleep(60)

    server = ThreadingHTTPServer(("127.0.0.1", port), Handler)
    threading.Thread(target=watch_reviews, daemon=True).start()
    threading.Thread(target=keep_fresh, daemon=True).start()
    print(f"dashboard: http://127.0.0.1:{port}", flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass


# ------------------------------------------------------------ update workflow


def run(*cmd, cwd=None, capture=False, check=True, stdin=None):
    shown = [c if "\n" not in c else c.splitlines()[0] + " ..." for c in map(str, cmd)]
    print("$", shlex.join(shown), file=sys.stderr, flush=True)
    pipe = subprocess.PIPE if capture else None
    p = subprocess.run(list(map(str, cmd)), cwd=cwd, stdout=pipe, stderr=pipe, text=True, input=stdin)
    if capture:
        print(p.stderr, end="", file=sys.stderr, flush=True)
    if check:
        p.check_returncode()
    return p.stdout.strip() if capture else p.returncode == 0


def describe(e):
    if isinstance(e, subprocess.CalledProcessError):
        return f"`{shlex.join(map(str, e.cmd[:6]))} ...` failed" + (f": {e.stderr.strip()[-500:]}" if e.stderr else "")
    return str(e) if isinstance(e, RuntimeError) else type(e).__name__


def record_path(attr):
    return PREPARED / f"{attr}.json"


def tree_path(attr):
    if attr.startswith(BRANCH):
        return pathlib.Path(load_record(attr)["tree"])
    return WORKTREES / f"nixbump-{attr}"


def load_record(attr):
    path = record_path(attr)
    if not path.exists():
        raise RuntimeError(f"{attr} is not in nixbump. Run: nixbump.py prepare {attr}")
    return json.loads(path.read_text())


def save_record(info):
    PREPARED.mkdir(parents=True, exist_ok=True)
    record_path(info.get("key", info["attr"])).write_text(json.dumps(info, indent=2))


PKG_INFO = """p: {
  version = p.version;
  changelog = p.meta.changelog or null;
  updateScript = p ? updateScript;
  mainProgram = p.meta.mainProgram or null;
  systems = builtins.filter
    (s: let all = p.meta.platforms or [ s ]; in
      (builtins.elem s all || builtins.any (x: !builtins.isString x) all)
      && !builtins.elem s (p.meta.badPlatforms or [ ]))
    [ "x86_64-linux" "aarch64-linux" "x86_64-darwin" "aarch64-darwin" ];
  tests = builtins.filter
    (n: (builtins.tryEval ((p.tests.${n}.type or null) == "derivation")).value)
    (builtins.attrNames (p.tests or { }));
}"""

# testers.testVersion runs inside the Nix sandbox, so a freshly released (and possibly
# malicious) binary gets no network, no $HOME and no GitHub token.
SMOKE = """{ tree, attr, command }:
let
  pkgs = import (/. + tree) { config.allowUnfree = true; };
  package = pkgs.lib.getAttrFromPath (pkgs.lib.splitString "." attr) pkgs;
  certs = "${pkgs.cacert}/etc/ssl/certs/ca-bundle.crt"; # some programs do not start without it
in
pkgs.testers.testVersion {
  inherit package;
  command = "env HOME=$TMPDIR SSL_CERT_FILE=${certs} NIX_SSL_CERT_FILE=${certs} ${command}";
}"""


def restricted(tree):
    """Like on Hydra, package code cannot read your files or the network while Nix evaluates it."""
    return ["--option", "restrict-eval", "true", "-I", str(tree)]


def in_tree(tree):
    return [*restricted(tree), "--arg", "config", "{ allowUnfree = true; }", "-f", str(tree)]


def package_info(tree, attr):
    return json.loads(run("nix", "eval", "--json", *in_tree(tree), attr, "--apply", PKG_INFO, capture=True))


def format_files(tree, names):
    for name in names:
        if name.endswith(".nix"):  # clearer syntax errors than the formatter's
            run("nix-instantiate", "--parse", name, cwd=tree, capture=True)
    run("nix-shell", "--run", f"treefmt {shlex.join(names)}", cwd=tree, capture=True)


def open_prs(attr):
    out = run(
        "gh", "pr", "list", "-R", "NixOS/nixpkgs", "--state", "open", "--limit", "50",
        "--search", f"in:title {attr}", "--json", "title,url,baseRefName", capture=True,
    )
    return [
        p["url"] for p in json.loads(out)
        if attr in pr_attrs(p["title"]) and not p["baseRefName"].startswith("release-")
    ]


def prepare(attr, version_cmd=None, smoke=True):
    if not ATTR_RE.fullmatch(attr) or attr.startswith(BRANCH):
        raise RuntimeError(f"unsupported attribute name {attr!r}")
    if existing := open_prs(attr):
        raise RuntimeError(f"open PR already exists: {existing[0]}")
    tree = tree_path(attr)
    if tree.exists():
        raise RuntimeError(
            f"{tree} exists. Fix it and run `check {attr}`, or drop it with: "
            f"git -C {NIXPKGS} worktree remove --force {tree}"
        )
    run("git", "fetch", "--quiet", "upstream", "master", cwd=NIXPKGS)
    WORKTREES.mkdir(parents=True, exist_ok=True)
    run("git", "worktree", "add", "--quiet", "--detach", tree, "FETCH_HEAD", cwd=NIXPKGS)
    try:
        bump(attr, tree)
    except BaseException:  # nothing committed yet, so nothing worth keeping
        run("git", "worktree", "remove", "--force", tree, cwd=NIXPKGS)
        raise
    check(attr, version_cmd, smoke)


def bump(attr, tree):
    """Update the version and hashes in the worktree, commit, and record what changed."""
    base = run("git", "rev-parse", "HEAD", cwd=tree, capture=True)
    old = package_info(tree, attr)

    attempts = [["--use-update-script"] if old["updateScript"] else []]
    known = db().execute("SELECT newest FROM row WHERE attr = ?", (attr,)).fetchone()
    if known and known[0] and newer(known[0], old["version"]):  # the updater can miss a release that GitHub or Repology list
        attempts.append(["--version", "branch" if latest.SNAPSHOT.fullmatch(known[0]) else known[0]])
    for extra in attempts:
        with tempfile.NamedTemporaryFile("r") as msg:
            run("nix", "run", "nixpkgs#nix-update", "--", attr, "--write-commit-message", msg.name, *extra, cwd=tree)
            diff_url = next((l[6:].strip() for l in msg.read().splitlines() if l.startswith("Diff: ")), None)
        new = package_info(tree, attr)
        if newer(new["version"], old["version"]):
            break
    else:
        raise RuntimeError(f"master already has {old['version']}, and nix-update found nothing newer")

    run("git", "add", "--all", cwd=tree)
    files = run("git", "diff", "--cached", "--name-only", "--diff-filter=d", cwd=tree, capture=True).splitlines()
    format_files(tree, files)
    changelog = new["changelog"]
    if isinstance(changelog, list):
        changelog = changelog[0] if changelog else None
    title = f"{attr}: {old['version']} -> {new['version']}"
    links = [f"Diff: {diff_url}"] * bool(diff_url) + [f"Changelog: {changelog}"] * bool(changelog)
    run("git", "commit", "--quiet", "--all", "-m", "\n\n".join([title, *links]), cwd=tree)
    save_record({
        "attr": attr, "old": old["version"], "new": new["version"], "title": title, "tree": str(tree),
        "base": base, "changelog": changelog, "diff_url": diff_url, "ok": False,
    })


def add(worktree):
    """Track a worktree with a branch of yours. The package comes from its first commit title."""
    tree = pathlib.Path(worktree).resolve()
    branch = run("git", "branch", "--show-current", cwd=tree, capture=True)
    if not branch:
        raise RuntimeError(f"{tree} has no branch checked out")
    run("git", "fetch", "--quiet", "upstream", "master", cwd=tree)
    base = run("git", "merge-base", "HEAD", "upstream/master", cwd=tree, capture=True)
    # Commits of an update that is still in nixbump belong to that update, not to this branch.
    # Compare contents, because rewording the update gives it another commit id.
    log = run("git", "log", "--reverse", "--format=%T %H", f"{base}..HEAD~1", cwd=tree, capture=True)
    contents = dict(line.split() for line in log.splitlines())
    for path in PREPARED.glob("*.json"):
        if head := json.loads(path.read_text()).get("head"):
            base = contents.get(run("git", "rev-parse", f"{head}^{{tree}}", cwd=tree, capture=True), base)
    subjects = run("git", "log", "--reverse", "--format=%s", f"{base}..HEAD", cwd=tree, capture=True).splitlines()
    if not subjects:
        raise RuntimeError(f"{branch} has no commits of its own")
    attr = subjects[0].partition(":")[0]
    if not ATTR_RE.fullmatch(attr):
        raise RuntimeError(f"the first commit title must start with a package name, like 'hello: fix build': {subjects[0]}")
    key = BRANCH + re.sub(r"[^A-Za-z0-9_.\-]", "-", branch)
    if record_path(key).exists():
        raise RuntimeError(f"{branch} is in nixbump already")
    version = package_info(tree, attr)["version"]
    save_record({
        "key": key, "branch": branch, "attr": attr, "old": version, "new": version, "title": subjects[0],
        "tree": str(tree), "base": base, "changelog": None, "diff_url": None, "ok": False, "edited": True,
    })
    print(f"added {branch} with {len(subjects)} commits. Open the dashboard, or run: nixbump.py check {key}")


def check(key, version_cmd=None, smoke=True):
    """Build and test exactly what is committed in the worktree, and record the result."""
    info = load_record(key)
    tree, attr = info["tree"], info["attr"]
    info.update(ok=False, built=False, edited=False, tests=[], smoke=None)
    save_record(info)
    if run("git", "status", "--porcelain", cwd=tree, capture=True):
        raise RuntimeError(f"uncommitted changes in {tree}; commit them first")
    head = run("git", "rev-parse", "HEAD", cwd=tree, capture=True)
    pkg = package_info(tree, attr)
    fix = f"Fix it in {tree}, commit, then run: nixbump.py check {key}"
    if not run("nix", "build", "-L", "--no-link", *in_tree(tree), attr, check=False):
        raise RuntimeError(f"build failed. {fix}")
    info.update(built=True, main_program=pkg["mainProgram"], systems=pkg["systems"])
    save_record(info)
    tests = [f"{attr}.tests.{t}" for t in pkg["tests"]]
    if tests and not run("nix", "build", "-L", "--no-link", *in_tree(tree), *tests, check=False):
        raise RuntimeError(f"passthru.tests failed. {fix}")
    if not version_cmd and pkg["mainProgram"]:
        version_cmd = f"{pkg['mainProgram']} --version"
    if smoke and version_cmd:
        if not run(
            "nix", "build", "-L", "--no-link", *restricted(tree), "--impure", "--expr", SMOKE, "--argstr", "tree", tree,
            "--argstr", "attr", attr, "--argstr", "command", version_cmd, check=False,
        ):
            raise RuntimeError(
                f"smoke test `{version_cmd}` failed or did not print {pkg['version']}. "
                f"{fix} (--version-cmd CMD or --no-smoke if the test itself is wrong)"
            )
        info["smoke"] = version_cmd
    if pkg["version"] != info["new"] and not info.get("branch"):
        info["title"] = f"{attr}: {info['old']} -> {pkg['version']}"
    info.update(ok=True, head=head, new=pkg["version"], tests=pkg["tests"])
    save_record(info)
    print(f"\n{info['title']}: checks passed. Review and submit: nixbump.py submit {key}")


def pr_body(template, info, system, summary="", ran_by_hand=False):
    links = [f"- Changelog: {info['changelog']}"] * bool(info["changelog"])
    links += [f"- Upstream diff: {info['diff_url']}"] * bool(info["diff_url"])
    intro = "\n\n".join(filter(None, [summary, "\n".join(links)]))
    body = re.sub(r"^\s*<!--.*?-->", lambda _: intro, template, count=1, flags=re.S)
    if intro not in body:
        body = f"{intro}\n\n{template}"
    tick = ["Fits [CONTRIBUTING.md]", "Follows the [automation/AI policy]", system]
    tick += ["[Package tests]"] * bool(info["tests"]) + ["Basic functionality of all binary files"] * ran_by_hand
    for text in tick:
        body = body.replace(f"- [ ] {text}", f"- [x] {text}")
    return body.lstrip()


def compose(info, summary="", ran_by_hand=False):
    system = f"{platform.machine()}-{platform.system().lower()}"
    template = pathlib.Path(info["tree"], ".github/PULL_REQUEST_TEMPLATE.md").read_text()
    return pr_body(template, info, system, summary, ran_by_hand)


def branch_name(info):
    return info.get("branch") or f"{info['attr']}-{info['new']}"


def confirm_word(info):
    return info.get("branch") or info["new"]


def changed_since_test(info):
    dirty = run("git", "status", "--porcelain", cwd=info["tree"], capture=True)
    return bool(dirty) or run("git", "rev-parse", "HEAD", cwd=info["tree"], capture=True) != info["head"]


def ready_to_submit(attr):
    info = load_record(attr)
    if info.get("pr_url"):
        raise RuntimeError(f"already submitted: {info['pr_url']}")
    if not info["ok"]:
        raise RuntimeError(f"checks have not passed. Run: nixbump.py check {attr}")
    if changed_since_test(info):
        raise RuntimeError(f"worktree changed after testing. Commit, then run: nixbump.py check {attr}")
    if info.get("branch"):
        run("git", "fetch", "--quiet", "upstream", "master", cwd=info["tree"], capture=True)
        if not in_master(info):
            raise RuntimeError("it builds on a commit that is not in master yet; get that merged first, then rebase")
    elif existing := open_prs(attr):
        raise RuntimeError(f"open PR already exists: {existing[0]}")
    return info


def review_command(info):
    # on-success=nothing: marking ready, approving and merging stay manual, as the policy requires
    command = [
        "gh", "workflow", "run", "review.yml", "-R", f"{login(db())}/nixpkgs-review-gha",
        "-f", f"pr={pr_number(info)}", "-f", "on-success=nothing", "-f", "post-result=false",
    ]
    # Platforms the package does not support would only wait for a machine and spoil the report.
    systems = info.get("systems") or package_info(info["tree"], info["attr"])["systems"]
    for system, off in (("x86_64-linux", "false"), ("aarch64-linux", "false"), ("x86_64-darwin", "no"), ("aarch64-darwin", "no")):
        if system not in systems:
            command += ["-f", f"{system}={off}"]
    return command


def open_draft_pr(info, body):
    """Push, open the PR and start the review. Only call this after a person confirmed."""
    # ponytail: always targets master. If CI labels it a mass rebuild, retarget to staging by hand.
    user, tree = login(db()), info["tree"]
    run("git", "push", "origin", f"HEAD:refs/heads/{branch_name(info)}", cwd=tree, capture=True)
    url = run(
        "gh", "pr", "create", "--draft", "-R", "NixOS/nixpkgs", "--base", "master",
        "--head", f"{user}:{branch_name(info)}", "--title", info["title"], "--body", body, cwd=tree, capture=True,
    ).splitlines()[-1]
    info.update(pr_url=url, review_url=f"https://github.com/{user}/nixpkgs-review-gha/actions")
    save_record(info)
    try:
        start_review(info)
        return True
    except (RuntimeError, subprocess.CalledProcessError) as e:
        print(describe(e), file=sys.stderr)
        return False


def submit(attr):
    if not (sys.stdin.isatty() and sys.stdout.isatty()):
        die("submit needs a person at a terminal: nixpkgs policy requires manual review")
    info = ready_to_submit(attr)
    tree = info["tree"]
    run("git", "--paginate", "log", "--reverse", "--stat", "-p", f"{info['base']}..HEAD", cwd=tree)
    print(f"\nChangelog:     {info['changelog'] or 'none in meta.changelog, look for it upstream'}")
    print(f"Upstream diff: {info['diff_url'] or 'not available'}")
    print(f"Try it:        nix shell -f {tree} {info['attr']}\n")
    ran = input("Did you run it yourself and check that its binaries basically work? [y/N] ").strip().lower() == "y"
    summary = input("Summary in your own words (optional, no LLM text): ").strip()
    body = compose(info, summary, ran)
    user = login(db())
    print(f"\n--- {info['title']}\n{body}\n---")
    print(f"This pushes to {user}/nixpkgs and opens a public draft PR as {user}.")
    print("If an LLM helped you fix anything, stop and add an `Assisted-by: TOOL (MODEL VERSION)` commit trailer.")
    print("By confirming you say that you read the diff and changelog, and can answer for this change.")
    if input(f"Type {confirm_word(info)} to confirm: ").strip() != confirm_word(info):
        die("not confirmed, nothing was sent")

    started = open_draft_pr(info, body)
    print(f"\nDraft PR: {info['pr_url']}")
    if started:
        print(f"Review:   {info['review_url']}. The dashboard posts the report, so keep `nixbump.py serve` running.")
    else:
        print(f"Review did not start. Enable the workflow at {info['review_url']}, then run: {shlex.join(review_command(info))}")
    print("After you read the results, mark the PR ready on GitHub.")


def prepare_many(attrs, version_cmd, smoke):
    if not attrs:
        conn = db()
        attrs = [r[0] for r in conn.execute(
            # one attribute per definition: semgrep, not also python3Packages.semgrep
            """SELECT attr, min(length(attr)) FROM row WHERE newest IS NOT NULL
               AND state IN ('failed', 'missed', 'waiting', 'skipped') AND instr(maintainers, ?)
               GROUP BY file ORDER BY attr""", (f" {login(conn).lower()} ",))]
        print("outdated, yours, no open PR:", ", ".join(attrs) or "none", flush=True)
    failed = {}
    for attr in attrs:
        try:
            prepare(attr, version_cmd, smoke)
        except (RuntimeError, subprocess.CalledProcessError) as e:
            failed[attr] = e
            print(f"\n{attr}: {describe(e)}", file=sys.stderr)
    if failed:
        die(f"{len(failed)} of {len(attrs)} not ready: {', '.join(failed)}")


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = parser.add_subparsers(dest="cmd", required=True)
    sub.add_parser("serve").add_argument("--port", type=int, default=8377)
    sub.add_parser("refresh").add_argument("--minutes", type=int, default=5, help="how long to ask upstream sites (default: 5)")
    for name, nargs in (("prepare", "*"), ("check", 1)):
        p = sub.add_parser(name)
        p.add_argument("attr", nargs=nargs)
        p.add_argument("--version-cmd", help="command that prints the version (default: MAINPROGRAM --version)")
        p.add_argument("--no-smoke", action="store_true", help="skip the version check; the PR will not claim it")
    sub.add_parser("submit").add_argument("attr")
    sub.add_parser("add").add_argument("worktree")
    sub.add_parser("mail")
    args = parser.parse_args()
    os.environ.setdefault("NIXPKGS_ALLOW_UNFREE", "1")  # you chose the package; for nix-update
    if args.cmd == "serve":
        serve(args.port)
    elif args.cmd == "refresh":
        refresh(seconds=args.minutes * 60)
    elif args.cmd == "prepare":
        prepare_many(args.attr, args.version_cmd, not args.no_smoke)
    try:
        if args.cmd == "check":
            check(args.attr[0], args.version_cmd, not args.no_smoke)
        elif args.cmd == "submit":
            submit(args.attr)
        elif args.cmd == "add":
            add(args.worktree)
        elif args.cmd == "mail":
            send_mail("nixbump can send you email", f"You will hear about new versions of packages you maintain.\n\n{DASHBOARD}")
            print(f"sent to {MAIL_TO}")
    except (RuntimeError, subprocess.CalledProcessError) as e:
        die(describe(e))


if __name__ == "__main__":
    main()
