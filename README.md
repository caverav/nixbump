# nixbump

Shows which nixpkgs packages are outdated and what [r-ryantm](https://github.com/NixOS/nixpkgs-update) is doing about them, and prepares update PRs that you review and submit. No LLM runs in it.

## Dashboard

```
./nixbump.py serve    # http://127.0.0.1:8377
```

For every package in nixos-unstable: the newest known version, the result of r-ryantm's last run with its log, an estimate of its next run, and any open PR. You can filter by name, status, and the packages you maintain. The first start downloads for a few minutes; after that it refreshes every hour.

The estimate is the package's position in r-ryantm's real queue divided by its pace over the last 3 days. Expect it to be right to about a day.

"Newest" comes from the GitHub and Repology data r-ryantm uses, and is sometimes wrong.

## Update PRs

```
./nixbump.py prepare            # every outdated package you maintain, or name some
./nixbump.py check semgrep      # test again after you fixed something by hand
./nixbump.py submit semgrep     # review, confirm, open a draft PR
```

`prepare` works in a git worktree and submits nothing. It runs `nix-update` (or the package's update script), commits, builds the package and its `passthru.tests`, and checks `--version` with `testers.testVersion` inside the Nix sandbox.

`submit` shows you the diff and the PR text and asks you to confirm. Then it pushes to your fork, opens a draft PR that discloses the automation, and starts [nixpkgs-review-gha](https://github.com/Defelo/nixpkgs-review-gha) in your fork with `on-success=nothing`. Marking the PR ready is up to you.

It only works at a terminal, because the [nixpkgs automation policy](https://github.com/NixOS/nixpkgs/blob/master/CONTRIBUTING.md#automationai-policy) does not allow automated contributions without manual review. PRs always target `master`; retarget mass rebuilds to `staging` yourself.

## Setup

Needs Python 3.12, `git`, `nix`, `brotli`, and `gh` (logged in). The dashboard alone needs only Python, `brotli` and `gh`.

| Variable | Default | |
| --- | --- | --- |
| `NIXBUMP_NIXPKGS` | `~/nixpkgs/nixpkgs` | clone with `origin` = your fork and `upstream` = NixOS/nixpkgs |
| `NIXBUMP_WORKTREES` | `~/prs/worktrees` | about 450 MB per prepared package |
| `NIXBUMP_CACHE` | `~/.cache/nixbump` | |

Tests: `python3 test_nixbump.py`

The code was written with Claude Code (Claude Opus 5.6).
