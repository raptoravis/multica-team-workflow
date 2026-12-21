"""Read-only, same-tip scan and regression planning before expensive work."""
import argparse
import json
from pathlib import Path
import subprocess
import time

import feature_catalog as catalog
from general_quality import ancestry
from native_contract import scope_digest, valid_sha
from publisher_check import require_local
from qa_paths import DOKI
from setup_workflow import git
from testbot_deploy import require_version


def recent_green(repo, tip):
    # Never use a past receipt to authorize a publication. Only skip a redundant
    # no-change patrol if the most recent gate on this worktree is still green.
    folder = Path(git(repo, "rev-parse", "--absolute-git-dir"))
    if not folder.is_absolute() or folder.resolve() != folder:
        return False
    latest = max(folder.glob("mtw-testbot-*.json"), key=lambda p: p.stat().st_mtime, default=None)
    if (not latest or latest.resolve() != latest or not 0 <= time.time() - latest.stat().st_mtime < 21600):
        return False
    row = json.loads(latest.read_text(encoding="utf8"))
    return (row.get("task") == latest.stem and row.get("base") == tip
            and row.get("baseline") is True and row.get("status") == "passed"
            and row.get("checks", 0) >= 2)


def covered(state, summary):
    repo, tip, path = state["repo_dir"], summary["tip"], summary["path"]
    manifest = catalog.read_catalog_file(repo, tip, ".mtw/tests/manifest.json")
    if (manifest.get("format") != "mtw-tests-manifest-v1" or manifest.get("scope") != scope_digest(state)
            or not isinstance(manifest.get("items"), dict)):
        return False
    base = manifest.get("last_verified_sha")
    if base != tip and (summary["delta"] != "test_assets_only"
                        or git(repo, "rev-list", "--parents", "-1", tip).split() != [tip, base]):
        return False
    doc = catalog.read_catalog_file(repo, tip, path)
    groups = (catalog.split_categories(repo, tip, path, doc) if doc["format"] == "mtw-features-v2"
              else doc["categories"])
    includes = ancestry(repo)
    for features in groups.values():
        for feature in features:
            entry = manifest["items"].get(feature["id"])
            if not isinstance(entry, dict) or entry.get("feature_commit") != feature["commit"]:
                return False
            if entry.get("status") == "qa_only" and entry.get("reason"):
                continue
            if (entry.get("status") != "covered" or not includes(feature["commit"], entry.get("last_passed_sha"))
                    or not includes(entry.get("last_passed_sha"), tip)
                    or not any(entry.get(k) for k in ("unit", "integration", "e2e"))):
                return False
    return True


def plan(state, role, tip):
    repo = state["repo_dir"]
    if not valid_sha(tip) or git(repo, "rev-parse", "HEAD") != tip:
        raise ValueError("HEAD changed")
    if role == "test" and (state["repository"], state["branch"]) == DOKI:
        try:
            require_version(repo, tip, git)
        except (OSError, ValueError, RuntimeError, subprocess.SubprocessError):
            return "wait_deployment"
    if role == "test" and not recent_green(repo, tip):
        return "run"
    summary = catalog.catalog_summary(state)
    if summary["tip"] != tip:
        return "tip_changed"
    if summary["status"] != "valid" or not summary["features"]:
        return "run"
    return "idle" if role == "scan" or covered(state, summary) else "run"


def main():
    parser = argparse.ArgumentParser()
    for field in ("workspace", "project", "repository", "branch", "repo", "tip"):
        parser.add_argument("--" + field, required=True)
    parser.add_argument("--role", required=True, choices=("scan", "test"))
    args = vars(parser.parse_args())
    repo = Path(args.pop("repo")).resolve(strict=True)
    require_local(repo, clean=True, repository=args["repository"])
    args["repo_dir"] = repo
    role, tip = args.pop("role"), args.pop("tip")
    try:
        action = plan(args, role, tip)
    except (OSError, RuntimeError, ValueError, TypeError, AttributeError, KeyError, subprocess.SubprocessError):
        action = "run"  # Missing evidence cannot suppress normal checks.
    print(json.dumps(dict(action=action, tip=tip)))


if __name__ == "__main__":
    main()
