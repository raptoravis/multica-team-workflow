"""Read-only gates for MTW's registered local publisher worktrees."""

import argparse
import json
from pathlib import Path
import subprocess


def _git(repo, *args, check=False):
    result = subprocess.run(["git", "-C", str(repo), *args], stdin=subprocess.DEVNULL,
                            capture_output=True, encoding="utf8", errors="strict", timeout=30)
    return result.returncode, result.stdout.strip(), ""


def personal_identity_error(repo, git=_git):
    """Compare effective identities in this checkout without returning names or email."""
    fields = []
    for key in ("user.name", "user.email"):
        rc, value, _ = git(repo, "config", "--global", "--includes", "--get", key, check=False)
        if rc or not value:
            return "global_git_identity_unavailable"
        fields.append(value)
    expected = f"{fields[0]} <{fields[1]}>"
    for key in ("GIT_AUTHOR_IDENT", "GIT_COMMITTER_IDENT"):
        rc, value, _ = git(repo, "var", key, check=False)
        if rc or value.rsplit(" ", 2)[0] != expected:
            return "global_git_identity_mismatch"
    return None


def check_origin(repo, expected, git=_git):
    """Validate the single configured and effective origin without disclosing URLs."""
    from setup_workflow import parse_repo_url, repository_id

    rc, names, _ = git(repo, "remote")
    if rc or names.splitlines() != ["origin"]:
        raise ValueError("expected_single_origin")
    urls = []
    for args in (("config", "--get-all", "remote.origin.url"),
                 ("remote", "get-url", "--all", "origin"),
                 ("remote", "get-url", "--push", "--all", "origin")):
        rc, value, _ = git(repo, *args)
        if rc or len(value.splitlines()) != 1:
            raise ValueError("expected_single_origin_url")
        urls.append(value)
    try:
        if expected.startswith("local-"):
            matches = len(set(urls)) == 1 and repository_id(repo) == expected
        else:
            matches = all(
                ("://" not in url or url.startswith(("https://", "http://", "ssh://", "git://")))
                and "/".join(parse_repo_url(url)) == expected
                for url in urls
            )
    except (ValueError, RuntimeError):
        matches = False
    if not matches:
        raise ValueError("origin_repository_mismatch")


def check_local(repo, *, clean=False, repository=None):
    root = Path(repo).resolve(strict=True)
    rc, top, _ = _git(root, "rev-parse", "--show-toplevel")
    if rc or Path(top).resolve() != root or not (root / ".git").is_file():
        raise ValueError("unregistered_worktree_root")
    if _git(root, "symbolic-ref", "--quiet", "HEAD")[0] != 1:
        raise ValueError("expected_detached_worktree")
    if repository is not None:
        check_origin(root, repository)
    error = personal_identity_error(root)
    if error:
        raise ValueError(error)
    if clean:
        rc, changes, _ = _git(root, "status", "--porcelain=v1", "--untracked-files=all")
        if rc or changes:
            raise ValueError("worktree_not_clean")


def require_local(repo, *, clean=False, repository=None):
    try:
        check_local(repo, clean=clean, repository=repository)
    except (OSError, subprocess.SubprocessError, UnicodeError):
        raise SystemExit("publisher_preflight_unavailable") from None
    except ValueError as exc:
        raise SystemExit(str(exc)) from None


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--repo", type=Path, required=True)
    parser.add_argument("--repository")
    args = parser.parse_args()
    require_local(args.repo, clean=True, repository=args.repository)
    print(json.dumps({"ok": True, "identity": "global_personal", "worktree": "clean_detached"}))
