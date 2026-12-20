"""Pinned, non-billable DokiWorlds dev checks for Testbot publication."""
import hashlib
from http.client import HTTPSConnection, HTTPException
import json
import os
from pathlib import Path
import re
import subprocess
import tempfile

from runtime_bundle import installed_home


DOKI = "github.com/raptoravis/dokiworlds"
HOST = "dev.aimeng.ai"
CASES = {
    "account.spec.ts": (
        "deploy: email login + /api/auth/me",
        "deploy: guest library starts without account or guest saves",
        "deploy: account save isolated from guest",
        "deploy: empty guest import leaves the account save unchanged",
        "deploy: UI email login with fixed OTP",
    ),
    "creator-dsh.spec.ts": (
        "deploy: creator read APIs work and advanced authoring stays disabled",
        "deploy: creator + dsh guards reject anonymous requests",
        "deploy: creator center works without exposing advanced authoring",
    ),
    "guest-access.spec.ts": (
        "guest can browse and play a published V3 story without sign-in",
        "guest login becomes interactive on hydration without waiting for the feed",
        "guest sees the selected world and its poster before hydration",
        "guest opening Creator is sent to sign in with a return target",
    ),
    "entry-reads.spec.ts": ("samples dev entry slot reads for transient HTTP failures",),
    "smoke.spec.ts": ("launch promotion exposes guest allowance and server clock",),
    "surfaces.spec.ts": (
        "guest is asked to sign in before settings and ops (zh-TW)",
        "guest is asked to sign in before settings and ops (en)",
    ),
}
REQUIRED = frozenset((file, title) for file, titles in CASES.items() for title in titles)
SUITE_ID = hashlib.sha256(json.dumps(sorted(REQUIRED)).encode()).hexdigest()


def is_dev(repo):
    """Only called for DOKI. Never let a caller select the deployed host."""
    home = installed_home(__file__)
    if home is None:
        return True  # Source CLI must also require the dev proof for DokiWorlds.
    state = json.loads((home / "native.json").read_text(encoding="utf-8-sig"))
    nodes = [n for n in state["agents"] if n.get("role") == "Testbot"]
    if (state.get("repository") != DOKI or not state.get("branch") or len(nodes) != 1
            or Path(nodes[0]["working_directory"]).resolve() != repo.resolve()):
        raise ValueError("Testbot installation or worktree mismatch")
    return state["branch"] == "dev"


def deployment():
    conn = HTTPSConnection(HOST, timeout=12)
    try:
        conn.request("GET", "/api/deploy-info", headers={"Cache-Control": "no-cache", "Pragma": "no-cache"})
        response = conn.getresponse()
        if response.status != 200:
            raise ValueError(f"Deployment lookup HTTP {response.status}")
        return json.loads(response.read(16384))
    except HTTPException as exc:
        raise ValueError("Unable to read dev deployment") from exc
    finally:
        conn.close()


def require_version(repo, base, git):
    if not re.fullmatch("[0-9a-f]{40}", base):
        raise ValueError("Expected a full target SHA")
    info = deployment()
    commit = info.get("commit") if isinstance(info, dict) else None
    if (not isinstance(commit, str) or not re.fullmatch("[0-9a-f]{12,40}", commit)
            or info.get("branch") != "dev" or not base.startswith(commit)
            or git(repo, "rev-parse", "--disambiguate=" + commit) != base
            or git(repo, "ls-remote", "--exit-code", "origin", "refs/heads/dev").split() != [base, "refs/heads/dev"]):
        raise ValueError("Wait for dev deployment: target, live version and origin/dev must match")
    return commit


def validate_results(data):
    stats = data["stats"]
    if (data.get("errors") != [] or stats.get("expected") != len(REQUIRED)
            or any(stats.get(key) != 0 for key in ("unexpected", "flaky", "skipped"))):
        raise ValueError("Online E2E failed, skipped, flaky or incomplete")
    seen = set()
    for suite in data["suites"]:
        for spec in suite["specs"]:
            key = (spec["file"], spec["title"])
            if key not in REQUIRED or key in seen or not spec["ok"] or len(spec["tests"]) != 1:
                raise ValueError("Unexpected or duplicate online E2E case")
            test = spec["tests"][0]
            results = test["results"]
            if (test["projectName"] != "chromium" or test["expectedStatus"] != "passed"
                    or test["status"] != "expected" or len(results) != 1
                    or results[0]["status"] != "passed" or results[0]["retry"] != 0):
                raise ValueError("Online E2E requires first-attempt passes")
            seen.add(key)
    if seen != REQUIRED:
        raise ValueError("Missing mandatory online E2E cases")


def online(repo, base, git):
    before = require_version(repo, base, git)
    with tempfile.TemporaryDirectory(prefix="mtw-online-") as tmp:
        report = Path(tmp) / "report.json"
        url = "https://" + HOST
        env = dict(os.environ, PLAYWRIGHT_BASE_URL=url, E2E_BASE_URL=url, E2E_EXPECTED_COMMIT=before,
                   PLAYWRIGHT_JSON_OUTPUT_FILE=str(report), E2E_POSTHOG_ACCEPTANCE="0", CI="1")
        env.pop("E2E_PACK_ID", None)
        titles = "(?:" + "|".join(re.escape(title) for _, title in sorted(REQUIRED)) + ")$"
        cmd = ["node", "node_modules/@playwright/test/cli.js", "test",
               "--config=tests/playwright/playwright.config.deploy.ts", "--project=chromium",
               "--workers=1", "--retries=0", "--reporter=json", "--output", str(Path(tmp) / "out"),
               "--grep", titles, *[re.escape(file) + "$" for file in CASES]]
        # Raw traces and assertion messages may contain session data. Emit only known case names.
        result = subprocess.run(cmd, cwd=repo / "frontend", env=env, timeout=600,
                                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        if not report.is_file():
            raise ValueError(f"Online E2E report missing (exit {result.returncode})")
        data = json.loads(report.read_text(encoding="utf8"))
        failed = [spec["title"] for suite in data["suites"] for spec in suite["specs"]
                  if not spec["ok"] and (spec["file"], spec["title"]) in REQUIRED]
        if result.returncode or failed:
            raise ValueError(f"Online E2E exit {result.returncode}, failed cases: {failed}")
        validate_results(data)
    after = require_version(repo, base, git)
    if after != before:
        raise ValueError("Deployment changed during online E2E")
    return dict(host=HOST, base=base, version=before, suite=SUITE_ID, passed=len(REQUIRED))


def verify_receipt(repo, base, proof, git):
    if not isinstance(proof, dict) or proof != dict(
            host=HOST, base=base, version=proof.get("version"), suite=SUITE_ID, passed=len(REQUIRED)):
        raise ValueError("Missing mandatory online E2E evidence")
    if proof["version"] != require_version(repo, base, git):
        raise ValueError("Stale online E2E evidence")
