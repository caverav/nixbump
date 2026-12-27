# nixbump

Shows which nixpkgs packages are outdated and what [r-ryantm](https://github.com/NixOS/nixpkgs-update) is doing about them, and prepares update PRs that you review and submit. No LLM runs in it.

## Dashboard

```
./nixbump.py serve    # http://127.0.0.1:8377
```

For every package in nixos-unstable: the newest known version, the result of r-ryantm's last run with its log, an estimate of its next run, and any open PR. You can filter by name, status, and the packages you maintain. The first start downloads for a few minutes; after that it refreshes every hour.

The estimate is the package's position in r-ryantm's real queue divided by its pace over the last 3 days. Expect it to be right to about a day.

nixos-unstable lags behind `master`, where updates are merged. With a nixpkgs clone and Nix, the dashboard also shows the version in `master`, and marks updates that are merged already. This keeps a second worktree of about 450 MB in the cache, and takes about 10 seconds and 4 GB of memory at each refresh.

"Newest" comes from where nixpkgs gets the source: nixbump asks GitHub, PyPI, GitLab and others for about 30,000 projects once a day, spread over its hourly refreshes, and falls back to Repology and to what r-ryantm found. The first round takes some hours; `nixbump.py refresh --minutes 60` does it in one go. **Check now** asks about one package at once.

## Email

While the dashboard is running, nixbump can email you:

- when a package you maintain has a new version that nobody merged yet. It checks those at every refresh, so about once an hour, and tells you once per version.
- when someone comments on or reviews one of your nixpkgs PRs, within about 5 minutes. Your own comments and those of CI bots do not count.
- when a review you started is finished, with the report.

| Variable | |
| --- | --- |
| `NIXBUMP_MAIL_TO` | who gets the emails |
| `NIXBUMP_SMTP_HOST` | for example `smtp.gmail.com:587`; STARTTLS is required |
| `NIXBUMP_SMTP_USER` | login, also used as sender |
| `NIXBUMP_SMTP_PASSWORD_FILE` | file with the password; for Google, an app password |
| `NIXBUMP_URL` | address of your dashboard, for links |

`./nixbump.py mail` sends a test.

**Update** next to a package opens a panel that does the whole job: prepare the update and follow the log, run commands with the new package, edit the package when the build breaks, read the diff, preview the exact PR text, and submit it after you type the version to confirm. Edits are formatted and become part of the update's commit. Commit messages and the PR title and description can be edited too. One update runs at a time.

## Update PRs from the terminal

```
./nixbump.py prepare            # every outdated package you maintain, or name some
./nixbump.py check semgrep      # test again after you fixed something by hand
./nixbump.py submit semgrep     # review, confirm, open a draft PR
```

`prepare` works in a git worktree and submits nothing. It runs `nix-update` (or the package's update script), commits, builds the package and its `passthru.tests`, and checks `--version` with `testers.testVersion` inside the Nix sandbox.

`submit` shows you the diff and the PR text and asks you to confirm. Then it pushes to your fork, opens a draft PR, and starts [nixpkgs-review-gha](https://github.com/Defelo/nixpkgs-review-gha) in your fork with `on-success=nothing`. Marking the PR ready is up to you.

After submitting, the dashboard still lets you edit, test and push to the PR, and run the review again. It shows whether the last review report was good and about the current commits. It never overwrites commits that someone else pushed to the PR.

GitHub often has no macOS machine for a review and cancels that job after 15 minutes. While the dashboard is running, nixbump starts it again, up to 8 times, and then posts one comment with the full report.

For a package you do not maintain, **Add me as maintainer** adds you to its list in a separate commit. You must be in nixpkgs' `maintainer-list.nix` already.

Both ways need a person to confirm, because the [nixpkgs automation policy](https://github.com/NixOS/nixpkgs/blob/master/CONTRIBUTING.md#automationai-policy) does not allow automated contributions without manual review. PRs always target `master`; retarget mass rebuilds to `staging` yourself.

## Your own branches

```
./nixbump.py add ~/prs/worktrees/semgrep-cleanup
```

puts a branch that is not a version update in the dashboard, with the same tests, editing, preview and submission. The package name comes from the first commit title. If the branch builds on an update that is still in nixbump, it can only be submitted after that update is in `master`.

## Setup

Needs Python 3.12, `git`, `nix`, `brotli`, and `gh` (logged in). The dashboard alone needs only Python, `brotli` and `gh`, but then does not know about `master`.

| Variable | Default | |
| --- | --- | --- |
| `NIXBUMP_NIXPKGS` | `~/nixpkgs/nixpkgs` | clone with `origin` = your fork and `upstream` = NixOS/nixpkgs |
| `NIXBUMP_WORKTREES` | `~/prs/worktrees` | about 450 MB per prepared package |
| `NIXBUMP_CACHE` | `~/.cache/nixbump` | |

## Serving it to yourself on the internet

The dashboard can push to GitHub as you, so it answers only on `localhost` by default. To reach it from elsewhere, put it behind [Cloudflare Access](https://developers.cloudflare.com/cloudflare-one/applications/) with a tunnel to `http://127.0.0.1:8377`, and set:

| Variable | |
| --- | --- |
| `NIXBUMP_ACCESS_TEAM` | your team domain, `you.cloudflareaccess.com` |
| `NIXBUMP_ACCESS_AUD` | the application's audience (AUD) tag |
| `NIXBUMP_ACCESS_EMAILS` | who may prepare and submit updates, separated by spaces; others can only look. Treat this as access to the server account |

nixbump checks Cloudflare's signature on every request itself, so a mistake in the Access setup shows an error instead of your dashboard.

Tests: `python3 test_nixbump.py`

The code was written with pi (Claude Opus 5.6).
