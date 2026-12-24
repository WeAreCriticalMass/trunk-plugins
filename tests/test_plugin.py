"""Tests for the fleet Trunk plugin's overrides.

The pinact override replaces upstream's command with a one-line Python shim
that loads upstream's own wrapper and rewrites only its single-dash long
flags. A shim nobody runs is a shim nobody knows is broken, so these execute
it against a stand-in for upstream's ``pinact_run.py``. Standard library only.
"""

from __future__ import annotations

import json
import os
import re
import shlex
import shutil
import stat
import subprocess  # nosec B404 -- runs the shim under test with a fixed argv.
import sys
import tempfile
import time
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
PLUGIN = (ROOT / "plugin.yaml").read_text(encoding="utf-8")


def definition(name: str) -> str:
    """One `lint.definitions` entry of plugin.yaml, up to the next entry.

    The next entry starts at its own comment block, if it has one, so that
    comment is not counted as part of this entry.
    """
    section = PLUGIN.split(f"\n    - name: {name}\n", 1)[1]
    next_entry = r"\n\n    #|\n    - name: |\ntools:"
    return re.split(next_entry, section, maxsplit=1)[0]


# A stand-in for upstream's linters/pinact/pinact_run.py: the same two names the
# shim relies on, build_pinact_args(mode) and main(), and main reports the
# arguments it would hand pinact so the test can see what the shim produced.
UPSTREAM_WRAPPER = """
import json, sys

def build_pinact_args(mode):
    return ["run", "-format", "sarif", "-u", "--check", mode]

def main():
    print(json.dumps({"args": build_pinact_args("lint"), "argv": sys.argv[1:]}))
    return 0
"""


def pinact_runs() -> list[str]:
    """The `run:` value of each pinact command, as Trunk would see it."""
    section = definition("pinact")
    return [match.strip() for match in re.findall(r"run: >-\n\s+(.+)\n", section)]


def run_shim(run: str, wrapper: Path, target: str) -> dict:
    argv = shlex.split(
        run.replace("${plugin}/linters/pinact/pinact_run.py", str(wrapper)).replace(
            "${target}", target
        )
    )
    argv[0] = sys.executable
    result = subprocess.run(  # nosec B603 -- argv built from plugin.yaml.
        argv, capture_output=True, text=True, check=True, timeout=30
    )
    return json.loads(result.stdout)


class ZizmorTests(unittest.TestCase):
    """Trunk replaces `environment`, so what is named here is all zizmor gets."""

    def test_it_runs_offline_from_medium_severity(self) -> None:
        self.assertEqual(
            re.findall(r"^          run: (.+)$", definition("zizmor"), re.MULTILINE),
            ["zizmor --offline --min-severity=medium --format=sarif ${target}"],
        )

    def test_its_environment_is_one_entry_and_holds_no_token(self) -> None:
        # An empty list would leave upstream's two token entries in place.
        environment = definition("zizmor").split("      environment:\n", 1)[1]
        self.assertEqual(
            environment.rstrip(),
            '        - name: ZIZMOR_OFFLINE\n          value: "true"',
        )


class PinactShimTests(unittest.TestCase):
    def setUp(self) -> None:
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.wrapper = Path(directory.name) / "pinact_run.py"
        self.wrapper.write_text(UPSTREAM_WRAPPER, encoding="utf-8")

    def test_both_commands_share_one_shim(self) -> None:
        runs = pinact_runs()
        self.assertEqual(len(runs), 2)
        lint, upgrade = (run.split(" ${plugin}")[0] for run in runs)
        self.assertEqual(lint, upgrade)

    def test_single_dash_long_flags_become_double_dash(self) -> None:
        out = run_shim(pinact_runs()[0], self.wrapper, ".github/workflows/ci.yml")
        # `-format` is the flag pinact v5 rejects; `-u` is a real short flag
        # and `--check` is already long, so both pass through untouched.
        self.assertEqual(
            out["args"], ["run", "--format", "sarif", "-u", "--check", "lint"]
        )

    def test_upstream_arguments_reach_the_wrapper(self) -> None:
        out = run_shim(pinact_runs()[1], self.wrapper, "a.yml")
        self.assertEqual(out["argv"], ["--upgrade", "a.yml"])

    def test_upgrade_stays_opt_in(self) -> None:
        upgrade = definition("pinact").split("        - name: upgrade\n", 1)[1]
        self.assertIn("enabled: false", upgrade)


class LockFileTests(unittest.TestCase):
    """What the skipped Trunk tests prove, pinned here so that CI sees a change."""

    def test_both_scanners_read_uv_lock_beside_upstreams_lock_files(self) -> None:
        self.assertIn(
            "\n  files:\n    - name: uv-lockfile\n"
            "      filenames:\n        - uv.lock\n\n",
            PLUGIN,
        )
        for name in ("grype", "osv-scanner"):
            with self.subTest(name):
                files = "      files: [lockfile, uv-lockfile]"
                self.assertIn(files, definition(name).splitlines())

    def test_no_rust_linter_claims_cargo_lock(self) -> None:
        for name in ("clippy", "rustfmt"):
            with self.subTest(name):
                self.assertEqual(
                    definition(name).strip(), "affects_cache: [Cargo.toml]"
                )


class GrypeOverrideTests(unittest.TestCase):
    def test_one_database_per_machine_and_path_restated(self) -> None:
        grype = definition("grype")
        self.assertIn("value: ${env.HOME}/.cache/grype-shared/db", grype)
        # Trunk replaces sequences, so dropping PATH would leave grype unrunnable.
        self.assertIn('list: ["${linter}", "${env.PATH}"]', grype)

    def test_the_cli_floor_covers_env_home_expansion(self) -> None:
        self.assertRegex(PLUGIN, r'required_trunk_version: ">=1\.22\.2"')


# A stand-in for grype: `db update` notes itself, writes a little to stdout
# (which must not reach Trunk's SARIF), waits so that concurrent callers
# overlap, and stamps the check time as grype does. Any other call is a scan,
# which, like real grype with auto-update off, fails without a database, and
# otherwise reports its arguments and whether it was allowed to auto-update.
FAKE_GRYPE = """\
import json, os, sys, time
db = os.environ["GRYPE_DB_CACHE_DIR"]
log = os.environ["FAKE_GRYPE_LOG"]
if sys.argv[1:3] == ["db", "update"]:
    with open(log, "a", encoding="utf-8") as handle:
        handle.write("update\\n")
    with open(log + ".tmpdir", "a", encoding="utf-8") as handle:
        handle.write(os.environ.get("TMPDIR", "") + "\\n")
    with open(os.path.join(os.environ["TMPDIR"], "download.part"), "w") as handle:
        handle.write("partial")
    print("update noise")
    time.sleep(float(os.environ.get("FAKE_GRYPE_UPDATE_SECONDS", "0.5")))
    if os.environ.get("FAKE_GRYPE_UPDATE_FAILS"):
        sys.exit(1)
    os.makedirs(os.path.join(db, "6"), exist_ok=True)
    with open(os.path.join(db, "6", "vulnerability.db"), "w") as handle:
        handle.write("db")
    with open(os.path.join(db, "6", "last_update_check"), "w") as handle:
        handle.write("stamp")
    sys.exit(0)
with open(log, "a", encoding="utf-8") as handle:
    handle.write("scan\\n")
if not os.path.isfile(os.path.join(db, "6", "vulnerability.db")):
    sys.exit("fake grype: no vulnerability database")
print(json.dumps({
    "argv": sys.argv[1:],
    "auto_update": os.environ.get("GRYPE_DB_AUTO_UPDATE"),
    "tmpdir": os.environ.get("TMPDIR"),
    "runs": [{"results": json.loads(os.environ.get("FAKE_GRYPE_RESULTS", "[]"))}]
    * int(os.environ.get("FAKE_GRYPE_RUNS", "1")),
}))
sys.exit(int(os.environ.get("FAKE_GRYPE_SCAN_EXIT", "0")))
"""


def finding(uri: str) -> dict:
    """One SARIF result located the way grype's own presenter locates it."""
    return {
        "ruleId": "GHSA-test",
        "level": "error",
        "locations": [{"physicalLocation": {"artifactLocation": {"uri": uri}}}],
    }


def grype_run() -> str:
    """The grype scan command's folded `run:` value, joined as YAML joins it."""
    section = definition("grype")
    lines = section.split("          run: >-\n", 1)[1].splitlines()
    folded = []
    for line in lines:
        if not line.startswith(" " * 12):
            break
        folded.append(line.strip())
    return " ".join(folded)


class GrypeRefreshTests(unittest.TestCase):
    """Scans never refresh; one locked `grype db update` per check interval."""

    def setUp(self) -> None:
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        root = Path(directory.name)
        bin_dir = root / "bin"
        bin_dir.mkdir()
        fake = bin_dir / "grype"
        fake.write_text(f"#!{sys.executable}\n{FAKE_GRYPE}", encoding="utf-8")
        fake.chmod(0o755)
        self.db = root / "grype-shared" / "db"
        self.db.parent.mkdir()
        self.bin_dir = bin_dir
        self.log = root / "calls.log"
        self.env = {
            **os.environ,
            "PATH": f"{bin_dir}{os.pathsep}{os.environ.get('PATH', '')}",
            "GRYPE_DB_CACHE_DIR": str(self.db),
            "FAKE_GRYPE_LOG": str(self.log),
        }

    def argv(self, target: str) -> list[str]:
        argv = shlex.split(grype_run().replace("${target}", target))
        self.assertEqual(argv[:3], ["python3", "-I", "-c"])
        argv[0] = sys.executable
        return argv

    def run_shim(
        self,
        target: str = "package-lock.json",
        umask: int = 0o022,
        patch: str = "",
        cwd: Path | None = None,
    ) -> subprocess.CompletedProcess:
        argv = self.argv(target)
        if patch:
            # Stand-ins for what a test cannot arrange unprivileged (another
            # owner, a mount point), applied before the shim's own code runs.
            argv[3] = "import os, os.path; " + patch + "; " + argv[3]
        return subprocess.run(  # nosec B603 -- argv built from plugin.yaml.
            argv,
            capture_output=True,
            text=True,
            check=False,
            timeout=30,
            env=self.env,
            umask=umask,
            cwd=cwd,
        )

    def scan(self, target: str = "package-lock.json") -> dict:
        result = self.run_shim(target)
        self.assertEqual(result.returncode, 0, result.stderr)
        return json.loads(result.stdout)

    def tmpdirs(self) -> list[str]:
        path = Path(f"{self.log}.tmpdir")
        if not path.exists():
            return []
        return path.read_text(encoding="utf-8").splitlines()

    def stamp(self, hours_ago: float, with_db: bool = True) -> None:
        schema = self.db / "6"
        schema.mkdir(parents=True, exist_ok=True)
        # A provisioned cache is private, whatever the test runner's umask.
        self.db.chmod(0o700)
        if with_db:
            (schema / "vulnerability.db").write_text("db", encoding="utf-8")
        stamp = schema / "last_update_check"
        stamp.write_text("stamp", encoding="utf-8")
        when = time.time() - hours_ago * 3600
        os.utime(stamp, (when, when))

    @staticmethod
    def age(path: Path, hours: float) -> None:
        when = time.time() - hours * 3600
        os.utime(path, (when, when), follow_symlinks=False)

    def staged(self) -> Path:
        staging = self.db / ".staging"
        staging.mkdir(mode=0o700)
        staging.chmod(0o700)
        return staging

    def calls(self) -> list[str]:
        if not self.log.exists():
            return []
        return self.log.read_text(encoding="utf-8").split()

    def test_the_scan_keeps_upstream_arguments_and_never_auto_updates(self) -> None:
        out = self.scan("pkg/package-lock.json")
        self.assertEqual(
            out["argv"], ["file:pkg/package-lock.json", "-o", "sarif", "--quiet"]
        )
        self.assertEqual(out["auto_update"], "false")

    def test_a_missing_database_is_refreshed_once_before_scanning(self) -> None:
        self.scan()
        self.assertEqual(self.calls(), ["update", "scan"])
        self.assertTrue((self.db.parent / "db-update.lock").exists())

    def test_a_recent_check_skips_the_refresh(self) -> None:
        self.stamp(0)
        self.scan()
        self.assertEqual(self.calls(), ["scan"])

    def test_a_stale_check_is_refreshed(self) -> None:
        self.stamp(3)
        self.scan()
        self.assertEqual(self.calls(), ["update", "scan"])

    def test_only_the_refresh_downloads_inside_the_database_directory(self) -> None:
        # Trunk passes no TMPDIR, so grype would otherwise download to /tmp.
        self.env.pop("TMPDIR", None)
        out = self.scan()
        self.assertEqual(self.tmpdirs(), [str(self.db / ".staging")])
        self.assertIsNone(out["tmpdir"])

    def test_a_fresh_marker_in_staging_cannot_suppress_a_due_refresh(self) -> None:
        self.stamp(3)
        staging = self.db / ".staging"
        staging.mkdir(mode=0o700)
        staging.chmod(0o700)  # Valid under any test runner umask.
        (staging / "last_update_check").write_text("stamp", encoding="utf-8")
        self.scan()
        self.assertEqual(self.calls(), ["update", "scan"])

    def test_staging_is_private_whatever_the_umask(self) -> None:
        # 077, 477 and 777 would otherwise strip owner bits or leave a
        # directory the updater cannot open.
        for umask in (0o022, 0o002, 0o000, 0o077, 0o477, 0o777):
            with self.subTest(umask=oct(umask)):
                self.setUp()
                # A provisioned cache: a stale database, the lock, and the
                # test's own logs exist already, so only staging is new.
                self.stamp(3)
                (self.db.parent / "db-update.lock").touch()
                self.log.touch()
                Path(f"{self.log}.tmpdir").touch()
                result = self.run_shim(umask=umask)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(self.calls(), ["update", "scan"])
                staging = self.db / ".staging"
                self.assertEqual(stat.S_IMODE(staging.lstat().st_mode), 0o700)
                self.assertTrue((staging / "download.part").is_file())

    def test_a_shared_writable_staging_dir_skips_the_refresh_but_still_scans(
        self,
    ) -> None:
        self.stamp(3)
        staging = self.db / ".staging"
        staging.mkdir()
        staging.chmod(0o770)
        result = self.run_shim()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("refresh skipped", result.stderr)
        self.assertEqual(self.calls(), ["scan"])
        # Reuse never changes a directory it did not create.
        self.assertEqual(stat.S_IMODE(staging.lstat().st_mode), 0o770)

    def test_a_staging_dir_owned_by_another_user_skips_the_refresh(self) -> None:
        self.stamp(3)
        (self.db / ".staging").mkdir(mode=0o700)
        result = self.run_shim(patch="os.geteuid = lambda: os.getuid() + 1")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("refresh skipped", result.stderr)
        self.assertEqual(self.calls(), ["scan"])

    @unittest.skipIf(os.geteuid() == 0, "root can write to a 0500 directory")
    def test_a_read_only_staging_dir_skips_the_refresh_but_still_scans(
        self,
    ) -> None:
        self.stamp(3)
        staging = self.db / ".staging"
        staging.mkdir()
        staging.chmod(0o500)
        result = self.run_shim()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("refresh skipped", result.stderr)
        self.assertEqual(self.calls(), ["scan"])
        self.assertEqual(stat.S_IMODE(staging.lstat().st_mode), 0o500)

    def test_a_mount_point_skips_the_refresh(self) -> None:
        # Every directory looks like the root of its own mount.
        self.stamp(3)
        patch = (
            "_s = os.stat; os.stat = lambda p, *a, **k: (lambda r: os.stat_result("
            '(r[0], r[1], r[2] + 1) + tuple(r[3:10])) if p == ".." else r)(_s(p, *a, **k))'
        )
        result = self.run_shim(patch=patch)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("is a mount point", result.stderr)
        self.assertEqual(self.calls(), ["scan"])

    def test_the_scan_keeps_the_callers_tmpdir(self) -> None:
        self.env["TMPDIR"] = str(self.db.parent.parent / "caller tmp")
        out = self.scan()
        self.assertEqual(out["tmpdir"], self.env["TMPDIR"])
        self.assertEqual(self.tmpdirs(), [str(self.db / ".staging")])

    def test_a_fresh_cache_is_private_whatever_the_umask(self) -> None:
        # Nothing exists yet: the shim creates db, the lock and staging.
        for umask in (0o000, 0o002, 0o022, 0o477, 0o777):
            with self.subTest(umask=oct(umask)):
                self.setUp()
                self.log.touch()
                Path(f"{self.log}.tmpdir").touch()
                result = self.run_shim(umask=umask)
                self.assertEqual(self.calls()[:1], ["update"])
                if umask & 0o700 == 0:
                    # Under 477 and 777 the fake updater itself cannot write
                    # its database; the shim's own part is checked below.
                    self.assertEqual(result.returncode, 0, result.stderr)
                    self.assertEqual(self.calls(), ["update", "scan"])
                for path, mode in (
                    (self.db, 0o700),
                    (self.db / ".staging", 0o700),
                    (self.db.parent / "db-update.lock", 0o600),
                ):
                    self.assertEqual(stat.S_IMODE(path.lstat().st_mode), mode, path)

    def test_a_link_at_the_database_path_skips_the_refresh(self) -> None:
        real = self.db.parent / "real-db"
        real.mkdir(mode=0o700)
        self.db.symlink_to(real)
        self.stamp(3)
        result = self.run_shim()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("refresh skipped", result.stderr)
        self.assertEqual(self.calls(), ["scan"])
        self.assertFalse((real / ".staging").exists())

    def test_a_shared_writable_database_dir_skips_the_refresh(self) -> None:
        self.stamp(3)
        self.db.chmod(0o775)
        result = self.run_shim()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("refresh skipped", result.stderr)
        self.assertEqual(self.calls(), ["scan"])
        self.assertFalse((self.db / ".staging").exists())
        self.assertEqual(stat.S_IMODE(self.db.lstat().st_mode), 0o775)

    def test_old_leftovers_in_staging_are_pruned_and_fresh_ones_kept(self) -> None:
        self.stamp(3)
        staging = self.staged()
        outside = self.db.parent.parent / "outside"
        outside.mkdir()
        (outside / "keep").write_text("keep", encoding="utf-8")
        old = staging / "grype-db-download111"
        (old / "nested").mkdir(parents=True)
        (old / "nested" / "vulnerability.db").write_text("x", encoding="utf-8")
        (old / "into-outside").symlink_to(outside)
        self.age(old / "nested", 48)
        self.age(old, 48)
        old_link = staging / "old-link"
        old_link.symlink_to(outside)
        self.age(old_link, 48)
        fresh = staging / "grype-db-download222"
        fresh.mkdir()
        self.age(fresh, 1)
        result = self.run_shim()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("removed 2 download leftover(s)", result.stderr)
        self.assertEqual(self.calls(), ["update", "scan"])
        self.assertFalse(old.exists())
        self.assertFalse(old_link.is_symlink())
        self.assertTrue(fresh.is_dir())
        # Links were removed, never followed.
        self.assertEqual((outside / "keep").read_text(encoding="utf-8"), "keep")

    def test_nothing_is_pruned_without_a_due_refresh(self) -> None:
        self.stamp(0)
        staging = self.staged()
        old = staging / "grype-db-download333"
        old.mkdir()
        self.age(old, 48)
        self.scan()
        self.assertTrue(old.is_dir())

    def test_a_prune_error_still_refreshes_and_scans(self) -> None:
        self.stamp(3)
        staging = self.staged()
        old = staging / "grype-db-download444"
        old.mkdir()
        (old / "part").write_text("x", encoding="utf-8")
        self.age(old, 48)
        result = self.run_shim(
            patch="os.unlink = lambda *a, **k: (_ for _ in ()).throw(PermissionError(13, a[0]))"
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("could not remove 1 leftover(s)", result.stderr)
        self.assertEqual(self.calls(), ["update", "scan"])

    def test_a_trailing_slash_never_lets_a_linked_database_dir_through(
        self,
    ) -> None:
        for suffix in ("/", "/.", "//"):
            with self.subTest(suffix=suffix):
                self.setUp()
                real = self.db.parent / "real-db"
                (real / "6").mkdir(parents=True)
                real.chmod(0o700)
                (real / "6" / "vulnerability.db").write_text("db", encoding="utf-8")
                stale = real / "6" / "last_update_check"
                stale.write_text("stamp", encoding="utf-8")
                self.age(stale, 3)
                staging = real / ".staging"
                staging.mkdir(mode=0o700)
                old = staging / "grype-db-download1"
                old.mkdir()
                self.age(old, 48)
                self.db.symlink_to(real)
                self.env["GRYPE_DB_CACHE_DIR"] = str(self.db) + suffix
                result = self.run_shim()
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertIn("refresh skipped", result.stderr)
                self.assertEqual(self.calls(), ["scan"])
                self.assertTrue(old.is_dir())

    def test_a_dangling_link_or_file_at_the_database_path_skips_the_refresh(
        self,
    ) -> None:
        for kind in ("dangling", "file"):
            with self.subTest(kind=kind):
                self.setUp()
                if kind == "dangling":
                    self.db.symlink_to(self.db.parent / "missing")
                else:
                    self.db.write_text("not a directory", encoding="utf-8")
                result = self.run_shim()
                self.assertIn("refresh skipped", result.stderr)
                self.assertIn(str(self.db) + " cannot be opened", result.stderr)
                self.assertFalse((self.db.parent / "missing").exists())

    def test_a_relative_database_path_resolves_from_the_working_directory(
        self,
    ) -> None:
        self.env["GRYPE_DB_CACHE_DIR"] = "db"
        result = self.run_shim(cwd=self.db.parent)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.calls(), ["update", "scan"])
        self.assertTrue((self.db / ".staging").is_dir())

    def test_a_0755_database_dir_refreshes_and_0775_names_the_mode(self) -> None:
        self.stamp(3)
        self.db.chmod(0o755)
        self.scan()
        self.assertEqual(self.calls(), ["update", "scan"])
        self.stamp(3)
        self.db.chmod(0o775)
        result = self.run_shim()
        self.assertIn(
            "is writable by group or others: mode 0o775, owner uid", result.stderr
        )

    @unittest.skipIf(os.geteuid() == 0, "root can unlink inside a 0500 directory")
    def test_one_stuck_leftover_does_not_stop_the_others(self) -> None:
        self.stamp(3)
        staging = self.staged()
        stuck = staging / "grype-db-download1"
        (stuck / "ro").mkdir(parents=True)
        (stuck / "ro" / "part").write_text("x", encoding="utf-8")
        (stuck / "ro").chmod(0o500)
        self.addCleanup((stuck / "ro").chmod, 0o700)
        self.age(stuck / "ro", 48)
        self.age(stuck, 48)
        other = staging / "grype-db-download2"
        other.mkdir()
        self.age(other, 48)
        result = self.run_shim()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("removed 1 download leftover(s)", result.stderr)
        self.assertIn("could not remove 1 leftover(s)", result.stderr)
        self.assertFalse(other.exists())
        self.assertEqual(self.calls(), ["update", "scan"])

    def test_a_lock_replaced_while_waiting_skips_the_refresh(self) -> None:
        self.stamp(3)
        lock = str(self.db.parent / "db-update.lock")
        patch = (
            "import fcntl; _f = fcntl.flock; fcntl.flock = lambda fd, op: "
            f'(_f(fd, op), os.unlink({lock!r}), open({lock!r}, "w").close())[0]'
        )
        result = self.run_shim(patch=patch)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("refresh lock was replaced", result.stderr)
        self.assertEqual(self.calls(), ["scan"])

    def test_an_empty_or_parent_database_path_skips_the_refresh(self) -> None:
        work = self.db.parent / "checkout"
        staging = work / ".staging"
        staging.mkdir(parents=True)
        keep = staging / "keep"
        keep.write_text("x", encoding="utf-8")
        self.age(keep, 48)
        for value, why in (
            ("", "is empty"),
            ("..", "contains a .. segment"),
            ("./..", "contains a .. segment"),
            ("a/../..", "contains a .. segment"),
            (".", "is the checkout or one of its parents"),
            (str(work.parent), "is the checkout or one of its parents"),
        ):
            with self.subTest(value=value):
                self.env["GRYPE_DB_CACHE_DIR"] = value
                before = self.calls()
                result = self.run_shim(cwd=work)
                # The scan still runs; the fake fails it only because these
                # values hold no database.
                self.assertIn("GRYPE_DB_CACHE_DIR " + why, result.stderr)
                self.assertEqual(self.calls()[len(before) :], ["scan"])
                self.assertTrue(keep.exists())
                self.assertFalse((work.parent / "db-update.lock").exists())
                self.assertFalse((work.parent.parent / "db-update.lock").exists())

    def test_a_cache_hit_creates_and_opens_nothing(self) -> None:
        self.stamp(0)
        self.scan()
        self.assertFalse((self.db / ".staging").exists())
        self.assertFalse((self.db.parent / "db-update.lock").exists())

    def test_no_external_tools_are_needed_besides_grype(self) -> None:
        # Only grype on PATH: no mkdir or other helper is called.
        self.env["PATH"] = str(self.bin_dir)
        self.scan()
        self.assertEqual(self.calls(), ["update", "scan"])

    def test_concurrent_scans_download_once(self) -> None:
        # The failure this prevents: every concurrent scan downloading its
        # own copy of the database into the same directory.
        processes = [
            subprocess.Popen(  # nosec B603 -- argv built from plugin.yaml.
                self.argv(f"{n}/package-lock.json"),
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                env=self.env,
            )
            for n in range(6)
        ]
        for process in processes:
            process.communicate(timeout=30)
            self.assertEqual(process.returncode, 0)
        self.assertEqual(self.calls().count("update"), 1)
        self.assertEqual(self.calls().count("scan"), 6)

    def test_a_file_at_the_temp_path_skips_the_refresh_but_still_scans(self) -> None:
        self.stamp(3)
        (self.db / ".staging").write_text("not a directory", encoding="utf-8")
        result = self.run_shim()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("refresh skipped", result.stderr)
        self.assertEqual(self.calls(), ["scan"])

    def test_a_link_at_the_temp_path_skips_the_refresh_and_is_never_followed(
        self,
    ) -> None:
        self.stamp(3)
        elsewhere = self.db.parent.parent / "elsewhere"
        elsewhere.mkdir()
        old = elsewhere / "grype-db-download1"
        old.write_text("partial", encoding="utf-8")
        self.age(old, 48)
        (self.db / ".staging").symlink_to(elsewhere)
        result = self.run_shim()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("refresh skipped", result.stderr)
        self.assertEqual(self.calls(), ["scan"])
        # Neither written to nor pruned through the link.
        self.assertEqual([p.name for p in elsewhere.iterdir()], [old.name])

    def test_a_dangling_link_at_the_temp_path_skips_the_refresh(self) -> None:
        self.stamp(3)
        (self.db / ".staging").symlink_to(self.db.parent / "missing")
        result = self.run_shim()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("refresh skipped", result.stderr)
        self.assertEqual(self.calls(), ["scan"])
        self.assertFalse((self.db.parent / "missing").exists())

    def test_a_fresh_runner_bootstraps_its_cache(self) -> None:
        # No grype-shared yet: the refresh creates it, as before this change.
        self.db.parent.rmdir()
        self.scan()
        self.assertEqual(self.calls(), ["update", "scan"])
        self.assertEqual(self.tmpdirs(), [str(self.db / ".staging")])

    def test_a_refresh_error_never_stops_the_scan(self) -> None:
        self.stamp(3)
        # A directory where the lock file should be makes open() fail.
        (self.db.parent / "db-update.lock").mkdir()
        result = self.run_shim()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("database refresh skipped", result.stderr)
        self.assertEqual(self.calls(), ["scan"])

    def test_a_failed_refresh_is_reported(self) -> None:
        self.stamp(3)
        self.env["FAKE_GRYPE_UPDATE_FAILS"] = "1"
        self.env["FAKE_GRYPE_UPDATE_SECONDS"] = "0"
        result = self.run_shim()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("refresh failed with exit code 1", result.stderr)

    def test_a_failed_refresh_still_scans_with_the_database_it_has(self) -> None:
        self.stamp(3)
        self.env["FAKE_GRYPE_UPDATE_FAILS"] = "1"
        self.env["FAKE_GRYPE_UPDATE_SECONDS"] = "0"
        out = self.scan()
        self.assertEqual(self.calls(), ["update", "scan"])
        self.assertEqual(out["auto_update"], "false")

    def located(self, target: str, *results: dict) -> subprocess.CompletedProcess:
        self.stamp(hours_ago=0.1)
        self.env["FAKE_GRYPE_RESULTS"] = json.dumps(results)
        return self.run_shim(target)

    def test_findings_name_the_scanned_file(self) -> None:
        # grype names a file it scans "/<basename>", which Trunk looks for at the
        # root of the disk, does not find, and drops: the check then passes.
        for target, uri in (
            ("package-lock.json", "/package-lock.json"),
            ("sub/dir/uv.lock", "/uv.lock"),
            ("with space/Cargo.lock", "/Cargo.lock"),
            ("sub/uv.lock", "sub/uv.lock"),  # should grype ever get it right
        ):
            with self.subTest(target=target, uri=uri):
                result = self.located(shlex.quote(target), finding(uri), finding(uri))
                self.assertEqual(result.returncode, 0, result.stderr)
                # Only the path changes: every finding and its level is kept.
                self.assertEqual(
                    json.loads(result.stdout)["runs"][0]["results"],
                    [finding(target)] * 2,
                )

    def test_a_finding_that_maps_to_no_file_fails_the_scan(self) -> None:
        good = finding("/uv.lock")
        for bad in (
            finding("/other.lock"),
            finding("/sub/uv.lock"),
            finding(""),
            {"ruleId": "GHSA-test"},
            {"ruleId": "GHSA-test", "locations": []},
            {"ruleId": "GHSA-test", "locations": [{}]},
        ):
            with self.subTest(bad=bad):
                result = self.located("sub/uv.lock", good, bad)
                self.assertNotEqual(result.returncode, 0)
                self.assertIn("GHSA-test", result.stderr)
                self.assertIn("sub/uv.lock", result.stderr)

    def test_a_report_without_results_fails_the_scan(self) -> None:
        # In SARIF, no list at all means nothing was scanned; a clean scan has [].
        self.stamp(hours_ago=0.1)
        self.env["FAKE_GRYPE_RESULTS"] = "null"
        result = self.run_shim("sub/uv.lock")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("no results for sub/uv.lock", result.stderr)
        self.env["FAKE_GRYPE_RUNS"] = "0"
        result = self.located("sub/uv.lock")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("no results for sub/uv.lock", result.stderr)
        self.env["FAKE_GRYPE_RUNS"] = "1"
        self.assertEqual(self.located("sub/uv.lock").returncode, 0)

    def test_a_failed_scan_keeps_its_exit_code(self) -> None:
        self.env["FAKE_GRYPE_SCAN_EXIT"] = "2"
        self.assertEqual(self.located("uv.lock").returncode, 2)


# Lock files with old packages that have published advisories, one per ecosystem.
VULNERABLE = {
    "package-lock.json": json.dumps(
        {
            "name": "probe",
            "version": "1.0.0",
            "lockfileVersion": 3,
            "packages": {
                "": {"name": "probe", "dependencies": {"lodash": "4.17.15"}},
                "node_modules/lodash": {"version": "4.17.15"},
            },
        },
        indent=2,
    ),
    "Cargo.lock": """\
version = 3

[[package]]
name = "time"
version = "0.1.43"
source = "registry+https://github.com/rust-lang/crates.io-index"
""",
    "uv.lock": """\
version = 1
requires-python = ">=3.12"

[[package]]
name = "jinja2"
version = "2.10"
source = { registry = "https://pypi.org/simple" }
""",
}


GRYPE_DB = os.environ.get("TRUNK_PLUGINS_GRYPE_DB")


@unittest.skipUnless(GRYPE_DB, "needs Trunk and TRUNK_PLUGINS_GRYPE_DB")
class GrypeTrunkTests(unittest.TestCase):
    """The real `trunk check` and grype, with this checkout's plugin.yaml.

    TRUNK_PLUGINS_GRYPE_DB names a grype database directory, such as
    ~/.cache/grype-shared/db. grype never opens it: some releases rewrite the
    database they open, and one stopped halfway leaves it unusable for every
    repository. The test makes its own copy, about 4 GB, and deletes it after.
    That copy is reached through a link, which the refresh refuses to follow,
    so nothing is downloaded.
    """

    def setUp(self) -> None:
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        root = Path(directory.name).resolve()
        cache = root / "home" / ".cache"
        (cache / "grype-shared").mkdir(parents=True)
        real = Path.home() / ".cache"
        shutil.copytree(Path(GRYPE_DB) / "6", root / "db" / "6")
        (cache / "grype-shared" / "db").symlink_to(root / "db")
        (cache / "trunk").symlink_to(real / "trunk")
        self.repo = root / "repo"
        (self.repo / ".trunk").mkdir(parents=True)
        (self.repo / ".trunk" / "trunk.yaml").write_text(
            f"""\
version: 0.1
cli:
  version: 1.29.0
plugins:
  sources:
    - id: trunk
      ref: v1.11.0
      uri: https://github.com/trunk-io/plugins
    - id: critical-mass
      local: {ROOT}
lint:
  enabled:
    - grype@0.122.1
""",
            encoding="utf-8",
        )
        self.env = {
            "HOME": str(root / "home"),
            "PATH": os.environ["PATH"],
            "GIT_CONFIG_GLOBAL": os.devnull,
        }
        self.git("init", "-q")
        self.commit()
        self.addCleanup(self.trunk, "daemon", "shutdown")

    def git(self, *args: str) -> None:
        identity = ["-c", "user.name=t", "-c", "user.email=t@example.invalid"]
        subprocess.run(  # nosec B603 B607 -- fixed argv in a temporary repository.
            ["git", *identity, *args], cwd=self.repo, env=self.env, check=True
        )

    def commit(self) -> None:
        self.git("add", "-A")
        self.git("commit", "-qm", "probe")

    def check(self, *args: str) -> subprocess.CompletedProcess:
        return self.trunk("check", "--ci", "--no-fix", "--color=false", *args)

    def trunk(self, *args: str) -> subprocess.CompletedProcess:
        return subprocess.run(  # nosec B603 B607 -- fixed argv.
            ["trunk", *args],
            cwd=self.repo,
            env=self.env,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            check=False,
            timeout=600,
        )

    def test_a_clean_lock_file_passes(self) -> None:
        clean = {"name": "probe", "version": "1.0.0", "lockfileVersion": 3}
        clean["packages"] = {"": {"name": "probe", "version": "1.0.0"}}
        lock = self.repo / "package-lock.json"
        lock.write_text(json.dumps(clean), encoding="utf-8")
        self.git("add", "-A")
        result = self.check("--all")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("No issues", result.stdout)

    def test_known_vulnerable_lock_files_fail_the_check(self) -> None:
        for folder in (self.repo, self.repo / "sub" / "dir"):
            folder.mkdir(parents=True, exist_ok=True)
            for name, text in VULNERABLE.items():
                (folder / name).write_text(text, encoding="utf-8")
        self.git("add", "-A")

        locks = {
            f"{folder}{name}" for folder in ("", "sub/dir/") for name in VULNERABLE
        }

        with self.subTest("--all"):
            self.assert_reported(self.check("--all"), locks)
        with self.subTest("changed files"):
            self.assert_reported(self.check("--upstream=HEAD"), locks)

        # Trunk scans the base version of a changed file too, and subtracts what
        # it finds there. That works only if both scans name the same path.
        self.commit()
        lock = self.repo / "sub" / "dir" / "Cargo.lock"
        lock.write_text("# touched\n" + VULNERABLE["Cargo.lock"], encoding="utf-8")
        with self.subTest("existing issues"):
            result = self.check("--upstream=HEAD")
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            self.assertIn("1 existing issue", result.stdout)

    def assert_reported(
        self, result: subprocess.CompletedProcess, locks: set[str]
    ) -> None:
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertEqual(set(re.findall(r"(?m)^(\S+):1:1$", result.stdout)), locks)
        for advisory, name in (
            ("GHSA-35jh-r3h4-6jhm", "package-lock.json"),
            ("GHSA-wcg3-cvx6-7396", "Cargo.lock"),
            ("GHSA-462w-v97r-4m45", "uv.lock"),
        ):
            expected = sum(Path(lock).name == name for lock in locks)
            self.assertEqual(result.stdout.count(advisory), expected)


def oxipng_downloads() -> list[dict[str, str]]:
    """The oxipng download entries, each as a flat key/value mapping."""
    section = PLUGIN.split("  downloads:\n    - name: oxipng\n", 1)[1]
    section = section.split("\n\n", 1)[0]
    entries: list[dict[str, str]] = []
    for line in section.splitlines():
        stripped = line.strip()
        if stripped.startswith("- "):
            entries.append({})
            stripped = stripped[2:]
        if ":" in stripped and entries:
            key, value = stripped.split(":", 1)
            entries[-1][key.strip()] = value.strip().strip('"')
    return entries


class OxipngDownloadTests(unittest.TestCase):
    """Each platform must fetch a binary built for its own CPU."""

    def url_for(self, os_name: str, cpu: str) -> str:
        matches = [
            entry["url"]
            for entry in oxipng_downloads()
            if entry.get("os") == os_name and entry.get("cpu", cpu) == cpu
        ]
        self.assertTrue(matches, f"no oxipng download for {os_name}/{cpu}")
        return matches[0]

    def test_apple_silicon_fetches_the_arm64_build(self) -> None:
        # The x86_64 build cannot start on an Apple Silicon runner without
        # Rosetta: "execve failed: Bad CPU type in executable".
        self.assertIn("aarch64-apple-darwin", self.url_for("macos", "arm_64"))

    def test_intel_macs_keep_the_x86_64_build(self) -> None:
        self.assertIn("x86_64-apple-darwin", self.url_for("macos", "x86_64"))

    def test_linux_is_mapped_per_cpu(self) -> None:
        self.assertIn("x86_64-unknown-linux-musl", self.url_for("linux", "x86_64"))
        self.assertIn("aarch64-unknown-linux-musl", self.url_for("linux", "arm_64"))

    def test_every_macos_entry_names_its_cpu(self) -> None:
        # An entry without `cpu` matches every CPU, which is how upstream's
        # single macOS entry handed Apple Silicon the Intel binary.
        for entry in oxipng_downloads():
            if entry.get("os") == "macos":
                self.assertIn("cpu", entry)


class OxlintFormatterTests(unittest.TestCase):
    """Prettier is the fleet JavaScript formatter; oxlint only lints."""

    def section(self) -> str:
        return definition("oxlint")

    def test_the_oxfmt_command_is_disabled(self) -> None:
        fmt = self.section().split("        - name: format\n", 1)[1]
        self.assertIn("run: oxfmt --write ${target}", fmt)
        self.assertIn("formatter: true", fmt)
        self.assertIn("enabled: false", fmt)

    def test_the_lint_command_is_restated_and_still_enabled(self) -> None:
        lint = (
            self.section()
            .split("        - name: lint\n", 1)[1]
            .split("        - name: format\n", 1)[0]
        )
        self.assertIn("run: oxlint --format sarif ${target}", lint)
        self.assertNotIn("enabled: false", lint)

    def test_oxfmt_is_no_longer_a_required_tool(self) -> None:
        # Upstream declares `tools: [oxfmt]`; with the formatter off nothing
        # runs it. The restated sequence names oxlint's own tool and is not
        # empty: Trunk treats `tools: []` as absent and keeps upstream's oxfmt.
        self.assertRegex(self.section(), r"(?m)^      tools: \[oxlint\]$")
        self.assertNotIn("tools: [oxfmt]", self.section())


class RuffFormatterTests(unittest.TestCase):
    """Ruff formats Python in place of black; its formatter does not sort imports."""

    def section(self) -> str:
        return definition("ruff")

    def test_the_format_command_is_enabled(self) -> None:
        commands = self.section().split("      commands:\n", 1)[1]
        self.assertEqual(
            [line.strip() for line in commands.strip().splitlines()],
            ["- name: format", "enabled: true"],
        )

    def test_the_lint_commands_are_left_to_upstream(self) -> None:
        # Trunk merges commands on [name, version, platforms]. Restating the
        # lint commands would also restate their `${cwd}/ruff_to_sarif.py`
        # parser, which could then resolve against this repository, where the
        # script does not exist.
        self.assertNotIn("name: lint", self.section())
        configuration = [
            line for line in PLUGIN.splitlines() if not line.lstrip().startswith("#")
        ]
        self.assertFalse([line for line in configuration if "ruff_to_sarif" in line])


class TrufflehogResultsTests(unittest.TestCase):
    """trufflehog reports unverified secrets too, through upstream's parser."""

    def test_trufflehog_git_is_left_to_upstream(self) -> None:
        self.assertNotIn("- name: trufflehog-git", PLUGIN)

    def section(self) -> str:
        return definition("trufflehog")

    def configuration(self) -> list[str]:
        return [
            line
            for line in self.section().splitlines()
            if line.strip() and not line.lstrip().startswith("#")
        ]

    def run_line(self) -> str:
        # The folded (`>-`) scalar, joined as YAML joins it: with spaces.
        lines = self.section().split("          run: >-\n", 1)[1].splitlines()
        folded = [line.strip() for line in lines if line.startswith(" " * 12)]
        return " ".join(folded)

    def test_unverified_and_unknown_results_are_reported(self) -> None:
        argv = self.run_line().split()
        self.assertEqual(argv[:2], ["trufflehog", "filesystem"])
        self.assertIn("--results=verified,unverified,unknown", argv)
        self.assertNotIn("--only-verified", argv)

    def test_upstream_output_and_failure_flags_are_kept(self) -> None:
        # The parser reads JSON lines; --fail exits 183 on a finding, which
        # upstream lists among its success codes.
        argv = self.run_line().split()
        for flag in ("--json", "--fail", "--no-update"):
            self.assertIn(flag, argv)
        self.assertEqual(argv[-1], "${target}")

    def test_only_run_is_named_on_upstream_lint_command(self) -> None:
        # Trunk merges commands on [name, version, platforms]: no version or
        # platforms, so the override lands on upstream's command.
        self.assertEqual(
            [line.strip() for line in self.configuration()],
            [
                "commands:",
                "- name: lint",
                "run: >-",
                "trufflehog filesystem --json --fail",
                "--results=verified,unverified,unknown --no-update ${target}",
            ],
        )

    def test_upstream_parser_is_not_restated(self) -> None:
        # Upstream's parser runs a script beside upstream's plugin.yaml.
        # A copy here could resolve against this repository instead.
        for line in self.configuration():
            for word in ("parser", "_to_sarif", "${plugin}", "${cwd}"):
                self.assertNotIn(word, line)

    def test_the_override_and_its_comment_fit_in_80_columns(self) -> None:
        start = PLUGIN.index("    # trufflehog reports every secret")
        text = PLUGIN[start:].split("\n    - name: trufflehog\n", 1)[0]
        for line in [*text.splitlines(), *self.section().splitlines()]:
            self.assertLessEqual(len(line), 80, line)


if __name__ == "__main__":
    unittest.main()
