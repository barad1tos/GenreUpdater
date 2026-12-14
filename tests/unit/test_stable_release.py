"""Exercise stable release planning, publication, and workflow wiring."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[2]
SCRIPT = ROOT / "scripts" / "stable-release.sh"
GIT = shutil.which("git")
BASH = shutil.which("bash")


@pytest.mark.parametrize("job_name", ["plan-stable-release", "publish-stable-release"])
def test_release_job_uses_verified_history(job_name: str) -> None:
    """Use a green Gate and read the latest main without moving the checked-out SHA."""
    workflow = yaml.safe_load((ROOT / ".github" / "workflows" / "ci.yml").read_text(encoding="utf-8"))
    job = workflow["jobs"][job_name]

    assert job["needs"] == "gate"
    assert job["if"].startswith("!cancelled() && needs.gate.result == 'success' &&")
    checkout = job["steps"][0]
    assert checkout["uses"].startswith("actions/checkout@")
    assert checkout["with"]["ref"] == "${{ github.sha }}"
    assert checkout["with"]["fetch-depth"] == 0


@dataclass
class ReleaseScenario:
    """Temporary main branch and GitHub API fixture."""

    directory: Path
    baseline: str
    responses: dict[str, object]

    def git(self, *args: str) -> str:
        """Run Git only in the temporary repository."""
        assert GIT is not None
        return subprocess.check_output([GIT, *args], cwd=self.directory, text=True).strip()

    def merge(self, number: int, path: str, *, green: bool = True, labels: tuple[str, ...] = (), content: str | None = None) -> str:
        """Simulate a squash merge and its API records."""
        sha = self.add(path, str(number) if content is None else content)
        self.responses[f"commits/{sha}/pulls"] = [{"number": number, "merge_commit_sha": sha, "merged_at": "today", "base": {"ref": "main"}}]
        self.responses[f"pulls/{number}"] = {"labels": [{"name": label} for label in labels]}
        self.responses[f"actions/workflows/ci.yml/runs@{sha}"] = {"workflow_runs": [{"id": number, "head_sha": sha}]}
        self.responses[f"actions/runs/{number}/jobs"] = {"jobs": [{"name": "Gate (push)", "conclusion": "success" if green else "failure"}]}
        return sha

    def add(self, name: str, content: str) -> str:
        """Advance the temporary main branch with one changed file."""
        destination = self.directory / name
        destination.parent.mkdir(parents=True, exist_ok=True)
        destination.write_text(content, encoding="utf-8")
        self.git("add", "--", name)
        tree = self.git("write-tree")
        parent = self.git("rev-parse", "--verify", "--quiet", "HEAD") if (self.directory / ".git/refs/heads/main").exists() else ""
        commit_args = ["commit-tree", tree, "-m", name]
        if parent:
            commit_args.extend(("-p", parent))
        sha = self.git(*commit_args)
        self.git("update-ref", "refs/heads/main", sha)
        self.git("update-ref", "refs/remotes/origin/main", sha)
        return sha

    def run(self, mode: str = "plan", *, head: str | None = None, check: bool = True) -> subprocess.CompletedProcess[str]:
        """Capture the real planner output without allowing remote writes."""
        assert BASH is not None
        (self.directory / "responses.json").write_text(json.dumps(self.responses), encoding="utf-8")
        return subprocess.run(
            [BASH, str(SCRIPT), mode],
            cwd=self.directory,
            env={
                **os.environ,
                "GITHUB_REPOSITORY": "owner/project",
                "GITHUB_REF": "refs/heads/main",
                "GITHUB_SHA": head or self.git("rev-parse", "HEAD"),
                "GITHUB_RUN_ID": "99",
                "RELEASE_GH": str(self.directory / "fake-gh"),
            },
            capture_output=True,
            text=True,
            check=check,
        )


@pytest.fixture
def scenario(tmp_path: Path) -> ReleaseScenario:
    """Set up a stable baseline and an authenticated API stand-in."""
    fixture = ReleaseScenario(tmp_path, "", {})
    fixture.git("init", "-q", "-b", "main")
    fixture.git("config", "user.name", "Release test")
    fixture.git("config", "user.email", "test@example.test")
    fixture.baseline = fixture.add("README.md", "baseline")
    fixture.git("tag", "v3.2.0", fixture.baseline)
    fake_gh = tmp_path / "fake-gh"
    fake_gh.write_text(
        f"""#!{sys.executable}
import json
import sys
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

_, command, resource, *args = sys.argv
assert command == "api", sys.argv
url = urlsplit(resource)
endpoint = url.path.removeprefix("repos/owner/project/")
if "--method" in args:
    payload = json.load(sys.stdin)
    with Path("writes.log").open("a") as log:
        log.write(json.dumps([endpoint, payload]) + "\\n")
    conflict = Path("tag-conflict")
    if endpoint == "git/refs" and conflict.is_file() and payload["ref"] == conflict.read_text():
        conflict.unlink()
        print("gh: Reference already exists (HTTP 422)", file=sys.stderr)
        sys.exit(1)
    print('{{"sha": "annotated-tag-object"}}')
    sys.exit()
if endpoint.startswith("releases/tags/"):
    print("gh: Not Found (HTTP 404)", file=sys.stderr)
    sys.exit(1)
if endpoint == "actions/workflows/ci.yml/runs":
    query = parse_qs(url.query)
    assert query["event"] == ["push"] and query["branch"] == ["main"]
    endpoint += "@" + query["head_sha"][0]
response = json.loads(Path("responses.json").read_text())[endpoint]
print(json.dumps([response] if "--slurp" in args else response))
""",
        encoding="utf-8",
    )
    fake_gh.chmod(0o700)
    return fixture


def test_two_merges_get_ordered_versions_and_docs_are_skipped(scenario: ReleaseScenario) -> None:
    first = scenario.merge(12, "src/app/music_updater.py")
    scenario.merge(13, "README.md", green=False, labels=("release:minor",))
    second = scenario.merge(14, "applescripts/fetch_tracks.applescript", labels=("release:minor",))

    result = scenario.run()

    assert result.returncode == 0, result.stderr
    assert result.stdout.splitlines() == [f"plan: v3.2.1 at {first}", f"plan: v3.3.0 at {second}"]
    assert not (scenario.directory / "writes.log").exists()


def test_release_waits_for_the_earliest_eligible_gate(scenario: ReleaseScenario) -> None:
    waiting = scenario.merge(12, "main.py", green=False)
    later = scenario.merge(13, "src/app/music_updater.py")

    result = scenario.run("publish")

    assert result.returncode == 0, result.stderr
    assert f"Waiting for Gate (push) on {waiting}" in result.stdout
    assert not (scenario.directory / "writes.log").exists()

    scenario.responses["actions/runs/12/jobs"] = {"jobs": [{"name": "Gate (push)", "conclusion": "success"}]}
    resumed = scenario.run("publish", head=waiting)

    assert resumed.stdout.splitlines() == [f"publish: v3.2.1 at {waiting}", f"publish: v3.2.2 at {later}"]


def test_rerun_uses_original_tag_and_repairs_its_release(scenario: ReleaseScenario) -> None:
    sha = scenario.merge(12, "main.py")
    scenario.git("-c", "tag.gpgSign=false", "tag", "-a", "v3.2.1", "-m", "GenreUpdater automatic stable release", sha)

    result = scenario.run("publish")

    assert result.returncode == 0, result.stderr
    writes = [json.loads(line) for line in (scenario.directory / "writes.log").read_text().splitlines()]
    assert writes == [["releases", {"tag_name": "v3.2.1", "target_commitish": sha, "generate_release_notes": True, "make_latest": "true"}]]


def test_publish_creates_the_tag_on_the_verified_merge_sha(scenario: ReleaseScenario) -> None:
    verified = scenario.merge(12, "main.py")
    scenario.merge(13, "README.md")

    result = scenario.run("publish")

    assert result.returncode == 0, result.stderr
    writes = [json.loads(line) for line in (scenario.directory / "writes.log").read_text().splitlines()]
    assert [entry[0] for entry in writes] == ["git/tags", "git/refs", "releases"]
    assert writes[0][1]["object"] == verified
    assert writes[1][1]["ref"] == "refs/tags/v3.2.1"
    assert writes[2][1]["target_commitish"] == verified


def test_bootstrap_cannot_publish_a_superseded_sha(scenario: ReleaseScenario) -> None:
    first = scenario.merge(12, "main.py")
    scenario.merge(13, "src/app/music_updater.py")

    result = scenario.run("bootstrap", head=first, check=False)

    assert result.returncode != 0
    assert "current main SHA" in result.stderr
    assert not (scenario.directory / "writes.log").exists()


def test_bootstrap_groups_the_existing_backlog_at_current_main(scenario: ReleaseScenario) -> None:
    scenario.add("src/app/music_updater.py", "previously merged change")
    current = scenario.merge(12, "main.py")

    result = scenario.run("bootstrap")

    assert result.returncode == 0, result.stderr
    writes = [json.loads(line) for line in (scenario.directory / "writes.log").read_text().splitlines()]
    assert writes[0][1]["object"] == current
    assert writes[1][1]["ref"] == "refs/tags/v3.2.1"
    assert writes[2][1]["target_commitish"] == current


@pytest.mark.parametrize("verified", [True, False])
def test_bootstrap_uses_dispatch_gate_after_docs_only_merge(scenario: ReleaseScenario, verified: bool) -> None:
    current = scenario.add("README.md", "Documentation only")
    scenario.responses[f"actions/workflows/ci.yml/runs@{current}"] = {"workflow_runs": []}
    scenario.responses["actions/runs/99"] = {
        "id": 99,
        "event": "workflow_dispatch",
        "head_branch": "main",
        "head_sha": current if verified else scenario.baseline,
    }
    scenario.responses["actions/runs/99/jobs"] = {"jobs": [{"name": "Gate (workflow_dispatch)", "conclusion": "success"}]}

    result = scenario.run("bootstrap", check=verified)

    if verified:
        assert result.stdout.splitlines() == [f"bootstrap: v3.2.1 at {current}"]
    else:
        assert result.returncode != 0
        assert "requires a successful Gate" in result.stderr
        assert not (scenario.directory / "writes.log").exists()


def test_off_main_tag_sets_version_floor_but_preserves_main_history(scenario: ReleaseScenario) -> None:
    off_main = scenario.git("commit-tree", f"{scenario.baseline}^{{tree}}", "-p", scenario.baseline, "-m", "Manual release")
    scenario.git("tag", "v3.2.1", off_main)
    current = scenario.merge(12, "main.py")

    result = scenario.run()

    assert result.stdout.splitlines() == [f"plan: v3.2.2 at {current}"]


def test_publish_recovers_when_a_manual_tag_claims_the_next_version(scenario: ReleaseScenario) -> None:
    current = scenario.merge(12, "main.py")
    remote = scenario.directory / "remote.git"
    scenario.git("init", "--bare", str(remote))
    scenario.git("remote", "add", "origin", str(remote))
    scenario.git("push", "origin", f"{scenario.baseline}:refs/tags/v3.2.1")
    scenario.responses["git/ref/tags/v3.2.1"] = {"ref": "refs/tags/v3.2.1"}
    (scenario.directory / "tag-conflict").write_text("refs/tags/v3.2.1")

    result = scenario.run("publish")

    assert result.stdout.splitlines()[-1] == f"publish: v3.2.2 at {current}"
    writes = [json.loads(line) for line in (scenario.directory / "writes.log").read_text().splitlines()]
    assert [payload["tag_name"] for endpoint, payload in writes if endpoint == "releases"] == ["v3.2.2"]


def test_runtime_config_triggers_release(scenario: ReleaseScenario) -> None:
    current = scenario.merge(12, "config.yaml")

    result = scenario.run()

    assert result.stdout.splitlines() == [f"plan: v3.2.1 at {current}"]


def test_release_classifies_git_diff_even_if_github_caps_the_file_list(scenario: ReleaseScenario) -> None:
    current = scenario.merge(12, "main.py")
    scenario.responses["pulls/12"] = {"changed_files": 3001, "labels": []}
    scenario.responses["pulls/12/files"] = [{"filename": f"docs/file{i}.md"} for i in range(3000)]

    result = scenario.run()

    assert result.stdout.splitlines() == [f"plan: v3.2.1 at {current}"]


def test_rebased_pr_gets_a_tag_only_for_its_last_commit(scenario: ReleaseScenario) -> None:
    intermediate = scenario.add("src/app/music_updater.py", "first PR commit")
    last = scenario.merge(12, "README.md")
    scenario.responses[f"commits/{intermediate}/pulls"] = scenario.responses[f"commits/{last}/pulls"]

    result = scenario.run()

    assert result.returncode == 0, result.stderr
    assert result.stdout.splitlines() == [f"plan: v3.2.1 at {last}"]


def test_missing_pull_request_metadata_stops_publication(scenario: ReleaseScenario) -> None:
    missing = scenario.add("main.py", "first merge not yet indexed")
    scenario.responses[f"commits/{missing}/pulls"] = []
    scenario.merge(12, "src/app/music_updater.py")

    result = scenario.run("publish", check=False)

    assert result.returncode != 0
    assert f"No merged main PR is associated with {missing}" in result.stderr
    assert not (scenario.directory / "writes.log").exists()


@pytest.mark.parametrize(("package", "expected"), [("ruff", False), ("aiohttp", True)])
def test_only_production_lock_changes_trigger_a_release(scenario: ReleaseScenario, package: str, expected: bool) -> None:
    repository = SCRIPT.parents[1]
    scenario.add("pyproject.toml", (repository / "pyproject.toml").read_text(encoding="utf-8"))
    locked = (repository / "uv.lock").read_text(encoding="utf-8")
    scenario.add("uv.lock", locked)
    scenario.git("tag", "v3.2.1")
    blocks = locked.split("[[package]]")
    (index,) = (idx for idx, block in enumerate(blocks) if block.startswith(f'\nname = "{package}"\n'))
    block = blocks[index]
    version = block.splitlines()[2].split('"')[1]
    blocks[index] = block.replace(version, "0.0.1")
    modified = "[[package]]".join(blocks)
    target = scenario.merge(12, "uv.lock", content=modified)

    result = scenario.run()

    assert result.returncode == 0, result.stderr
    assert (f"plan: v3.2.2 at {target}" in result.stdout) is expected
