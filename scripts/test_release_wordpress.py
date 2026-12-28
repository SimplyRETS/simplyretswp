"""Offline release tests: disposable Git/SVN repositories, never WordPress.org."""

import contextlib
import importlib.util
import io
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest import mock


spec = importlib.util.spec_from_file_location(
    "release_wordpress", Path(__file__).with_name("release-wordpress.py"))
release = importlib.util.module_from_spec(spec)
spec.loader.exec_module(release)

BLUEPRINT = b'{"landingPage":"/demo/","steps":[]}\n'


class BlueprintReleaseTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="simplyrets-release-test-")
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.repo = self.root / "git"
        self.repo.mkdir()
        self.cmd("git", "init", "--initial-branch=master", str(self.repo))
        self.git("config", "user.name", "Release fixture")
        self.git("config", "user.email", "fixture@example.invalid")
        # This setting applies only to the disposable fixture repository.
        self.git("config", "commit.gpgsign", "false")
        self.write_version("1.0.0")
        self.commit("Initial fixture", "v1.0.0")
        self.svn_repo = self.root / "svn-repository"
        self.cmd("svnadmin", "create", str(self.svn_repo))
        self.svn_url = self.svn_repo.as_uri()
        self.checkout = self.root / "svn-checkout"

    def cmd(self, *args):
        return subprocess.check_output(args, stderr=subprocess.PIPE)

    def git(self, *args):
        return self.cmd("git", "-C", str(self.repo), *args)

    def write_version(self, version):
        src = self.repo / "src"
        src.mkdir(exist_ok=True)
        (src / "simply-rets.php").write_text(
            "<?php\n/*\nVersion: " + version + "\n*/\n"
            'const SIMPLYRETSWP_VERSION = "v' + version + '";\n')
        (src / "readme.txt").write_text(
            "Stable tag: " + version + "\n\n= " + version + " =\nFixture\n")

    def commit(self, message, tag):
        self.git("add", ".")
        self.git("commit", "-m", message)
        self.git("tag", tag)

    def setup_release(self, blueprint=BLUEPRINT, existing=None, assets=True):
        seed = self.root / "svn-seed"
        (seed / "trunk/vendor").mkdir(parents=True)
        (seed / "tags").mkdir()
        for path in (self.repo / "src").iterdir():
            (seed / "trunk" / path.name).write_bytes(path.read_bytes())
        (seed / "trunk/vendor/autoload.php").write_bytes(b"<?php // fixture\n")
        if assets:
            (seed / "assets").mkdir()
            (seed / "assets/banner.png").write_bytes(b"existing SVN-only banner")
        if existing is not None:
            path = seed / release.BLUEPRINT_PATH
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(existing)
        self.cmd("svn", "import", str(seed), self.svn_url, "-m", "Seed fixture")
        self.cmd("svn", "checkout", self.svn_url, str(self.checkout))
        self.write_version("1.1.0")
        if blueprint is not None:
            path = self.repo / release.BLUEPRINT_PATH
            path.parent.mkdir(parents=True)
            path.write_bytes(blueprint)
        self.commit("New fixture", "v1.1.0")

    def invoke(self, mode="--prepare"):
        args = ["release-wordpress.py", "v1.0.0", "v1.1.0", mode,
                "--git-dir", str(self.repo), "--svn-dir", str(self.checkout)]
        output = io.StringIO()
        with mock.patch.object(release, "SVN_URL", self.svn_url), \
                mock.patch.object(sys, "argv", args), contextlib.redirect_stdout(output):
            release.main()
        return output.getvalue()

    def test_dry_run_reports_blueprint_without_writes(self):
        self.setup_release()
        before = release.tree_contents(self.checkout)
        self.assertIn("A " + release.BLUEPRINT_PATH, self.invoke("--dry-run"))
        self.assertEqual(before, release.tree_contents(self.checkout))
        self.assertEqual(b"", self.cmd("svn", "status", str(self.checkout)))

    def test_prepare_uses_tagged_blueprint_and_preserves_images(self):
        self.setup_release()
        (self.repo / release.BLUEPRINT_PATH).write_bytes(b"uncommitted edit")
        output = self.invoke()
        self.assertEqual(BLUEPRINT, (self.checkout / release.BLUEPRINT_PATH).read_bytes())
        self.assertEqual(b"existing SVN-only banner",
                         (self.checkout / "assets/banner.png").read_bytes())
        self.assertIn("trunk tags/1.1.0 assets", output)
        self.assertFalse((self.checkout / "trunk" / release.BLUEPRINT_PATH).exists())
        self.assertFalse((self.checkout / "tags/1.1.0" / release.BLUEPRINT_PATH).exists())
        self.assertEqual(b"1\n", self.cmd("svnlook", "youngest", str(self.svn_repo)))

    def test_prepare_creates_missing_assets_directory(self):
        self.setup_release(assets=False)
        self.invoke()
        self.assertEqual(BLUEPRINT, (self.checkout / release.BLUEPRINT_PATH).read_bytes())

    def test_prepare_updates_existing_blueprint(self):
        self.setup_release(existing=b'{"steps":[]}\n')
        self.assertIn("M " + release.BLUEPRINT_PATH, self.invoke())
        self.assertEqual(BLUEPRINT, (self.checkout / release.BLUEPRINT_PATH).read_bytes())

    def test_unchanged_blueprint_does_not_add_asset_commit_target(self):
        self.setup_release(existing=BLUEPRINT)
        self.assertNotIn("trunk tags/1.1.0 assets", self.invoke())
        self.assertEqual(b"", self.cmd("svn", "status", str(self.checkout / "assets")))

    def test_absent_blueprint_preserves_existing_svn_preview(self):
        self.setup_release(blueprint=None, existing=BLUEPRINT)
        self.invoke()
        self.assertEqual(BLUEPRINT, (self.checkout / release.BLUEPRINT_PATH).read_bytes())
        self.assertEqual(b"", self.cmd("svn", "status", str(self.checkout / "assets")))

    def test_invalid_json_stops_before_staging(self):
        self.setup_release(blueprint=b"not json")
        with self.assertRaises(ValueError):
            self.invoke()
        self.assertEqual(b"", self.cmd("svn", "status", str(self.checkout)))

    def test_symlink_destination_stops_before_staging(self):
        self.setup_release()
        (self.checkout / "assets/blueprints").symlink_to(self.repo, target_is_directory=True)
        with self.assertRaises(RuntimeError):
            self.invoke()
        self.assertFalse((self.checkout / "tags/1.1.0").exists())

    def test_unrelated_asset_edits_block_publication(self):
        self.setup_release()
        self.invoke()
        (self.checkout / "assets/banner.png").write_bytes(b"unexpected edit")
        with self.assertRaisesRegex(RuntimeError, "Unexpected SVN change"):
            release.verify_changes(self.checkout, ["readme.txt", "simply-rets.php"], [],
                                   "1.1.0", [release.BLUEPRINT_PATH])
        with self.assertRaisesRegex(RuntimeError, "Unexpected listing asset"):
            release.verify_listing_assets(self.checkout, {
                "banner.png": b"existing SVN-only banner",
                "blueprints/blueprint.json": BLUEPRINT})

    def test_publish_command_includes_new_asset_parents_without_committing(self):
        self.setup_release(assets=False)
        original_run = release.run
        commits = []

        def intercept(*args, **kwargs):
            if args[:2] == ("svn", "help"):
                return b"--password-from-stdin"
            if args[:2] == ("svn", "commit"):
                commits.append(args)
                return b"Fixture: commit intercepted; nothing published.\n"
            return original_run(*args, **kwargs)

        with mock.patch.object(release, "run", intercept), \
                mock.patch.object(sys.stdin, "isatty", return_value=True), \
                mock.patch("builtins.input", return_value="v1.1.0"), \
                mock.patch.dict("os.environ", {"WP_SVN_PASSWORD": "fixture-password"}):
            self.invoke("--publish")
        self.assertEqual(1, len(commits))
        self.assertEqual(("trunk", "tags/1.1.0", "assets"), commits[0][2:5])
        self.assertEqual(b"1\n", self.cmd("svnlook", "youngest", str(self.svn_repo)))


if __name__ == "__main__":
    unittest.main()
