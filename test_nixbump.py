#!/usr/bin/env python3
"""Run: python3 test_nixbump.py"""
import base64
import hashlib
import io
import json
import os
import pathlib
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.request

# Before the import, so that no test can touch your real updates and reviews.
SCRATCH = tempfile.TemporaryDirectory()
os.environ.update({k: "" for k in os.environ if k.startswith("NIXBUMP_")})
os.environ["NIXBUMP_CACHE"] = SCRATCH.name

import latest  # noqa: E402
import nixbump as n  # noqa: E402

# Same order as Nix's builtins.compareVersions
for low, high in [("1.0", "1.1"), ("2.3", "2.3.1"), ("2.3pre1", "2.3"), ("2.3a", "2.3.1"), ("1.9", "1.10"),
                  ("0.7.0-unstable-2026-10-26", "0.7.0.1"), ("0.7.0", "0.7.0-unstable-2026-10-26"),
                  ("202408131340", "20241225.1823")]:
    assert n.newer(high, low) and not n.newer(low, high), (low, high)
assert not n.newer("1.0", "1.0")

# Finding the newest version: where to ask, and how to read the answer.
for attr, src, expected in [
    ("a", ["https://github.com/O/r/archive/refs/tags/v1.0.tar.gz", "v1.0", "refs/tags/v1.0"], ("github", "o/r", "v1.0")),
    ("a", ["https://github.com/O/r/releases/download/a%2F1.0/x.tgz", None, None], ("github", "o/r", "a/1.0")),
    ("a", ["https://github.com/O/r/archive/refs/tags/v1.0.tar.gz", None, None], ("github", "o/r", "v1.0")),
    ("a", ["mirror://pypi/r/Some_Pkg/Some_Pkg-1.0.tar.gz", None, None], ("pypi", "some-pkg", None)),
    ("a", ["https://registry.npmjs.org/@x/y/-/y-1.0.tgz", None, None], ("npm", "@x/y", None)),
    ("a", ["https://gitlab.com/api/v4/projects/g%2Fs%2Fp/repository/archive.tar.gz?sha=refs%2Ftags%2F1.0", "1.0", None], ("gitlab:gitlab.com", "g/s/p", "1.0")),
    ("a", ["https://codeberg.org/o/r/archive/1.0.tar.gz", "1.0", None], ("gitea:codeberg.org", "o/r", "1.0")),
    ("rubyPackages.x", ["", None, None], ("gem", "x", None)), ("a", [None, None, None], ("repology", "a", None)),
]:
    assert latest.source(attr, src) == expected, (src, latest.source(attr, src))
assert latest.from_index("rPackages.a_b", "1", ["", None, None]) == ("cran", "a_b")
assert latest.from_index("typstPackages.a-b_1_0_2", "1.0.2", [None] * 3) == ("typst", "a-b")
assert latest.from_index("perlPackages.X", "1", ["mirror://cpan/authors/id/A/AB/A-B-0.03.tar.gz", None, None]) == ("cpan", "A-B")
assert latest.from_index("a", "1", ["https://x", None, None]) is None
for attr, version, tag, answer, expected in [
    ("a", "1.0", "v1.0", {"releases": ["v1.2", "v1.10", "v2.0-rc1", "other-9.0"]}, "1.10"),
    ("a", "1.0", "v1.0", {"releases": ["v1.0"], "tags": ["v1.5"]}, "1.0"),  # releases count more than tags,
    ("a", "1.4", "v1.4", {"releases": ["v1.0"], "tags": ["v1.5"]}, "1.5"),  # unless nixpkgs is ahead of them
    ("cli", "1.0", "cli-v1.0", {"releases": ["web-v3.0", "cli-v1.1"]}, "1.1"),
    ("a_1_19", "1.19.2", "1.19.2", {"releases": ["1.22.3", "1.19.3"]}, "1.19.3"), ("a_1", "1.9", "1.9", {"releases": ["2.0"]}, "1.9"),
    ("db_114", "11.4.14", "11.4.14", {"tags": ["13.1.2", "11.4.15"]}, "11.4.15"), ("base2", "2.6.2", "2.6.2", {"tags": ["3.0.1"]}, "2.6.2"),
    ("x264", "1.0", "1.0", {"tags": ["2.0"]}, "2.0"), ("a", "0.22", "v0.22", {"tags": ["v0.22.0"]}, "0.22"),
    ("a", "1.2.3", "A_1_2_3", {"tags": ["A_1_3_0"]}, "1.3.0"), ("a", "1.0", "1.0", {"tags": ["v1.1"]}, "1.1"),
    ("a", "1.0", "1.0", {"tags": ["2024.01.01", "1.0"]}, "1.0"), ("a", "1.0", "f" * 40, {"tags": ["v1.1"]}, "1.1"),
    ("lua5Packages.a", "3.1.0-1", "v3.1.0", {"tags": ["v3.1.0"]}, "3.1.0-1"), ("lua5Packages.a", "3.1.0-2", "v3.1.0", {"tags": ["v3.2.0"]}, "3.2.0-1"),
    ("a", "1.0", "v1.0", {"tags": ["nightly"]}, None), ("a", "1.0", "v1.0", {}, None), ("a", "", "v", {"tags": ["v1"]}, None),
    ("a", "0-unstable-2026-01-01", "f" * 40, {"head": "2026-02-01"}, "0-unstable-2026-02-01"),
    ("a", "0-unstable-2026-01-01", "f" * 40, {"head": "2026-01-01"}, "0-unstable-2026-01-01"),
    ("a", "1.0", None, {"versions": ["0.9", "1.1"]}, "1.1"), ("a", "20180711-git", None, {"versions": ["20190101-git"]}, "20190101-git"),
]:
    assert latest.pick(attr, version, tag, answer) == expected, (attr, version, answer, latest.pick(attr, version, tag, answer))
page = {name: [{"repo": "nix_unstable", "srcname": f"attr{i}", "version": "1", "status": status}, {"repo": "x", "version": "2", "status": "newest"}]
        for i, (name, status) in enumerate([("a", "outdated"), ("haskell:b", "rolling")])}
latest.fetch, real_fetch = lambda url, **kw: json.dumps(page).encode(), latest.fetch
assert latest.repology_page("a") == ({"attr0": {"versions": ["2"]}, "attr1": {"versions": ["2", "1"]}}, "haskell;")
page = {"zz": page["a"]}
assert latest.repology_page("zz")[1] == ""  # nothing after the last one
latest.fetch = real_fetch
known = lambda own, bot, run: n.newest_known("1.0", "1.1", own, bot, run)
assert known(("1.1", "GitHub", "o/r"), "9.9", None) == ("1.1", "GitHub")  # the source beats a guess
assert known(None, "1.2", None) == ("1.2", "r-ryantm") and known(None, "1.1", (None, "noop", "")) == ("1.1", "r-ryantm")
assert known(None, None, (None, "failed", "")) == known(None, None, None) == (None, None)

log = """attrpath: a
The diff was empty after rewrites.
[result] Failed to update a 0 -> 1
error: build failed
})
[result] Failed to update b 1.0 -> 1.1 https://x
[result] Success updating python3Packages.c 1.0 -> 2.0 https://x""".splitlines()
assert list(n.parse_worker_log(log)) == [
    ("a", None, "noop", "The diff was empty after rewrites."),
    ("b", "1.1", "failed", "error: build failed"),
    ("python3Packages.c", "2.0", "success", ""),
]

index = '{"packages":{"a":{"version":"1"},"b.c":{"meta":{"x":"}, {é"}}},"version":"2"}'
for size in (1, 7, 1000):
    stream = io.StringIO(index)
    stream.read = lambda _, read=stream.read, size=size: read(size)
    assert dict(n.stream_packages(stream)) == json.loads(index)["packages"]
try:
    list(n.stream_packages(io.StringIO(index[:40])))
    raise SystemExit("a truncated index must fail")
except ValueError:
    pass

assert n.pr_attrs("semgrep: 1.0 -> 1.1") == ["semgrep"]
assert n.pr_attrs("python314Packages.x, y: 1.0 -> 1.1") == ["python3Packages.x", "y"]
assert n.pr_attrs("foo.{a,b}: 1.0 -> 1.1") == ["foo.a", "foo.b"]
assert n.pr_attrs("[Backport release-26.11] semgrep: 1.0 -> 1.1") == []
assert n.pr_attrs("semgrep: fix build") == []

for before, after in [
    ("maintainers = with lib.maintainers; [ a ];", "maintainers = with lib.maintainers; [ a  me ];"),
    ("maintainers = with lib.maintainers; [\n    a # x\n    b\n  ];", "maintainers = with lib.maintainers; [\n    a # x\n    b\n   me ];"),
    ("maintainers = [ lib.maintainers.a ];", "maintainers = [ lib.maintainers.a  lib.maintainers.me ];"),
    ("maintainers = with lib; [ maintainers.a ];", "maintainers = with lib; [ maintainers.a  maintainers.me ];"),
    ("maintainers = with maintainers; [ ];", "maintainers = with maintainers; [  me ];"),
    ("maintainers = [ ];", "maintainers = with lib.maintainers; [ me ];"),
    ("maintainers = lib.teams.x.members;", None), ("maintainers = [ a ] ++ b;", None), ("license = [ a ];", None),
]:
    result = n.add_to_maintainers(f"{{\n  {before}\n}}\n", 2, "me")
    assert result == (after and f"{{\n  {after}\n}}\n"), (before, result)

S = lambda *a: n.decide_state(*a)[0]
fail = ("1.1", "failed", "boom")
assert S("1.0", "1.1", fail, None, False, True) == "failed"
assert S("1.0", "1.2", fail, None, False, True) == "waiting"  # 1.2 has not been tried
assert S("1.0", "1.1", (None, "noop", "diff was empty"), None, False, True) == "missed"
assert S("1.0", None, (None, "noop", "diff was empty"), None, False, True) == "current"
assert S("1.0", "1.1", None, None, False, True) == "waiting"
assert S("1.1", None, fail, None, False, True) == "current"  # that update landed
assert S("1.0", "1.1", fail, {"number": 1}, False, True) == "pr"
assert S("1.0", "1.1", None, None, True, True) == "running"
assert S("1.0", "1.1", ("1.1", "success", ""), None, False, True) == "closed"
assert S("1.0", None, None, None, False, False) == "untracked"
missed = (None, "noop", "diff was empty")
assert S("1.0", "1.1", missed, None, False, True, "1.1") == "landed"  # merged, but not in the channel yet
assert S("1.0", None, None, None, False, False, "1.1") == "landed"
assert S("1.0", "1.2", missed, None, False, True, "1.1") == "missed"  # master is behind too
assert S("1.0", "1.2", fail, None, False, True, "1.1") == "waiting"  # the failure was about 1.1, which landed
assert S("1.0", "1.1", fail, None, False, True, "1.0") == "failed"
assert S("1.0", "1.1", missed, {"number": 1}, False, True, "1.1") == "pr"
assert n.python_alias({"python3": ["3.14.1"], "python314Packages.x": ["1"], "python315Packages.x": ["1"], "y": ["2"]}) == ({
    "python3": ["3.14.1"], "python3Packages.x": ["1"], "python315Packages.x": ["1"], "y": ["2"]}, "python314Packages.")

# Queue order: least recently started first; running and dequeued jobs do not count.
with tempfile.TemporaryDirectory() as tmp:
    path = pathlib.Path(tmp, "state.db")
    conn = sqlite3.connect(path)
    conn.executescript("""
        CREATE TABLE fetchers (fetcher_id INTEGER PRIMARY KEY, name TEXT);
        CREATE TABLE queue (fetcher_id, fetcher_run_started, attr_path, payload, is_dequeued, last_started, order_jitter);
        CREATE TABLE log (attr_path, started, finished, exit_code);
        INSERT INTO fetchers VALUES (1, 'github'), (2, 'updatescript');
        INSERT INTO log VALUES ('old', 1000, 1001, 1), ('mid', 2000, 2001, 1), ('busy', 900000, NULL, NULL), ('x', 899000, 899001, 0);
        INSERT INTO queue VALUES (1, 5, 'mid', '1.0 1.1 https://u', 0, 2000, 0), (2, 5, 'old', '0 1', 0, 1000, 9),
          (2, 5, 'fresh', '0 1', 0, NULL, 0), (2, 5, 'busy', '0 1', 0, 900000, 0),
          (2, 4, 'x', '0 1', 0, 899000, 0), (2, 5, 'x', '0 1', 1, 899000, 0);
    """)
    conn.commit()
    candidates, _, order, running = n.read_supervisor(path)
    assert candidates == {"mid": ("1.1", "https://u")} and running == {"busy"}
    assert {a: pos for a, (pos, _) in order.items()} == {"fresh": 1, "old": 2, "mid": 3}
    assert 900000 < order["fresh"][1] < order["mid"][1]

template = """
<!-- summarise -->

## Things done
<!-- note -->
- [ ] Fits [CONTRIBUTING.md], x
- [ ] Follows the [automation/AI policy].
  - [ ] x86_64-linux
  - [ ] aarch64-linux
  - [ ] Basic functionality of all binary files, usually in `./result/bin/`.
  - [ ] Ran `nixpkgs-review` on this PR.
  - [ ] [Package tests] at `passthru.tests`.
"""
info = {"changelog": "https://c", "diff_url": None, "tests": [], "smoke": None, "new": "1.1"}
body = n.pr_body(template, info, "x86_64-linux", r"mine \1")
assert body.startswith("mine \\1") and "summarise" not in body and "nixbump" not in body
assert body.count("[x]") == 3 and "[x] x86_64-linux" in body, body  # claims only what was done
assert n.pr_body(template, {**info, "changelog": None}, "x86_64-linux").startswith("## Things done")
body = n.pr_body(template, {**info, "tests": ["t"], "smoke": "a --version"}, "x86_64-linux", "", True)
assert body.count("[x]") == 5 and "[ ] Ran `nixpkgs-review`" in body

# The review gate cannot be piped through.
p = subprocess.run([sys.executable, n.__file__, "submit", "hello"], input="1.1\n", capture_output=True, text=True,
                   env={**os.environ, "NIXBUMP_CACHE": "/nonexistent"})
assert p.returncode and "manual review" in p.stderr
# Dashboard access. Two Mersenne primes make a throwaway RSA key, so tokens can be signed here.
P, Q, E = 2**521 - 1, 2**607 - 1, 65537
SIZE = ((P * Q).bit_length() + 7) // 8
b64 = lambda raw: base64.urlsafe_b64encode(raw).rstrip(b"=").decode()


def token(kid="k", alg="RS256", d=pow(E, -1, (P - 1) * (Q - 1)), **claims):
    claims = {"iss": "https://team.example", "aud": ["app"], "exp": time.time() + 60, "email": "Me@example.org", **claims}
    signed = b64(json.dumps({"alg": alg, "kid": kid}).encode()) + "." + b64(json.dumps(claims).encode())
    digest = bytes.fromhex("3031300d060960864801650304020105000420") + hashlib.sha256(signed.encode()).digest()
    block = b"\0\1" + b"\xff" * (SIZE - len(digest) - 3) + b"\0" + digest
    return signed + "." + b64(pow(int.from_bytes(block, "big"), d, P * Q).to_bytes(SIZE, "big"))


n.ACCESS_TEAM, n.ACCESS_AUD, n.ACCESS_EMAILS = "team.example", "app", ["me@example.org"]
n.ACCESS_KEYS, n.ACCESS_KEYS_READ = {"k": ((P * Q).to_bytes(SIZE, "big"), b"\1\0\1")}, time.time()
good = token()
assert n.access_email(good) == "me@example.org"
head, claims, signature = good.split(".")
other = token(email="evil@example.org").split(".")[1]
for bad in [None, "", "x", "x.y.z", f"{head}.{claims}.", f"{head}.{other}.{signature}", token(d=3), token(kid="unknown"),
            token(alg="none"), token(alg="HS256"), token(aud=["another app"]), token(iss="https://evil.example"),
            token(exp=time.time() - 1), token(email=None)]:
    assert n.access_email(bad) is None, bad

with tempfile.TemporaryDirectory() as tmp:
    n.CACHE = pathlib.Path(tmp)
    n.PREPARED, n.JOBS, n.WORKTREES, n.REVIEWS = (n.CACHE / d for d in ("prepared", "jobs", "trees", "reviews"))
    with n.db() as conn:
        conn.execute("INSERT INTO row (attr, state, maintainers) VALUES ('hello', 'waiting', ' me ')")
    calls = []
    n.ACTIONS["/api/prepare"] = lambda attr, data: calls.append(attr)
    server = n.ThreadingHTTPServer(("127.0.0.1", 0), n.Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    local = f"127.0.0.1:{server.server_port}"

    def ask(path, host=local, body=None, **headers):
        headers = {k.replace("_", "-"): v for k, v in {"Host": host, **headers}.items()}
        req = urllib.request.Request(f"http://{local}{path}", body and json.dumps(body).encode(), headers)
        try:
            return urllib.request.urlopen(req).status
        except urllib.error.HTTPError as e:
            return e.code

    site, jwt = "nix.example.org", "Cf_Access_Jwt_Assertion"
    for path in ("/", "/api/rows", "/api/update?attr=hello"):
        assert ask(path) == 200 and ask(path, site, **{jwt: good}) == 200, path
        assert ask(path, site) == ask(path, site, **{jwt: "x.y.z"}) == ask(path, "evil.example") == 403, path
        assert ask(path, Cf_Ray="1") == 403, path  # came through Cloudflare, so not local
    assert ask("/api/update?attr=../x") == 404

    post = lambda host=local, body={"attr": "hello"}, **h: ask("/api/prepare", host, body, **{"Content_Type": "application/json", **h})
    assert post() == 403  # no Origin
    assert post(Origin="https://evil.example") == post(Origin="null") == 403
    assert post(site, Origin=f"https://{site}") == 403  # not logged in
    assert post(site, Origin="https://evil.example", **{jwt: good}) == 403
    assert post(site, Origin=f"https://{site}", **{jwt: token(email="guest@example.org")}) == 403
    assert post(Origin=f"http://{local}", Content_Type="text/plain") == 400
    assert post(body={"attr": "--help"}, Origin=f"http://{local}") == 404
    assert calls == []
    assert post(Origin=f"http://{local}") == post(site, Origin=f"https://{site}", **{jwt: good}) == 200
    assert calls == ["hello", "hello"]

    # Email: once per new version of a package you maintain, and again later if sending fails.
    conn = n.db()
    with conn:
        n.set_meta(conn, "login", "Me")
        for attr, who, newest, state, file, bulk in [
            ("a", " me ", "2", "waiting", "f:1", None), ("python3Packages.a", " me ", "2", "waiting", "f:1", None),
            ("b", " you ", "2", "waiting", "g:1", None), ("c", " me ", "2", "landed", "h:1", None), ("d", " me ", None, "current", "i:1", None),
            ("rPackages.e", " me ", "2", "untracked", "j:1", 1),
        ]:
            conn.execute("INSERT INTO row (attr, maintainers, version, newest, how, state, file, bulk) VALUES (?,?,'1',?,'GitHub',?,?,?)",
                         (attr, who, newest, state, file, bulk))
    mails, real_send = [], n.send_mail

    def broken(*_):
        raise OSError("no network")

    n.notify(conn)
    assert mails == []  # off unless configured
    n.MAIL_TO, n.send_mail = "me@example.org", broken
    n.notify(conn)
    n.send_mail = lambda *mail: mails.append(mail)
    n.notify(conn)
    n.notify(conn)
    assert len(mails) == 1 and mails[0][0] == "a 2 is out" and "a: 1 -> 2" in mails[0][1] and "#update=a" in mails[0][1], mails
    with conn:
        conn.execute("UPDATE row SET newest = '3' WHERE attr IN ('a', 'python3Packages.a')")
    n.notify(conn)
    assert mails[1][0] == "a 3 is out" and len(mails) == 2
    with conn:
        conn.execute("DELETE FROM row WHERE attr != 'hello'")
        conn.execute("DELETE FROM meta WHERE key = 'login'")
    n.MAIL_TO = ""

    # Email about comments: from people, on your PRs, once, and nothing from before it was turned on.
    who = lambda login, kind="User": {"login": login, "__typename": kind}
    say = lambda i, author, body="hi", at="2999-01-01T00:00:00Z", **more: {"id": i, "url": f"u{i}", "createdAt": at, "body": body, "author": author, **more}
    prs = [{"number": 7, "title": "hello: 1 -> 2\nBcc: x@y", "url": "https://github.com/NixOS/nixpkgs/pull/7",
            "comments": {"nodes": [say("1", who("Me")), say("2", who("ci", "Bot")), say("3", None), say("4", who("ann"), "old", "2000-01-01T00:00:00Z"), say("5", who("ann"), "Nice!")]},
            "reviews": {"nodes": [say("6", who("bob"), "", state="CHANGES_REQUESTED", comments={"nodes": [{"path": "a.nix", "body": "Why?"}]})]}},
           {"number": 8, "title": "quiet", "url": "x", "comments": {"nodes": []}, "reviews": {"nodes": []}}]
    asked, before_run = [], n.run
    n.run = lambda *cmd, **kw: asked.append(cmd) or json.dumps({"data": {"search": {"nodes": prs}}})
    with conn:
        n.set_meta(conn, "login", "Me")
    n.mail_comments(conn)
    assert asked == []  # off
    n.MAIL_TO, mails[:] = "me@example.org", []
    n.send_mail = broken
    try:
        n.mail_comments(conn)
        raise SystemExit("must fail without a network")
    except OSError:
        pass
    n.send_mail = lambda *mail: mails.append(mail)
    n.mail_comments(conn)
    n.mail_comments(conn)
    assert len(mails) == 1 and "author:Me" in asked[0][-1] and "repo:NixOS/nixpkgs" in asked[0][-1], mails
    subject, text, thread = mails[0]
    assert subject.startswith("ann, bob on hello: 1 -> 2") and thread == prs[0]["url"]
    assert "ann commented:\n\nNice!\n\nu5" in text and "bob asked for changes:\n\na.nix:\nWhy?" in text and "old" not in text
    n.run = before_run

    # The message itself: one line of subject, and one thread per PR.
    class FakeSMTP:
        def __init__(self, *_, **__): pass
        def __enter__(self): return self
        def __exit__(self, *_): pass
        def starttls(self, context): assert context.verify_mode == n.ssl.CERT_REQUIRED
        def login(self, user, password): assert (user, password) == ("me@example.org", "pw")
        def send_message(self, message): mails.append(message)

    (n.CACHE / "pw").write_text("pw\n")
    n.SMTP_HOST, n.SMTP_USER, n.SMTP_PASSWORD_FILE = "smtp.example.org", "me@example.org", str(n.CACHE / "pw")
    real_smtp, n.smtplib.SMTP = n.smtplib.SMTP, FakeSMTP
    real_send(subject, "é", thread)
    assert mails[-1]["Subject"] == "ann, bob on hello: 1 -> 2 Bcc: x@y (#7)" and mails[-1]["Bcc"] is None
    assert mails[-1]["References"] == "<https-github-com-NixOS-nixpkgs-pull-7@nixbump>" and "é" in mails[-1].get_content()
    n.smtplib.SMTP = real_smtp

    # Email about a finished review, once.
    n.save_record({"attr": "hello", "title": "hello: 1 -> 2", "pr_url": prs[0]["url"]})
    report = "## :x: `nixpkgs-review` result\n\n### `x86_64-linux`\n<details>\n  <summary>:x: 1 package failed to build:</summary>\n  <ul>\n    <li>hello</li>"
    mails.clear()
    n.save_review("hello", {"run": "1", "url": "r", "pr": "7", "state": "posted", "try": 1, "started": 0, "report": report})
    n.follow_reviews()
    n.follow_reviews()
    assert len(mails) == 1 and mails[0][0] == "Review has failures: hello: 1 -> 2 (#7)" and "FAILED: 1 package failed" in mails[0][1], mails
    assert "<" not in mails[0][1] and "hello" in mails[0][1]
    n.save_review("hello", {"run": "1", "url": "r", "pr": "7", "state": "outdated", "try": 1, "started": 0})
    n.follow_reviews()
    assert len(mails) == 1  # you pushed or it was merged: no news
    (n.REVIEWS / "hello.json").unlink()
    n.record_path("hello").unlink()
    with conn:
        conn.execute("DELETE FROM meta WHERE key = 'login'")
    n.MAIL_TO = ""

    # Submitting needs passed checks, the reviewed commit, and the typed version.
    sent = []
    real_changed = n.changed_since_test
    n.changed_since_test, n.open_prs = lambda info: False, lambda attr: []
    n.open_draft_pr = lambda info, body: sent.append((info["title"], body)) or True
    record = {"attr": "hello", "old": "1.0", "new": "1.1", "ok": True, "head": "abc", "tree": tmp}
    for change, data in [({"ok": False}, {}), ({"pr_url": "u"}, {}), ({}, {"head": "old"}), ({}, {"confirm": "yes"}), ({}, {"confirm": None}),
                         ({}, {"title": " "}), ({}, {"title": "a\nb"}), ({}, {"body": ""})]:
        n.save_record({**record, **change})
        try:
            n.submit_from_dashboard("hello", {"head": "abc", "confirm": "1.1", "title": "t", "body": "b", **data})
            raise SystemExit(f"must refuse {change} {data}")
        except RuntimeError:
            assert sent == []
    n.save_record(record)
    assert n.submit_from_dashboard("hello", {"head": "abc", "confirm": "1.1", "title": " t ", "body": "mine"}) == {"review_started": True}
    assert sent == [("t", "mine")]

    # The editor: only files beside the change, no overwriting of newer content, one commit.
    tree = n.CACHE / "tree"
    git = lambda *a: subprocess.run(
        ["git", "-c", "user.name=t", "-c", "user.email=t@t", *a], cwd=tree, check=True, capture_output=True, text=True).stdout
    (tree / "pkgs/hello/sub").mkdir(parents=True)
    (tree / "pkgs/other").mkdir()
    for name in ("pkgs/hello/common.nix", "pkgs/hello/default.nix", "pkgs/hello/sub/deep.nix", "pkgs/other/x.nix", "shell.nix"):
        (tree / name).write_text("old\n")
    (tree / "pkgs/hello/link").symlink_to("/etc/passwd")
    git("init", "-q")
    git("config", "user.name", "t")
    git("config", "user.email", "t@t")
    git("add", "-A")
    git("commit", "-qm", "base")
    base = git("rev-parse", "HEAD").strip()
    (tree / "pkgs/hello/common.nix").write_text("bumped\n")
    git("commit", "-qam", "hello: 1.0 -> 1.1")
    info = {**record, "tree": str(tree), "base": base}
    n.save_record(info)
    with n.db() as conn:
        conn.execute("UPDATE row SET file = 'pkgs/hello/default.nix:3'")
    assert n.editable(info) == ["pkgs/hello/default.nix", "pkgs/hello/common.nix"]
    for name in ("pkgs/other/x.nix", "shell.nix", "pkgs/hello/link", "pkgs/hello/../../shell.nix", ".git/config", "/etc/passwd", None):
        try:
            n.save_file("hello", {"file": name, "text": "x", "sha": ""})
            raise SystemExit(f"must not edit {name}")
        except RuntimeError as e:
            assert "cannot be edited" in str(e)

    formatted = []
    n.format_files = lambda tree, names: formatted.extend(names)
    opened = n.read_file(info, "pkgs/hello/default.nix")
    saved = n.save_file("hello", {**opened, "text": "fixed\r\n\n"})
    assert saved["text"] == "fixed\n" and formatted == ["pkgs/hello/default.nix"]
    assert not n.load_record("hello")["ok"] and git("status", "--porcelain") == ""
    assert git("rev-list", "--count", f"{base}..HEAD").strip() == "1"
    for bad in ({**opened, "text": "stale"}, {**saved, "text": " "}, {**saved, "text": None}):
        try:
            n.save_file("hello", bad)
            raise SystemExit("must refuse a stale or empty save")
        except RuntimeError:
            assert (tree / "pkgs/hello/default.nix").read_text() == "fixed\n"

    # Saving nothing keeps the commit and the passed checks.
    n.save_record({**n.load_record("hello"), "ok": True})
    head = git("rev-parse", "HEAD")
    assert n.save_file("hello", {**saved}) == saved
    n.format_files = lambda tree, names: (tree_file := pathlib.Path(tree, names[0])).write_text(tree_file.read_text().rstrip() + "\n")
    assert n.save_file("hello", {**saved, "text": "fixed  "}) == saved
    assert n.load_record("hello")["ok"] and git("rev-parse", "HEAD") == head

    def refuse(tree, names):
        raise subprocess.CalledProcessError(1, "treefmt", stderr="unexpected end of file")

    n.format_files = refuse
    try:
        n.save_file("hello", {**saved, "text": "{ broken"})
        raise SystemExit("must refuse what the formatter refuses")
    except RuntimeError as e:
        assert "unexpected end" in str(e) and git("status", "--porcelain") == ""

    # Rewording any commit keeps files, authors, dates, later commits and the passed checks.
    git("commit", "-q", "--allow-empty", "--author=Other <o@o>", "--date=2020-01-02T03:04:05Z", "-m", "second\n\nbody")
    git("commit", "-q", "--allow-empty", "-m", "third")
    n.changed_since_test = real_changed
    n.save_record({**n.load_record("hello"), "ok": True, "head": git("rev-parse", "HEAD").strip(), "title": "hello: 1.0 -> 1.1"})
    before, files = n.commits(info), git("rev-parse", "HEAD^{tree}")
    assert [c["message"] for c in before] == ["hello: 1.0 -> 1.1", "second\n\nbody", "third"]
    dates = git("log", "--format=%an %ad %cd", f"{base}..HEAD")
    n.reword("hello", {"id": before[0]["id"], "message": " hello: 1.0 -> 1.1.0\r\n\r\nwhy: é\n"})
    after = n.commits(info)
    assert [c["message"] for c in after] == ["hello: 1.0 -> 1.1.0\n\nwhy: é", "second\n\nbody", "third"]
    assert git("log", "--format=%an %ad %cd", f"{base}..HEAD") == dates and git("rev-parse", "HEAD^{tree}") == files
    now = n.load_record("hello")
    assert now["ok"] and not n.changed_since_test(now) and now["title"] == "hello: 1.0 -> 1.1.0"
    n.reword("hello", {"id": after[2]["id"], "message": "last"})
    assert n.commits(info)[2]["message"] == "last" and n.load_record("hello")["title"] == "hello: 1.0 -> 1.1.0"
    head = git("rev-parse", "HEAD")
    n.reword("hello", {"id": n.commits(info)[1]["id"], "message": "second\n\nbody"})
    assert git("rev-parse", "HEAD") == head  # nothing changed
    for bad in ({"id": before[0]["id"], "message": "x"}, {"id": base, "message": "x"}, {"id": head.strip(), "message": " "}, {}):
        try:
            n.reword("hello", bad)
            raise SystemExit(f"must refuse {bad}")
        except RuntimeError:
            assert git("rev-parse", "HEAD") == head
    git("fsck", "--strict")

    # Edits go into the chosen commit, by default not the one about maintainers.
    git("commit", "-q", "--allow-empty", "-m", "hello: add me to maintainers")
    n.format_files = lambda tree, names: None
    ids = [c["id"] for c in n.commits(info)]
    assert n.main_commit(n.commits(info)) == ids[-2] and n.maintainer_commit(n.commits(info)) == ids[-1]
    opened = n.read_file(info, "pkgs/hello/default.nix")
    saved = n.save_file("hello", {**opened, "text": "edited"})
    assert [c["message"] for c in n.commits(info)][-2:] == ["last", "hello: add me to maintainers"]
    assert git("show", "--format=%s", "--name-only", "HEAD~1").split() == ["last", "pkgs/hello/default.nix"]
    assert git("show", "--format=", "--name-only", "HEAD") == "" and git("status", "--porcelain") == ""
    first = n.commits(info)[0]["id"]
    head = git("rev-parse", "HEAD")
    try:
        n.save_file("hello", {**saved, "text": "conflict", "into": first})
        raise SystemExit("must report the conflict")
    except RuntimeError as e:
        assert "later commit" in str(e) and git("rev-parse", "HEAD") == head and git("status", "--porcelain") == ""
        assert n.read_file(info, "pkgs/hello/default.nix") == saved

    # Becoming a maintainer: a commit of its own, checks kept when the build is the same, and undo.
    git("reset", "-q", "--hard", "HEAD~1")
    file = tree / "pkgs/hello/default.nix"
    file.write_text("{\n  maintainers = [ ];\n}\n")
    git("commit", "-qam", "code")
    info = {**n.load_record("hello"), "ok": True, "head": git("rev-parse", "HEAD").strip()}
    n.save_record(info)
    real_run, handles, builds = n.run, ["me-nix"], ["same"]
    n.maintainers = lambda info: {"build": builds[0], "position": {"file": str(file), "line": 2},
                                  "github": ["Me"] if "me-nix" in file.read_text() else []}
    n.run = lambda *cmd, **kw: json.dumps(handles) if cmd[0] == "nix" else real_run(*cmd, **kw)
    with n.db() as conn:
        n.set_meta(conn, "login", "me")
    n.maintain("hello", {"on": True})
    now = n.load_record("hello")
    assert n.commits(info)[-1]["message"] == "hello: add me-nix to maintainers" and "[ me-nix ]" in file.read_text()
    assert now["ok"] and now["head"] == git("rev-parse", "HEAD").strip() and n.maintain("hello", {"on": True}) == {}
    n.maintain("hello", {"on": False})
    assert git("rev-parse", "HEAD").strip() == info["head"] == n.load_record("hello")["head"]
    for broken in ("no entry", "not a plain list"):
        if broken == "no entry":
            handles = []
        else:
            handles = ["me-nix"]
            file.write_text("{\n  maintainers = x;\n}\n")
            git("commit", "-qam", "code")
        head = git("rev-parse", "HEAD")
        try:
            n.maintain("hello", {"on": True})
            raise SystemExit(f"must report: {broken}")
        except RuntimeError as e:
            assert broken in str(e) and git("rev-parse", "HEAD") == head and git("status", "--porcelain") == ""
    n.run = real_run

    # A branch on top of an update: only its own commits, and no submission before the update is in master.
    git("update-ref", "refs/remotes/upstream/master", base)
    real_run, n.package_info = n.run, lambda tree, attr: {"version": "1.1"}
    n.run = lambda *cmd, **kw: True if cmd[:2] == ("git", "fetch") else real_run(*cmd, **kw)
    n.save_record({**n.load_record("hello"), "head": git("rev-parse", "HEAD").strip(), "ok": True})
    git("switch", "-q", "-c", "fix/hello")
    update = git("rev-parse", "HEAD").strip()
    (tree / "pkgs/hello/default.nix").write_text("clean\n")
    git("commit", "-qam", "hello: clean up")
    reworded = git("commit-tree", f"{update}^{{tree}}", "-p", base, "-m", "reworded after the branch was made").strip()
    n.save_record({**n.load_record("hello"), "head": reworded})
    n.add(tree)
    key = "branch+fix-hello"
    own = n.load_record(key)
    assert (own["base"], own["branch"], own["attr"], own["title"]) == (update, "fix/hello", "hello", "hello: clean up")
    assert [c["message"] for c in n.commits(own)] == ["hello: clean up"] and n.known(key) and not n.known("branch+nope")
    n.save_record({**own, "ok": True, "edited": False, "head": git("rev-parse", "HEAD").strip()})
    view = n.query_rows(n.db(), {})
    assert [b["key"] for b in view["branches"]] == [key] and view["rows"][0]["prepared"]["branch"] is None
    good = {"head": git("rev-parse", "HEAD").strip(), "confirm": "fix/hello", "title": "t", "body": "why"}
    sent.clear()
    for refused in ("not in master",):
        try:
            n.submit_from_dashboard(key, good)
            raise SystemExit("must wait for the update")
        except RuntimeError as e:
            assert refused in str(e) and not sent
    # The update lands with another commit id: rebasing keeps only the branch's own commit.
    git("update-ref", "refs/remotes/upstream/master", git("commit-tree", f"{update}^{{tree}}", "-p", base, "-m", "merged").strip())
    assert "Rebased" in n.rebase(key, {})["note"] and "nothing to rebase" in n.rebase(key, {})["note"]
    own = n.load_record(key)
    assert not own["ok"] and [c["message"] for c in n.commits(own)] == ["hello: clean up"] and n.in_master(own)
    assert git("branch", "--show-current").strip() == "fix/hello"
    good["head"] = git("rev-parse", "HEAD").strip()
    n.save_record({**own, "ok": True, "head": good["head"]})
    for change in ({"confirm": "1.1"}, {"body": "## Things done\n- [ ] x"}):
        try:
            n.submit_from_dashboard(key, {**good, **change})
            raise SystemExit(f"must refuse {change}")
        except RuntimeError:
            assert not sent
    assert n.submit_from_dashboard(key, good) == {"review_started": True} and sent == [("t", "why")]
    # After submitting: push only tested commits, to an open PR, over commits that came from here.
    n.save_record({**n.load_record(key), "ok": True, "pr_url": "https://github.com/NixOS/nixpkgs/pull/7", "systems": ["x86_64-linux", "aarch64-darwin"]})
    on_pr = {"state": "OPEN", "isDraft": True, "headRefOid": update, "comments": [
        {"author": {"login": "me"}, "url": "u1", "body": f"## :x: `nixpkgs-review` result\n\nx\nCommit: [`{update}`](l)\n"},
        {"author": {"login": "someone"}, "url": "u2", "body": f"## :white_check_mark: `nixpkgs-review` result\nCommit: [`{update}`](l)"},
        {"author": None, "url": "u3", "body": "hi"}]}
    runs, ran = [{"displayTitle": "review #77", "status": "queued", "url": "other"}], []

    def fake(*cmd, **kw):
        if cmd[:3] == ("gh", "pr", "view"):
            return json.dumps(on_pr)
        if cmd[:3] == ("gh", "run", "list"):
            return json.dumps(runs)
        if cmd[:2] == ("gh", "api"):
            return json.dumps(github[cmd[2].partition("?")[0].rpartition("/")[2]]) if "zip" not in cmd[2] else github["zip"]
        if cmd[0] == "gh" or cmd[:2] == ("git", "push"):
            ran.append((*cmd, kw["stdin"]) if "stdin" in kw else cmd)
            return "https://github.com/me/x/actions/runs/5" if "workflow" in cmd else ""
        return True if cmd[:2] == ("git", "fetch") else real_run(*cmd, **kw)

    n.run = fake
    with n.db() as conn:
        n.set_meta(conn, "login", "me")
    view = n.update_view(key)
    assert view["unpushed"] and view["pr"]["report"] == {"ok": False, "current": True, "url": "u1"} and "body" not in view
    assert view["pr"]["running"] is None and view["files"]
    for pr_change, record_change, data in [
        ({"state": "MERGED"}, {}, {}), ({"headRefOid": "1" * 40}, {}, {}), ({"headRefOid": good["head"]}, {}, {}),
        ({}, {"ok": False}, {}), ({}, {}, {"head": "stale"}), ({}, {"pr_url": None}, {}),
    ]:
        before_pr, before_record = dict(on_pr), n.load_record(key)
        on_pr.update(pr_change)
        n.save_record({**before_record, **record_change})
        try:
            n.push(key, {"head": good["head"], **data})
            raise SystemExit(f"must not push: {pr_change} {record_change} {data}")
        except RuntimeError:
            assert ran == []
        on_pr.update(before_pr)
        n.save_record(before_record)
    n.push(key, {"head": good["head"]})
    assert ran.pop() == ("git", "push", f"--force-with-lease=refs/heads/fix/hello:{update}", "origin", "HEAD:refs/heads/fix/hello")
    n.review(key, {})
    assert ran.pop()[-10:] == ("-f", "pr=7", "-f", "on-success=nothing", "-f", "post-result=false",
                               "-f", "aarch64-linux=false", "-f", "x86_64-darwin=no")

    # Following the review: start macOS again while it got no machine, then post one full report.
    job = lambda name, conclusion="success", runner="r", i=1: {"id": i, "name": name, "conclusion": conclusion, "runner_name": runner}
    linux, report_job, no_mac = job("review (x86_64-linux)"), job("report"), job("review (aarch64-darwin)", "cancelled", "", 9)
    report = f"## :white_check_mark: `nixpkgs-review` result\nCommit: [`{update}`](l)"
    github = {"5": {"status": "in_progress", "run_attempt": 1}, "jobs": {"jobs": [linux, no_mac, report_job]}, "zip": report,
              "artifacts": {"artifacts": [{"id": 1, "name": "report.md", "created_at": "1"}, {"id": 2, "name": "reports.json", "created_at": "2"}]}}
    now = lambda: (n.follow_reviews(), n.load_review(key))[1]
    assert now()["state"] == "running" and ran == []
    github["5"]["status"] = "completed"
    state = now()
    assert (state["state"], state["try"], state["waiting_for"]) == ("waiting", 2, "aarch64-darwin")
    assert ran.pop() == ("gh", "run", "rerun", "-R", "me/nixpkgs-review-gha", "--job", 9) and ran == []
    assert now() == state and ran == []  # GitHub still shows the previous attempt
    try:
        n.review(key, {})
        raise SystemExit("must not start a second review")
    except RuntimeError:
        assert ran == []
    github["5"]["run_attempt"], github["jobs"]["jobs"][1] = 2, job("review (aarch64-darwin)")
    assert now()["state"] == "posted" and len(ran) == 1 and ran.pop()[-2:] == ("-", report)
    assert now()["state"] == "posted" and ran == []  # once
    waiting = {**state, "try": 2}
    for change, jobs, pr_change, expected in [
        ({"try": n.REVIEW_TRIES}, [linux, no_mac, report_job], {}, "posted"),  # give up waiting, say what is missing
        ({}, [linux, no_mac, job("report", "skipped")], {}, "stopped"),  # cancelled by hand
        ({}, [linux, job("review (aarch64-darwin)", "failure"), report_job], {}, "posted"),  # it ran, so no retry
        ({}, [linux, report_job], {"headRefOid": "2" * 40}, "outdated"),
        ({}, [linux, report_job], {"state": "MERGED"}, "outdated"),
        ({"started": 0}, [linux, no_mac, report_job], {}, "stopped"),
    ]:
        before_pr = dict(on_pr)
        on_pr.update(pr_change)
        github["jobs"]["jobs"], github["5"]["run_attempt"] = jobs, 99
        n.save_review(key, {**waiting, **change})
        assert now()["state"] == expected, (expected, now())
        assert [c[:3] for c in ran] == ([("gh", "pr", "comment")] if expected == "posted" else []), ran
        ran.clear()
        on_pr.update(before_pr)
    n.save_review(key, waiting)
    n.push(key, {"head": good["head"]})  # new commits: the old review no longer matters
    assert n.load_review(key)["state"] == "outdated" and [c[:3] for c in ran][1:] == [("gh", "run", "cancel")]
    ran.clear()
    runs.append({"displayTitle": "review #7 (--tests)", "status": "in_progress", "url": "r"})
    try:
        n.review(key, {})
        raise SystemExit("must not start a second review")
    except RuntimeError as e:
        assert "running already: r" in str(e) and ran == []
    n.run = lambda *cmd, **kw: True if cmd[:2] == ("git", "fetch") else real_run(*cmd, **kw)

    # A conflict changes nothing.
    n.save_record({**own, "base": update})
    (tree / "pkgs/hello/default.nix").write_text("other\n")
    git("update-ref", "refs/remotes/upstream/master", git("commit-tree", git("stash", "create").strip() + "^{tree}", "-p", base, "-m", "conflict").strip())
    git("checkout", "-q", "--", ".")
    head = git("rev-parse", "HEAD")
    try:
        n.rebase(key, {})
        raise SystemExit("must report the conflict")
    except RuntimeError as e:
        assert "nothing was changed" in str(e) and git("rev-parse", "HEAD") == head and git("status", "--porcelain") == ""
    n.discard(key, {})
    assert tree.exists() and not n.known(key)  # your worktree stays
print("ok")
