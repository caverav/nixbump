#!/usr/bin/env python3
"""Run: python3 test_nixbump.py"""
import io
import json
import os
import pathlib
import sqlite3
import subprocess
import sys
import tempfile

import nixbump as n

# Same order as Nix's builtins.compareVersions
for low, high in [("1.0", "1.1"), ("2.3", "2.3.1"), ("2.3pre1", "2.3"), ("2.3a", "2.3.1"), ("1.9", "1.10"),
                  ("0.7.0-unstable-2026-10-26", "0.7.0.1"), ("0.7.0", "0.7.0-unstable-2026-10-26"),
                  ("202408131340", "20241225.1823")]:
    assert n.newer(high, low) and not n.newer(low, high), (low, high)
assert not n.newer("1.0", "1.0")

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
assert body.startswith("mine \\1") and "summarise" not in body and "Automation disclosure" in body
assert body.count("[x]") == 3 and "[x] x86_64-linux" in body, body  # claims only what was done
assert "testVersion" not in body
body = n.pr_body(template, {**info, "tests": ["t"], "smoke": "a --version"}, "x86_64-linux", "", True)
assert body.count("[x]") == 5 and "[ ] Ran `nixpkgs-review`" in body

# The review gate cannot be piped through.
p = subprocess.run([sys.executable, n.__file__, "submit", "hello"], input="1.1\n", capture_output=True, text=True,
                   env={**os.environ, "NIXBUMP_CACHE": "/nonexistent"})
assert p.returncode and "manual review" in p.stderr
print("ok")
