# trunk-plugins

Trunk configuration shared across the Critical Mass fleet.

Trunk merges plugin sources serially in the order a repository lists them, and a
later source may override almost any configuration an earlier one sets. So this
repository is listed _after_ `trunk-io/plugins`, and holds only the places where
the fleet deliberately differs from upstream defaults.

## Adopting it

Run Alidade's `fleet-tooling/scripts/adopt_trunk_plugins.py --write`. It adds
this repository as a second entry in `plugins.sources`, after the upstream one,
pinned to the release named in Alidade's `fleet-toolchain.v1.json`, and it
repins a checkout still on the moving `v1` tag. The result looks like this,
with each `ref` an immutable release tag that Renovate moves:

```yaml
plugins:
  sources:
    - id: trunk
      ref: vX.Y.Z
      uri: https://github.com/trunk-io/plugins
    - id: critical-mass
      ref: vX.Y.Z
      uri: https://github.com/WeAreCriticalMass/trunk-plugins
```

Do not write `ref: v1`. It is a moving tag that names different plugin code
on different days, and Renovate has no release to propose against it. Eighteen
checkouts copied it from an earlier version of this example.

Order is load-bearing. Listed first, upstream would win and this repository would
have no effect while appearing to be adopted.

Verify with `trunk print-config`, which prints the merged result — that is the
cheap way to confirm an override landed, rather than inferring it from behaviour.

## What is here, and why

**grype uses one shared vulnerability database.** See the comment in
`plugin.yaml`. Upstream scopes its cache per repository, which duplicated a
1.9 GB database 61 times on the shared runner.

**grype refreshes that database one process at a time (v1.6.0).**
Each scan used to check for and download a new database itself, so when it
turned over every concurrent lockfile scan started its own 3.5 GB download,
and every download Trunk's time budget killed left a `grype-db-download*`
folder behind. The scan now runs `grype db update` under an exclusive lock
beside the database, only when the last check is over two hours old, and
then scans with auto-update off. See the comment in `plugin.yaml`.

**grype's refresh downloads inside the database directory (v1.7.0; pruning
and the database-directory check from v1.7.1).** Trunk runs a linter with only
the environment its definition names, so TMPDIR was unset and an interrupted
refresh left its 205 MB archive in `/tmp` on the system disk, where nothing
cleans it. The refresh now stages in `grype-shared/db/.staging`. Both `db` and
`.staging` are created with mode 0700 whatever the caller's umask, and are used
only if each is a real directory (not a link) on the cache volume, not a mount
point, owned and writable by the current user, and writable by no one else;
otherwise the refresh is skipped with a message giving the path, the reason,
its mode and its owner, and the scan still runs. `GRYPE_DB_CACHE_DIR` is made
absolute first, so a trailing slash or a relative path cannot slip a link
past the check; a value that is empty, has a `..` segment, or names the
working directory or one of its parents is refused and the refresh skipped. The leading dot keeps staging out of the freshness check's
`db/*/last_update_check` glob, in this and older releases. Before each refresh
the shim removes entries in `.staging` older than 24 hours, the leftovers of
interrupted downloads, one at a time, without following links or leaving
`.staging`; an entry that cannot be removed is reported and the others still
go. On Linux, pruning is skipped while anything is mounted inside `.staging`.
Leftovers younger than a day, and any that cannot be removed, stay until a
later refresh or an operator clears them. The scan keeps the caller's TMPDIR.
No error in the refresh stops the scan, and a failed refresh is reported. The
fix applies only to repositories pinning a release that contains it; jobs on
older pins still stage in `/tmp`, and the `grype-db-download*` folders left
directly in `db` by older releases are Keeper's to reclaim.

**grype's findings name the real file (from the first release after v1.7.1).**
grype reports a scanned lockfile as `/<basename>`, which Trunk takes for a file
outside the repository, so it dropped every finding and the check passed. Every
earlier release is affected when it is paired with trunk-io/plugins below
v1.12.0, whose own parser repairs the path. The scan now
writes the path Trunk gave it, and fails if a finding is located anywhere else.
Adopting it can turn a passing check red: the advisories were there all along.

**grype and osv-scanner read `uv.lock`, and a newly vulnerable root
`Cargo.lock` blocks (from the first release after v1.7.1).** Trunk's `lockfile`
type leaves `uv.lock` out, so neither scanner opened one. And when only changed
files were checked, Trunk called every finding in a root `Cargo.lock`
"existing", because clippy and rustfmt list that file under `affects_cache`.
Adopting this can turn a passing check red too. A root `go.mod` still has the
second gap, through golangci-lint and gokart; `trunk check --all` reports it.

**Upgrading to v1.7.1: check the database directory's mode first.** Older
pins created `grype-shared/db` with the caller's umask, so under umask 002 it
may be group-writable (0775). v1.7.1 skips the refresh for such a directory
(the scan still runs on the database it has) until it is made 0700 or 0755
by its owner. A mount directly at `GRYPE_DB_CACHE_DIR` is not supported and
also skips the refresh. Check each runner's directory before moving its pin.

**Nothing may delete `grype-shared/db-update.lock`.** The lock file
serialises refreshes across jobs and pins. A refresh holds the lock's inode
for as long as its download runs, so if a cleaner deletes the file meanwhile,
the next job creates a new one and two refreshes can run, and prune, at once.
Keeper, cache cleaners and operators must leave the file in place; it is a few
bytes. Same-device bind mounts at `db` or `.staging` are not detected on Linux
either; see issue #26.

**pinact runs with double-dash flags.** Upstream's wrapper still builds
`pinact run -format sarif`, which pinact v5 rejects, so every pull request that
touched a workflow failed changed-file linting in repositories on pinact@5. The
override runs upstream's own wrapper with only its flags adjusted (pinact v4
accepts them too), so the fleet can stay on current pinact. Remove it once an
upstream release contains trunk-io/plugins#1180.

**zizmor runs offline, without GitHub tokens, from medium severity up.**
Upstream passes it both GitHub tokens and sets no threshold. The override names
one harmless environment variable, which replaces the whole list and so drops the
tokens. It applies only where a repository enables zizmor.

**oxipng fetches the build for the runner's CPU.** Upstream's single macOS
download is the x86_64 binary, which cannot start on an Apple Silicon runner
without Rosetta ("Bad CPU type in executable"), so any pull request that
changed a PNG failed changed-file linting. The override maps macOS and Linux
by CPU. Remove it once upstream selects the macOS asset by CPU.

**oxlint lints and Prettier formats, without oxfmt.** Upstream v1.11.0 gave
oxlint a format command running oxfmt at a different width from Prettier, and
the two rewrote each other's output. The override disables the oxfmt command
and, from v1.4.0, replaces upstream's `tools: [oxfmt]` with
`[oxlint]`, so a repository that enables oxlint no longer downloads a
formatter nothing runs. (`tools: []` does not work: Trunk keeps upstream's.)

**Ruff formats Python (v1.4.0).** The fleet uses one formatter per
language, and for Python that is Ruff, in place of black. Upstream ships Ruff's
format command disabled; the override switches it on. Trunk merges commands on
their `[name, version, platforms]` tuple rather than replacing the list, so only
the format command is named, and upstream's lint commands, with their parser,
are left untouched. A repository adopting this release can drop black from
`lint.enabled`. Ruff's formatter does not sort imports, so keep isort unless the
repository's Ruff configuration selects the import rules (`I`); with them,
import order is reported as a Ruff lint finding, which Ruff's own fix
(`ruff check --select I --fix`) resolves.

**trufflehog reports unverified secrets (v1.6.0).** Upstream runs
trufflehog with `--only-verified`, which reports a secret only when trufflehog
can log in with it, so a private key, a revoked or test credential, or a token
for an internal service passed silently. The override runs it with
`--results=verified,unverified,unknown` instead and reports those too. This
closes the verification gap, not gitleaks' coverage: trufflehog's detectors are
keyed to known providers, so generic secrets (a password or internal key line)
are still gitleaks' to find; keep gitleaks beside trufflehog. Only
the command's `run` is restated: Trunk merges it into upstream's command, whose
parser, a script in upstream's own directory, stays as it is. Each trufflehog
release checked, from 3.90.13 to the fleet's 3.99.0, accepts the flag.
trufflehog-git, the opt-in history scan, keeps upstream's verified-only
command. Two limits come from upstream's parser: a finding inside a binary or
archive file fails the linter (closed, not silent), and an encoded secret it
cannot locate in the file is dropped. Mark a test fixture with an inline
`trufflehog:ignore` or `trunk-ignore` comment.

## Releases

Repositories pin an immutable tag (`v1.1.0`, …), not the original `v1`, so
Renovate's Trunk manager can propose each release like any other dependency.
Tags are never moved.

There is no v1.5.0. The trufflehog change was prepared under that number but
never tagged, and it shipped in v1.6.0 together with the grype refresh. A
repository moving from v1.4.0 to v1.6.0 may therefore see trufflehog findings
for unverified secrets that were silent before.

## What does not belong here

Anything a single repository needs. This file is read by every repository that
adopts it, so a rule that suits one of them is a rule the rest have to work
around.

## Verification and agent rules

- Agent guidance: [`AGENTS.md`](AGENTS.md)
- grype through the real Trunk: see `GrypeTrunkTests` in `tests/test_plugin.py`.
  It is skipped unless `TRUNK_PLUGINS_GRYPE_DB` names a grype database, which it
  copies first, so CI does not run it.
- Local validation: `mise run ci:validate` (`mise run test` via `mise.toml`)
