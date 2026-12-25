#!/usr/bin/env python3
"""Track outdated nixpkgs packages and r-ryantm, and prepare update PRs. No LLM.

  nixbump.py serve                 dashboard on http://127.0.0.1:8377
  nixbump.py refresh               update the local cache once
  nixbump.py prepare [ATTR...]     bump, build and test in a worktree; submits nothing
                                   (default: every outdated package you maintain)
  nixbump.py check ATTR            re-test a worktree after you fixed it by hand
  nixbump.py submit ATTR           show you the diff, ask, open a draft PR, start nixpkgs-review-gha

`submit` needs a person at a terminal on purpose. The nixpkgs automation policy
forbids automated contributions without manual review:
https://github.com/NixOS/nixpkgs/blob/master/CONTRIBUTING.md#automationai-policy

Needs: git, gh (logged in), nix, brotli.
Environment: NIXBUMP_NIXPKGS (clone with `origin` = your fork, `upstream` = NixOS),
NIXBUMP_WORKTREES, NIXBUMP_CACHE.
"""

import argparse
import datetime as dt
import itertools
import json
import os
import pathlib
import platform
import re
import shlex
import shutil
import sqlite3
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
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

HOME = pathlib.Path.home()
NIXPKGS = pathlib.Path(os.environ.get("NIXBUMP_NIXPKGS", HOME / "nixpkgs/nixpkgs"))
WORKTREES = pathlib.Path(os.environ.get("NIXBUMP_WORKTREES", HOME / "prs/worktrees"))
CACHE = pathlib.Path(os.environ.get("NIXBUMP_CACHE", HOME / ".cache/nixbump"))
PREPARED = CACHE / "prepared"

REPO = "https://github.com/caverav/nixbump"
LOGS = "https://nixpkgs-update-logs.nixos.org"
PACKAGES = "https://channels.nixos.org/nixos-unstable/packages.json.br"
REFRESH_EVERY = 3600
LOG_DAYS = 14  # one r-ryantm cycle is about 11.5 days
ATTR_RE = re.compile(r"[A-Za-z0-9_+.\-]+")

SCHEMA = """
CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT);
CREATE TABLE IF NOT EXISTS pkg (attr TEXT PRIMARY KEY, pname TEXT, version TEXT, maintainers TEXT,
  description TEXT, homepage TEXT, changelog TEXT, file TEXT);
CREATE TABLE IF NOT EXISTS pr (number INTEGER PRIMARY KEY, title TEXT, author TEXT, draft INTEGER);
CREATE TABLE IF NOT EXISTS run (attr TEXT PRIMARY KEY, day TEXT, new TEXT, outcome TEXT, reason TEXT);
CREATE TABLE IF NOT EXISTS seen (file TEXT PRIMARY KEY);
CREATE TABLE IF NOT EXISTS row (attr TEXT PRIMARY KEY, version TEXT, maintainers TEXT, description TEXT,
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


def version_key(version):
    """Sort key with the same order as Nix's builtins.compareVersions."""
    special = {"pre": (0, 0), "": (1, 0)}
    return [
        # Nix parses numbers as 32-bit ints; longer ones compare as text
        special.get(c) or ((3, int(c)) if c[0] in "0123456789" and int(c) < 2**31 else (2, c))
        for c in re.findall(r"[0-9]+|[^0-9.\-]+", version)
    ]


def newer(a, b):
    """True if version a is newer than version b."""
    pairs = itertools.zip_longest(version_key(a), version_key(b), fillvalue=(1, 0))
    return next((x > y for x, y in pairs if x != y), False)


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


def decide_state(version, newest, run, pr, is_running, tracked):
    """Return (state, reason). `run` is (new version, outcome, reason) or None."""
    if pr:
        return "pr", ""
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
    for attr in order.keys() - packages.keys():  # queued by the bot, but not in the channel index
        packages[attr] = {"attr": attr, "version": ""}
    tracked = {(p.get("file"), p.get("pname")): a for a, p in packages.items() if a in log or a in order}

    rows = []
    for attr, p in packages.items():
        version = p["version"]
        newest, url = candidates.get(attr, (None, None))
        if not newest or not newer(newest, version):
            newest = url = None
        pr = prs.get(attr)
        is_tracked = attr in log or attr in order
        state, reason = decide_state(version, newest, runs.get(attr), pr, attr in running, is_tracked)
        twin = tracked.get((p.get("file"), p.get("pname"))) if p.get("file") else None
        if state == "untracked" and twin:
            reason = f"Same package as {twin}"
        pos, eta = order.get(attr, (None, None))
        rows.append((
            attr, version, p.get("maintainers"), p.get("description"), p.get("homepage"), p.get("changelog"),
            p.get("file"), newest, url, state, reason, (runs.get(attr) or [None])[0],
            log[attr][0] if attr in log else None, eta, pos,
            *((pr["number"], pr["title"], pr["author"], pr["draft"]) if pr else (None,) * 4),
        ))
    with conn:
        conn.execute("DELETE FROM row")
        conn.executemany(f"INSERT INTO row VALUES ({','.join('?' * 19)})", rows)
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


def refresh():
    conn = db()
    login(conn)
    steps = (("package index", refresh_packages), ("r-ryantm results", refresh_worker_logs), ("open PRs", refresh_prs))
    for name, step in steps:
        t = time.time()
        print(f"refresh: {name}...", end=" ", flush=True)
        step(conn)
        print(f"{time.time() - t:.0f}s", flush=True)
    with tempfile.TemporaryDirectory() as tmp:
        path = pathlib.Path(tmp) / "state.db"
        path.write_bytes(fetch(f"{LOGS}/~supervisor/state.db").read())
        rebuild(conn, path)
    print("refresh: done", flush=True)


# ----------------------------------------------------------------- dashboard

SORTS = {"attr": "attr COLLATE NOCASE", "last_run": "last_run", "eta": "eta", "state": "state", "pr": "pr"}


def prepared():
    out = {}
    for path in PREPARED.glob("*.json"):
        info = json.loads(path.read_text())
        out[info["attr"]] = {k: info.get(k) for k in ("new", "ok", "pr_url")}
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
        where.append("newest IS NOT NULL")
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
        "counts": counts, "rows": [{**dict(r), "prepared": ready.get(r["attr"])} for r in rows],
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


class Handler(BaseHTTPRequestHandler):
    def do_GET(self):
        url = urllib.parse.urlsplit(self.path)
        params = dict(urllib.parse.parse_qsl(url.query))
        kind = "application/json"
        try:
            if url.path == "/":
                kind = "text/html; charset=utf-8"
                body = pathlib.Path(__file__).with_name("index.html").read_bytes()
            elif url.path == "/api/rows":
                body = json.dumps(query_rows(db(), params)).encode()
            elif url.path == "/api/log":
                body = json.dumps(latest_log(db(), params.get("attr", ""))).encode()
            else:
                return self.send_error(404)
        except Exception as e:
            traceback.print_exc()
            return self.send_error(500, type(e).__name__)
        self.send_response(200)
        self.send_header("Content-Type", kind)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *_):
        pass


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

    server = ThreadingHTTPServer(("127.0.0.1", port), Handler)
    threading.Thread(target=keep_fresh, daemon=True).start()
    print(f"dashboard: http://127.0.0.1:{port}", flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass


# ------------------------------------------------------------ update workflow


def run(*cmd, cwd=None, capture=False, check=True):
    shown = [c if "\n" not in c else c.splitlines()[0] + " ..." for c in map(str, cmd)]
    print("$", shlex.join(shown), file=sys.stderr, flush=True)
    out = subprocess.PIPE if capture else None
    p = subprocess.run(list(map(str, cmd)), cwd=cwd, stdout=out, text=True, check=check)
    return p.stdout.strip() if capture else p.returncode == 0


def record_path(attr):
    return PREPARED / f"{attr}.json"


def load_record(attr):
    path = record_path(attr)
    if not path.exists():
        die(f"{attr} is not prepared. Run: nixbump.py prepare {attr}")
    return json.loads(path.read_text())


def save_record(info):
    PREPARED.mkdir(parents=True, exist_ok=True)
    record_path(info["attr"]).write_text(json.dumps(info, indent=2))


PKG_INFO = """p: {
  version = p.version;
  changelog = p.meta.changelog or null;
  updateScript = p ? updateScript;
  mainProgram = p.meta.mainProgram or null;
  tests = builtins.filter
    (n: (builtins.tryEval ((p.tests.${n}.type or null) == "derivation")).value)
    (builtins.attrNames (p.tests or { }));
}"""

# testers.testVersion runs inside the Nix sandbox, so a freshly released (and possibly
# malicious) binary gets no network, no $HOME and no GitHub token.
SMOKE = """{ tree, attr, command }:
let
  pkgs = import (/. + tree) { };
  package = pkgs.lib.getAttrFromPath (pkgs.lib.splitString "." attr) pkgs;
in
pkgs.testers.testVersion { inherit package command; }"""


def package_info(tree, attr):
    return json.loads(run("nix", "eval", "--json", "-f", tree, attr, "--apply", PKG_INFO, capture=True))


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
    if not ATTR_RE.fullmatch(attr):
        raise RuntimeError(f"unsupported attribute name {attr!r}")
    if existing := open_prs(attr):
        raise RuntimeError(f"open PR already exists: {existing[0]}")
    tree = WORKTREES / f"nixbump-{attr}"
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
    if known and known[0]:  # the updater can miss a release that GitHub or Repology list
        attempts.append(["--version", known[0]])
    for extra in attempts:
        with tempfile.NamedTemporaryFile("r") as msg:
            run("nix", "run", "nixpkgs#nix-update", "--", attr, "--write-commit-message", msg.name, *extra, cwd=tree)
            diff_url = next((l[6:].strip() for l in msg.read().splitlines() if l.startswith("Diff: ")), None)
        new = package_info(tree, attr)
        if newer(new["version"], old["version"]):
            break
    else:
        raise RuntimeError(f"nix-update found nothing newer than {old['version']}")

    run("git", "add", "--all", cwd=tree)
    files = run("git", "diff", "--cached", "--name-only", "--diff-filter=d", cwd=tree, capture=True).splitlines()
    run("nix-shell", "--run", f"treefmt {shlex.join(files)}", cwd=tree)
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


def check(attr, version_cmd=None, smoke=True):
    """Build and test exactly what is committed in the worktree, and record the result."""
    info = load_record(attr)
    tree = info["tree"]
    info.update(ok=False, tests=[], smoke=None)
    save_record(info)
    if run("git", "status", "--porcelain", cwd=tree, capture=True):
        raise RuntimeError(f"uncommitted changes in {tree}; commit them first")
    head = run("git", "rev-parse", "HEAD", cwd=tree, capture=True)
    pkg = package_info(tree, attr)
    fix = f"Fix it in {tree}, commit, then run: nixbump.py check {attr}"
    if not run("nix", "build", "-L", "--no-link", "-f", tree, attr, check=False):
        raise RuntimeError(f"build failed. {fix}")
    tests = [f"{attr}.tests.{t}" for t in pkg["tests"]]
    if tests and not run("nix", "build", "-L", "--no-link", "-f", tree, *tests, check=False):
        raise RuntimeError(f"passthru.tests failed. {fix}")
    if not version_cmd and pkg["mainProgram"]:
        version_cmd = f"{pkg['mainProgram']} --version"
    if smoke and version_cmd:
        if not run(
            "nix", "build", "-L", "--no-link", "--impure", "--expr", SMOKE, "--argstr", "tree", tree,
            "--argstr", "attr", attr, "--argstr", "command", f"env HOME=$TMPDIR {version_cmd}", check=False,
        ):
            raise RuntimeError(
                f"smoke test `{version_cmd}` failed or did not print {pkg['version']}. "
                f"{fix} (--version-cmd CMD or --no-smoke if the test itself is wrong)"
            )
        info["smoke"] = version_cmd
    info.update(ok=True, head=head, new=pkg["version"], tests=pkg["tests"])
    info["title"] = f"{attr}: {info['old']} -> {info['new']}"
    save_record(info)
    print(f"\n{attr} {info['old']} -> {info['new']} is ready. Review and submit: nixbump.py submit {attr}")


def pr_body(template, info, system, summary="", ran_by_hand=False):
    links = [f"- Changelog: {info['changelog']}"] * bool(info["changelog"])
    links += [f"- Upstream diff: {info['diff_url']}"] * bool(info["diff_url"])
    did = ["built the package"]
    if info["tests"]:
        did.append("built `passthru.tests`")
    if info["smoke"]:
        did.append(f"checked with `testers.testVersion` that `{info['smoke']}` reports {info['new']}")
    intro = "\n\n".join(filter(None, [
        summary,
        "\n".join(links),
        f"Automation disclosure: [nixbump]({REPO}), a script without LLM, ran `nix-update` or the package's update script, then "
        + " and ".join(did) + f" on {system}. I reviewed the diff before opening this PR.",
    ]))
    body = re.sub(r"^\s*<!--.*?-->", lambda _: intro, template, count=1, flags=re.S)
    if intro not in body:
        body = f"{intro}\n\n{template}"
    tick = ["Fits [CONTRIBUTING.md]", "Follows the [automation/AI policy]", system]
    tick += ["[Package tests]"] * bool(info["tests"]) + ["Basic functionality of all binary files"] * ran_by_hand
    for text in tick:
        body = body.replace(f"- [ ] {text}", f"- [x] {text}")
    return body


def submit(attr):
    if not (sys.stdin.isatty() and sys.stdout.isatty()):
        die("submit needs a person at a terminal: nixpkgs policy requires manual review")
    info = load_record(attr)
    tree = info["tree"]
    if info.get("pr_url"):
        die(f"already submitted: {info['pr_url']}")
    if not info["ok"]:
        die(f"checks have not passed. Run: nixbump.py check {attr}")
    dirty = run("git", "status", "--porcelain", cwd=tree, capture=True)
    if dirty or run("git", "rev-parse", "HEAD", cwd=tree, capture=True) != info["head"]:
        die(f"worktree changed after testing. Commit, then run: nixbump.py check {attr}")
    if existing := open_prs(attr):
        die(f"open PR already exists: {existing[0]}")

    run("git", "--paginate", "log", "--reverse", "--stat", "-p", f"{info['base']}..HEAD", cwd=tree)
    print(f"\nChangelog:     {info['changelog'] or 'none in meta.changelog, look for it upstream'}")
    print(f"Upstream diff: {info['diff_url'] or 'not available'}")
    print(f"Try it:        nix shell -f {tree} {attr}\n")
    ran = input("Did you run it yourself and check that its binaries basically work? [y/N] ").strip().lower() == "y"
    summary = input("Summary in your own words (optional, no LLM text): ").strip()
    system = f"{platform.machine()}-{platform.system().lower()}"
    template = pathlib.Path(tree, ".github/PULL_REQUEST_TEMPLATE.md").read_text()
    body = pr_body(template, info, system, summary, ran)
    user = login(db())
    print(f"\n--- {info['title']}\n{body}\n---")
    print(f"This pushes to {user}/nixpkgs and opens a public draft PR as {user}.")
    print("If an LLM helped you fix anything, stop and add an `Assisted-by: TOOL (MODEL VERSION)` commit trailer.")
    print("By confirming you say that you read the diff and changelog, and can answer for this change.")
    if input(f"Type the new version ({info['new']}) to confirm: ").strip() != info["new"]:
        die("not confirmed, nothing was sent")

    # ponytail: always targets master. If CI labels it a mass rebuild, retarget to staging by hand.
    branch = f"{attr}-{info['new']}"
    run("git", "push", "origin", f"HEAD:refs/heads/{branch}", cwd=tree)
    url = run(
        "gh", "pr", "create", "--draft", "-R", "NixOS/nixpkgs", "--base", "master",
        "--head", f"{user}:{branch}", "--title", info["title"], "--body", body, cwd=tree, capture=True,
    ).splitlines()[-1]
    info["pr_url"] = url
    save_record(info)
    number = url.rsplit("/", 1)[-1]
    repo = f"{user}/nixpkgs-review-gha"
    # on-success=nothing: marking ready, approving and merging stay manual, as the policy requires
    review = ["gh", "workflow", "run", "review.yml", "-R", repo, "-f", f"pr={number}", "-f", "on-success=nothing"]
    print(f"\nDraft PR: {url}")
    if run(*review, check=False):
        print(f"Review:   https://github.com/{repo}/actions")
    else:
        print(f"Review did not start. If the workflow is disabled: gh workflow enable review.yml -R {repo}")
        print(f"Then: {shlex.join(review)}")
    print(f"After you read the results: gh pr ready {number} -R NixOS/nixpkgs")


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
            if isinstance(e, subprocess.CalledProcessError):
                e = f"`{shlex.join(e.cmd[:6])} ...` failed, see its output above"
            failed[attr] = e
            print(f"\n{attr}: {e}", file=sys.stderr)
    if failed:
        die(f"{len(failed)} of {len(attrs)} not ready: {', '.join(failed)}")


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = parser.add_subparsers(dest="cmd", required=True)
    sub.add_parser("serve").add_argument("--port", type=int, default=8377)
    sub.add_parser("refresh")
    for name, nargs in (("prepare", "*"), ("check", 1)):
        p = sub.add_parser(name)
        p.add_argument("attr", nargs=nargs)
        p.add_argument("--version-cmd", help="command that prints the version (default: MAINPROGRAM --version)")
        p.add_argument("--no-smoke", action="store_true", help="skip the version check; the PR will not claim it")
    sub.add_parser("submit").add_argument("attr")
    args = parser.parse_args()
    if args.cmd == "serve":
        serve(args.port)
    elif args.cmd == "refresh":
        refresh()
    elif args.cmd == "prepare":
        prepare_many(args.attr, args.version_cmd, not args.no_smoke)
    elif args.cmd == "check":
        try:
            check(args.attr[0], args.version_cmd, not args.no_smoke)
        except (RuntimeError, subprocess.CalledProcessError) as e:
            die(e)
    else:
        submit(args.attr)


if __name__ == "__main__":
    main()
