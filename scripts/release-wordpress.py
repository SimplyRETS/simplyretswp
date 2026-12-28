#!/usr/bin/env python3
"""Stage a tagged Git release in WordPress SVN; default to a read-only plan."""

import argparse
import getpass
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import xml.etree.ElementTree as ET


SVN_URL = "https://plugins.svn.wordpress.org/simply-rets"
VERSION = r"(0|[1-9][0-9]*)(\.(0|[1-9][0-9]*))+"
RELEASE_EXCLUDES = ("tests", "phpunit.xml")
BLUEPRINT_PATH = "assets/blueprints/blueprint.json"


def within(path, root):
    return path == root or path.startswith(root + "/")


def excluded(path):
    # Paths are relative to src/ or SVN trunk, not to vendor/ subdirectories.
    return any(within(path, root) for root in RELEASE_EXCLUDES)


def fail(message):
    raise RuntimeError(message)


def run(*args, cwd=None, input_data=None):
    # Never use a shell or put credentials in command arguments or error output.
    env = os.environ.copy()
    env.pop("WP_SVN_PASSWORD", None)
    result = subprocess.run(args, cwd=cwd, input=input_data,
                            stdout=subprocess.PIPE, stderr=subprocess.PIPE, env=env)
    if result.returncode:
        detail = result.stderr.decode(errors="replace").strip()
        password = os.environ.get("WP_SVN_PASSWORD")
        if password:
            detail = detail.replace(password, "[redacted]")
        if input_data:
            detail = detail.replace(input_data.decode().strip(), "[redacted]")
        fail("{} failed: {}".format(args[0], detail))
    return result.stdout


def xml(*args, cwd=None):
    return ET.fromstring(run(*args, cwd=cwd))


def git(repo, *args):
    return run("git", "-C", str(repo), *args)


def tag_commit(repo, tag):
    if not re.fullmatch("v" + VERSION, tag):
        fail("Expected a numeric version tag such as v3.3.0: " + tag)
    return git(repo, "rev-parse", "--verify", "refs/tags/{}^{{commit}}".format(tag)).strip().decode()


def manifest(repo, commit):
    files = {}
    for record in git(repo, "ls-tree", "-rz", commit, "--", "src/").split(b"\0"):
        if not record:
            continue
        metadata, raw_path = record.split(b"\t", 1)
        mode, kind, oid = metadata.decode().split()
        path = raw_path.decode("utf-8")
        relative = path[len("src/"):]
        if excluded(relative):
            continue
        if (kind != "blob" or mode not in ("100644", "100755")
                or any(part in ("", ".", "..", ".svn") for part in relative.split("/"))
                or any(char in relative for char in "@\r\n")):
            fail("Unsupported release path or file type: " + path)
        files[relative] = (mode, oid)
    if not files:
        fail("The tag contains no plugin files under src/.")
    return files


def blob(repo, record):
    return git(repo, "cat-file", "blob", record[1])


def listing_assets(repo, commit):
    # Only this public preview file is managed; other listing assets stay in SVN.
    entry = git(repo, "ls-tree", "-z", commit, "--", BLUEPRINT_PATH).rstrip(b"\0")
    if not entry:
        return {}
    metadata, raw_path = entry.split(b"\t", 1)
    mode, kind, oid = metadata.decode().split()
    if raw_path.decode("utf-8") != BLUEPRINT_PATH or kind != "blob" or mode != "100644":
        fail("The Playground blueprint must be a regular, non-executable JSON file.")
    record = (mode, oid)
    if not isinstance(json.loads(blob(repo, record).decode("utf-8")), dict):
        fail("The Playground blueprint must contain a JSON object.")
    return {BLUEPRINT_PATH: record}


def readme_metadata(readme, version, label):
    matches = re.findall(r"^Stable tag:\s*(\S+)\s*$", readme, re.MULTILINE)
    if matches != [version]:
        fail("{} Stable tag must be {}.".format(label, version))
    if not re.search(r"^=\s*" + re.escape(version) + r"\s*=\s*$", readme, re.MULTILINE):
        fail("{} needs a changelog section for {}.".format(label, version))


def metadata(repo, files, version):
    php = blob(repo, files["simply-rets.php"]).decode("utf-8")
    checks = (
        (php, r"^Version:\s*(\S+)\s*$", version, "plugin header"),
        (php, r"^const SIMPLYRETSWP_VERSION\s*=\s*['\"]([^'\"]+)['\"]\s*;",
         "v" + version, "SIMPLYRETSWP_VERSION"),
    )
    for content, pattern, expected, label in checks:
        matches = re.findall(pattern, content, re.MULTILINE)
        if matches != [expected]:
            fail("{} must be {} in the selected tag.".format(label, expected))
    readme_metadata(blob(repo, files["readme.txt"]).decode("utf-8"), version, "Tagged readme")


def safe_path(root, relative):
    target = root / relative
    for path in (target, *target.parents):
        if path == root.parent:
            break
        if path.is_symlink():
            fail("Refusing to follow a symlink: " + str(path))
    return target


def statuses(checkout):
    tree = xml("svn", "status", "--xml", "--verbose", "--no-ignore", ".", cwd=checkout)
    entries = []
    for entry in tree.findall(".//entry"):
        status = entry.find("wc-status")
        if (status.get("switched") == "true" or status.get("tree-conflicted") == "true"
                or status.get("wc-locked") == "true"):
            fail("Switched, conflicted, or locked SVN path: " + entry.get("path"))
        entries.append((entry.get("path"), status.get("item"), status.get("props")))
    return entries


def clean_checkout(checkout):
    dirty = [(path, item, props) for path, item, props in statuses(checkout)
             if item not in ("normal", "none") or props not in ("normal", "none")]
    if dirty:
        fail("SVN checkout must be clean, including ignored files: " + repr(dirty))


def check_checkout(checkout, include_assets=False):
    info = xml("svn", "info", "--xml", str(checkout)).find("entry")
    if info.findtext("url").rstrip("/") != SVN_URL:
        fail("SVN checkout must point to " + SVN_URL)
    if Path(info.findtext("wc-info/wcroot-abspath")).resolve() != checkout:
        fail("WP_SVN_DIR must be the SVN working-copy root.")
    directories = ["trunk", "tags"]
    if include_assets and safe_path(checkout, "assets").exists():
        directories.append("assets")
    for name in directories:
        path = safe_path(checkout, name)
        if not path.is_dir():
            fail("Missing SVN directory: " + str(path))
        node = xml("svn", "info", "--xml", str(path)).find("entry")
        if node.findtext("wc-info/depth") != "infinity":
            fail("A full-depth SVN checkout is required: " + str(path))
    externals = xml("svn", "propget", "svn:externals", "--xml", "-R", str(checkout))
    if externals.findall(".//property"):
        fail("SVN externals are unsupported for a release checkout.")
    clean_checkout(checkout)


def verify_files(repo, files, root):
    mismatches = []
    for relative, record in files.items():
        path = safe_path(root, relative)
        if not path.is_file() or path.read_bytes() != blob(repo, record):
            mismatches.append(relative)
    if mismatches:
        fail("Files do not match the Git tag in {}: {}".format(root, ", ".join(mismatches)))


def verify_previous_release(repo, files, root, version):
    # WordPress permits readme corrections without releasing new plugin code.
    # Keep all other included files strict, including Composer manifests.
    verify_files(repo, {path: record for path, record in files.items()
                        if path != "readme.txt"}, root)
    path = safe_path(root, "readme.txt")
    if not path.is_file():
        fail("SVN trunk is missing readme.txt.")
    readme = path.read_bytes()
    readme_metadata(readme.decode("utf-8"), version, "SVN trunk readme")
    return readme != blob(repo, files["readme.txt"])


def tree_contents(root):
    result = {}
    for path in root.rglob("*"):
        if path.is_symlink():
            fail("Symlinks are unsupported in the release tree: " + str(path))
        if path.is_file():
            result[path.relative_to(root).as_posix()] = path.read_bytes()
    return result


def verify_release_tree(root, expected):
    for relative in RELEASE_EXCLUDES:
        if safe_path(root, relative).exists():
            fail("Excluded development path remains in {}: {}. Nothing was committed.".format(root, relative))
    if tree_contents(root) != expected:
        fail("Unexpected release contents in {}; nothing was committed.".format(root))


def verify_changes(checkout, changed, deleted, version, listing_changed=()):
    externals = xml("svn", "propget", "svn:externals", "--xml", "-R", str(checkout))
    if externals.findall(".//property"):
        fail("SVN externals appeared during preparation; nothing was committed.")
    allowed = {"trunk/" + path for path in deleted + changed}
    allowed.update(listing_changed)
    for relative in ["trunk/" + path for path in changed] + list(listing_changed):
        for parent in Path(relative).parents:
            allowed.add(parent.as_posix())
    for path, item, props in statuses(checkout):
        if item in ("normal", "none") and props in ("normal", "none"):
            continue
        deleted_child = item == "deleted" and any(within(path, "trunk/" + root) for root in deleted)
        if ((path not in allowed and not deleted_child and path != "tags/" + version
             and not path.startswith("tags/" + version + "/"))
                or item not in ("modified", "added", "deleted")
                or (props not in ("none", "normal")
                    and not (item == "added" and props == "modified"))):
            fail("Unexpected SVN change: {} ({}, {}). Nothing was committed.".format(path, item, props))


def verify_listing_assets(checkout, expected):
    if expected is not None and tree_contents(safe_path(checkout, "assets")) != expected:
        fail("Unexpected listing asset contents; nothing was committed.")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("previous_tag", help="Last SVN release, e.g. v3.2.9")
    parser.add_argument("current_tag", help="Release to publish, e.g. v3.3.0")
    parser.add_argument("--svn-dir", default=os.environ.get("WP_SVN_DIR"))
    parser.add_argument("--git-dir", default=os.environ.get("WP_GIT_DIR", str(Path(__file__).resolve().parent.parent)))
    parser.add_argument("--username", default=os.environ.get("WP_SVN_USERNAME", "SimplyRETS"))
    modes = parser.add_mutually_exclusive_group()
    modes.add_argument("--dry-run", action="store_true", help="Read-only plan (default); no network access")
    modes.add_argument("--prepare", action="store_true", help="Update and stage SVN locally; never commit")
    modes.add_argument("--publish", action="store_true", help="Update, stage, review, then confirm SVN commit")
    args = parser.parse_args()
    if not args.svn_dir:
        fail("Set WP_SVN_DIR or pass --svn-dir.")
    repo = Path(args.git_dir).expanduser().resolve()
    checkout = Path(args.svn_dir).expanduser().resolve()
    previous = tag_commit(repo, args.previous_tag)
    current = tag_commit(repo, args.current_tag)
    old_version, version = args.previous_tag[1:], args.current_tag[1:]
    if tuple(map(int, version.split("."))) <= tuple(map(int, old_version.split("."))):
        fail("The new version must be greater than the previous version.")
    git(repo, "merge-base", "--is-ancestor", previous, current)
    git(repo, "merge-base", "--is-ancestor", current, "refs/heads/master")
    old, new = manifest(repo, previous), manifest(repo, current)
    listing = listing_assets(repo, current)
    metadata(repo, old, old_version)
    metadata(repo, new, version)
    for path in set(old) & set(new):
        if old[path][0] != new[path][0]:
            fail("Git file mode changed for {}. Review SVN executable properties manually before releasing.".format(path))
    for name in ("composer.json", "composer.lock"):
        if old.get(name) != new.get(name):
            fail("{} changed. Build and validate production vendor dependencies before using this incremental release script.".format(name))
    check_checkout(checkout, bool(listing))
    if args.publish and not sys.stdin.isatty():
        fail("--publish requires an interactive terminal for final review and confirmation.")
    if args.prepare or args.publish:
        print(run("svn", "update", str(checkout)).decode(), end="")
        check_checkout(checkout, bool(listing))
    trunk = checkout / "trunk"
    tag = safe_path(checkout, "tags/" + version)
    if tag.exists():
        fail("SVN tag already exists; published releases must not be overwritten: " + str(tag))
    corrected_readme = verify_previous_release(repo, old, trunk, old_version)
    if not safe_path(trunk, "vendor/autoload.php").is_file():
        fail("SVN trunk is missing the required vendor/autoload.php.")
    before = tree_contents(trunk)
    cleanup = {path for path in RELEASE_EXCLUDES if safe_path(trunk, path).exists()}
    deleted = sorted((set(old) - set(new)) | cleanup)
    # Always take the new tag's readme, even when SVN had post-release edits.
    changed = sorted(path for path in new if path == "readme.txt" or old.get(path) != new[path])
    # Do not overwrite an SVN-only file when Git adds a path with the same name.
    for path in changed:
        if path not in old and safe_path(trunk, path).exists():
            fail("New Git path collides with an existing SVN-only path: " + path)
    for path in deleted + changed:
        safe_path(trunk, path)
    assets_expected = tree_contents(safe_path(checkout, "assets")) if listing else None
    listing_changed = []
    for relative, record in listing.items():
        path = safe_path(checkout, relative)
        if path.exists() and not path.is_file():
            fail("Listing asset destination is not a file: " + relative)
        if not path.exists() or path.read_bytes() != blob(repo, record):
            listing_changed.append(relative)
        assets_expected[relative[len("assets/"):]] = blob(repo, record)
    svn_targets = ["trunk", "tags/" + version] + (["assets"] if listing_changed else [])
    print("Release {} -> {} from Git commit {}".format(args.previous_tag, args.current_tag, current))
    if corrected_readme:
        print("Note: SVN readme.txt differs from the previous Git tag. The new release will use the selected Git tag's readme.txt.")
    print("Release excludes tests/ and phpunit.xml; existing SVN copies will be removed.")
    for path in deleted:
        print("D trunk/" + path)
    for path in changed:
        print(("M" if path in old else "A") + " trunk/" + path)
    for path in listing_changed:
        print(("M" if (checkout / path).exists() else "A") + " " + path)
    print("A tags/{} (copy of complete trunk, including existing vendor/)".format(version))
    if not (args.prepare or args.publish):
        print("Dry run only. SVN was not updated; no files or remote repositories changed.")
        print("Use --prepare to stage locally, or --publish to stage and confirm publication.")
        return

    # Remove excluded development directories in full, including SVN-only test
    # files. Other SVN-only paths (notably vendor/) are preserved.
    for relative in deleted:
        run("svn", "delete", str(trunk / relative))
    for relative in changed:
        path = trunk / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(blob(repo, new[relative]))
        path.chmod(0o755 if new[relative][0] == "100755" else 0o644)
        if relative not in old:
            run("svn", "add", "--parents", "--force", str(path))
    for relative in listing_changed:
        path = checkout / relative
        is_new = not path.exists()
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(blob(repo, listing[relative]))
        path.chmod(0o644)
        if is_new:
            run("svn", "add", "--parents", "--force", str(path))
    verify_listing_assets(checkout, assets_expected)
    verify_files(repo, new, trunk)
    expected = dict(before)
    for relative in list(expected):
        if any(within(relative, root) for root in deleted):
            del expected[relative]
    for relative in changed:
        expected[relative] = blob(repo, new[relative])
    verify_release_tree(trunk, expected)
    run("svn", "copy", str(trunk), str(tag))
    verify_release_tree(tag, expected)
    verify_changes(checkout, changed, deleted, version, listing_changed)
    print(run("svn", "status", ".", cwd=checkout).decode(), end="")
    print(run("svn", "diff", "--summarize", *svn_targets, cwd=checkout).decode(), end="")
    if args.prepare:
        print("Prepared locally only. Review svn diff and commit these paths together: " + " ".join(svn_targets))
        return
    answer = input("Publish to WordPress.org? Type {} to commit: ".format(args.current_tag))
    if answer != args.current_tag:
        print("Not published. Prepared changes remain in " + str(checkout))
        return
    password = os.environ.get("WP_SVN_PASSWORD") or getpass.getpass("WordPress.org SVN password: ")
    if not password or "\n" in password or "\r" in password:
        fail("A nonempty, single-line SVN password is required.")
    help_text = run("svn", "help", "commit", "--verbose").decode()
    if "--password-from-stdin" not in help_text:
        fail("Upgrade SVN to a client supporting --password-from-stdin; nothing was committed.")
    # Recheck content after review, including all preserved dependencies.
    verify_release_tree(trunk, expected)
    verify_release_tree(tag, expected)
    verify_listing_assets(checkout, assets_expected)
    verify_changes(checkout, changed, deleted, version, listing_changed)
    output = run("svn", "commit", *svn_targets,
                 "-m", "[{}] Bump version number".format(args.current_tag),
                 "--username", args.username, "--password-from-stdin",
                 "--non-interactive", "--no-auth-cache", cwd=checkout,
                 input_data=(password + "\n").encode())
    print(output.decode(), end="")
    print("Committed to WordPress SVN. If Release Confirmation is enabled, confirm the release in WordPress.org.")


if __name__ == "__main__":
    try:
        main()
    except (RuntimeError, OSError, ValueError, KeyError, ET.ParseError) as error:
        print("Error: {}\nNo automatic rollback is performed; inspect SVN status before retrying.".format(error), file=sys.stderr)
        sys.exit(1)
    except (KeyboardInterrupt, EOFError):
        print("\nStopped. Inspect SVN status; any prepared changes are left for review.", file=sys.stderr)
        sys.exit(1)
