"""Integration tests for DockerRunner local Git mirror, isolation, and ADR-0004 security."""

from __future__ import annotations

import subprocess
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest

from localorchestra.config import ProjectConfig, WorkerNodeConfig
from localorchestra.runner import DockerRunner, FakeTransport, LocalTransport


def _init_upstream_bare_repo(tmp_path: Path) -> tuple[Path, Path]:
    """Create a real local bare repo with one commit on main plus its seed working tree."""
    upstream = tmp_path / "upstream.git"
    work = tmp_path / "seed"
    subprocess.run(["git", "init", "--bare", "-b", "main", str(upstream)], check=True, capture_output=True)
    subprocess.run(["git", "clone", str(upstream), str(work)], check=True, capture_output=True)
    subprocess.run(["git", "-C", str(work), "config", "user.email", "test@example.com"], check=True)
    subprocess.run(["git", "-C", str(work), "config", "user.name", "Test"], check=True)
    (work / "README.md").write_text("# Demo\n", encoding="utf-8")
    subprocess.run(["git", "-C", str(work), "add", "README.md"], check=True)
    subprocess.run(["git", "-C", str(work), "commit", "-m", "init"], check=True, capture_output=True)
    subprocess.run(["git", "-C", str(work), "push", "origin", "main"], check=True, capture_output=True)
    return upstream, work


def test_local_mirror_updates_refs_creates_isolated_clones_and_pushes_outside_container(
    tmp_path: Path,
) -> None:
    upstream, seed_work = _init_upstream_bare_repo(tmp_path)
    mirror_base = tmp_path / "mirrors"
    cache_base = tmp_path / "caches"

    node = WorkerNodeConfig(
        name="local-lxc",
        transport="local",
        mirror_base=str(mirror_base),
        cache_base=str(cache_base),
    )
    project = ProjectConfig(
        repo="Gelmi/DemoRepo",
        clone_url=str(upstream),
    )
    runner = DockerRunner(LocalTransport(), node)

    workdir1, repo1 = runner.create_run_clone(project, "run-11111111", "orch/1-first")

    # Push a brand-new commit to upstream AFTER initial mirror creation
    (seed_work / "CHANGELOG.md").write_text("v2\n", encoding="utf-8")
    subprocess.run(["git", "-C", str(seed_work), "add", "CHANGELOG.md"], check=True)
    subprocess.run(["git", "-C", str(seed_work), "commit", "-m", "second commit"], check=True, capture_output=True)
    subprocess.run(["git", "-C", str(seed_work), "push", "origin", "main"], check=True, capture_output=True)

    workdir2, repo2 = runner.create_run_clone(project, "run-22222222", "orch/2-second")

    try:
        assert (mirror_base / "Gelmi/DemoRepo.git").is_dir()

        # Second clone picked up the new upstream commit via mirror remote update
        assert (Path(repo2) / "CHANGELOG.md").read_text(encoding="utf-8") == "v2\n"

        # Each Run has an isolated .git directory (not a shared worktree)
        common1 = subprocess.run(
            ["git", "-C", repo1, "rev-parse", "--git-common-dir"],
            check=True, capture_output=True, text=True,
        ).stdout.strip()
        common2 = subprocess.run(
            ["git", "-C", repo2, "rev-parse", "--git-common-dir"],
            check=True, capture_output=True, text=True,
        ).stdout.strip()
        assert Path(repo1, common1).resolve() != Path(repo2, common2).resolve()

        # Commit in repo1 does not appear in repo2 and pushes cleanly to upstream
        subprocess.run(["git", "-C", repo1, "config", "user.email", "bot@example.com"], check=True)
        subprocess.run(["git", "-C", repo1, "config", "user.name", "Bot"], check=True)
        (Path(repo1) / "feature.txt").write_text("hello\n", encoding="utf-8")
        subprocess.run(["git", "-C", repo1, "add", "feature.txt"], check=True)
        subprocess.run(["git", "-C", repo1, "commit", "-m", "Add feature"], check=True, capture_output=True)

        assert not (Path(repo2) / "feature.txt").exists()
        assert runner.push_branch(repo1, "orch/1-first") is True

        branches = subprocess.run(
            ["git", "-C", str(upstream), "branch", "--list"],
            check=True, capture_output=True, text=True,
        ).stdout
        assert "orch/1-first" in branches
    finally:
        runner.cleanup_workdir(workdir1)
        runner.cleanup_workdir(workdir2)


def test_docker_runner_strips_github_tokens_and_mounts_caches() -> None:
    transport = FakeTransport(
        container_summary={
            "branch": "orch/7-test",
            "commit_sha": "deadbeef",
            "title": "Test",
            "body": "Body",
            "tests_passed": True,
            "typecheck_passed": True,
        }
    )
    node = WorkerNodeConfig(
        name="local-lxc",
        mirror_base="/var/cache/orch/repos",
        cache_base="/var/cache/orch/caches",
    )
    project = ProjectConfig(
        repo="Gelmi/DemoRepo",
        cache_volumes={"pnpm-store": "/root/.local/share/pnpm/store"},
    )
    runner = DockerRunner(transport, node)

    res = runner.execute(
        run_id="run-9999",
        project=project,
        branch_name="orch/7-test",
        prompt="Do the work",
        provider_cmd=["claude", "--print"],
        provider_env={
            "CLAUDE_CODE_OAUTH_TOKEN": "claude-secret",
            "GH_TOKEN": "should-be-stripped",
            "GITHUB_TOKEN": "should-also-be-stripped",
        },
        docker_image="localorchestra-runner:latest",
        timeout_seconds=1800,
    )

    assert res.success is True
    assert res.summary is not None
    assert res.summary.commit_sha == "deadbeef"

    env_file = transport.written_files["/tmp/fake-run/provider.env"]
    assert "CLAUDE_CODE_OAUTH_TOKEN=claude-secret" in env_file
    assert "GH_TOKEN" not in env_file
    assert "GITHUB_TOKEN" not in env_file

    docker_cmds = [c for c in transport.commands if c[0] == "docker"]
    assert len(docker_cmds) == 1
    cmd_str = " ".join(docker_cmds[0])
    assert "--rm" in cmd_str
    assert "--name orch-run-9999" in cmd_str
    assert "orchestrator-run-id=run-9999" in cmd_str
    assert "/var/cache/orch/caches/pnpm-store:/root/.local/share/pnpm/store" in cmd_str
    assert ".ssh" not in cmd_str


def test_docker_runner_removes_container_on_timeout() -> None:
    transport = FakeTransport(timeout_on_docker=True)
    node = WorkerNodeConfig(name="local-lxc")
    project = ProjectConfig(repo="Gelmi/DemoRepo")
    runner = DockerRunner(transport, node)

    res = runner.execute(
        run_id="run-timeout-1",
        project=project,
        branch_name="orch/8-timeout",
        prompt="Do the work",
        provider_cmd=["claude", "--print"],
        provider_env={},
        docker_image="localorchestra-runner:latest",
        timeout_seconds=5,
    )

    assert res.success is False
    assert "timed out" in res.error
    assert ["docker", "rm", "-f", "orch-run-timeout-1"] in transport.commands


def test_create_run_clone_checks_out_existing_pr_branch(tmp_path: Path) -> None:
    upstream, seed_work = _init_upstream_bare_repo(tmp_path)
    subprocess.run(["git", "-C", str(seed_work), "checkout", "-b", "orch/55-existing"], check=True, capture_output=True)
    (seed_work / "pr_file.txt").write_text("from pr\n", encoding="utf-8")
    subprocess.run(["git", "-C", str(seed_work), "add", "pr_file.txt"], check=True)
    subprocess.run(["git", "-C", str(seed_work), "commit", "-m", "PR commit"], check=True, capture_output=True)
    subprocess.run(["git", "-C", str(seed_work), "push", "origin", "orch/55-existing"], check=True, capture_output=True)

    node = WorkerNodeConfig(
        name="local-lxc",
        mirror_base=str(tmp_path / "mirrors"),
        cache_base=str(tmp_path / "caches"),
    )
    project = ProjectConfig(repo="Gelmi/DemoRepo", clone_url=str(upstream))
    runner = DockerRunner(LocalTransport(), node)

    workdir, repo_dir = runner.create_run_clone(
        project, "run-review-55", "orch/55-existing", checkout_existing=True
    )
    try:
        assert (Path(repo_dir) / "pr_file.txt").read_text(encoding="utf-8") == "from pr\n"
    finally:
        runner.cleanup_workdir(workdir)


def test_concurrent_run_clones_on_same_repo_serialize_mirror_safely(tmp_path: Path) -> None:
    upstream, _ = _init_upstream_bare_repo(tmp_path)
    node = WorkerNodeConfig(
        name="local-lxc",
        mirror_base=str(tmp_path / "mirrors"),
        cache_base=str(tmp_path / "caches"),
    )
    project = ProjectConfig(repo="Gelmi/DemoRepo", clone_url=str(upstream))
    runner = DockerRunner(LocalTransport(), node)

    with ThreadPoolExecutor(max_workers=2) as pool:
        f1 = pool.submit(runner.create_run_clone, project, "run-c1", "orch/c1")
        f2 = pool.submit(runner.create_run_clone, project, "run-c2", "orch/c2")
        w1, r1 = f1.result()
        w2, r2 = f2.result()

    try:
        assert (Path(r1) / "README.md").exists()
        assert (Path(r2) / "README.md").exists()
    finally:
        runner.cleanup_workdir(w1)
        runner.cleanup_workdir(w2)


class _FailingMkdirTransport(FakeTransport):
    def __init__(self, fail_prefix: str) -> None:
        super().__init__()
        self._fail_prefix = fail_prefix

    def exec(
        self, cmd: list[str], *, cwd: str | None = None, timeout: int = 300
    ) -> subprocess.CompletedProcess[str]:
        if cmd[:2] == ["test", "-d"] and cmd[2].startswith(self._fail_prefix):
            self.commands.append(cmd)
            return subprocess.CompletedProcess(cmd, 1, "", "")
        if cmd[:2] == ["mkdir", "-p"] and cmd[2].startswith(self._fail_prefix):
            self.commands.append(cmd)
            return subprocess.CompletedProcess(
                cmd, 1, "", f"mkdir: cannot create directory '{cmd[2]}': Permission denied"
            )
        return super().exec(cmd, cwd=cwd, timeout=timeout)


def test_prepare_mirror_surfaces_mkdir_permission_error() -> None:
    transport = _FailingMkdirTransport("/var/cache/orchestrator/repos")
    node = WorkerNodeConfig(name="local-lxc")
    project = ProjectConfig(repo="Gelmi/LocalOrchestra")
    runner = DockerRunner(transport, node)

    with pytest.raises(RuntimeError, match="Failed to create mirror directory.*Permission denied"):
        runner.prepare_mirror(project)

    assert not any(cmd[:3] == ["git", "clone", "--mirror"] for cmd in transport.commands)


def test_execute_surfaces_cache_dir_mkdir_permission_error() -> None:
    transport = _FailingMkdirTransport("/var/cache/orchestrator/caches")
    node = WorkerNodeConfig(name="local-lxc")
    project = ProjectConfig(
        repo="Gelmi/LocalOrchestra",
        cache_volumes={"pnpm-store": "/root/.local/share/pnpm/store"},
    )
    runner = DockerRunner(transport, node)

    res = runner.execute(
        run_id="run-cache-perm",
        project=project,
        branch_name="orch/43-test",
        prompt="Do the work",
        provider_cmd=["claude", "--print"],
        provider_env={},
        docker_image="localorchestra-runner:latest",
        timeout_seconds=60,
    )

    assert res.success is False
    assert "Failed to create cache directory" in res.error
    assert "Permission denied" in res.error
    assert not any(cmd[:2] == ["docker", "run"] for cmd in transport.commands)


def test_systemd_unit_provisions_cache_directory() -> None:
    unit_path = Path(__file__).resolve().parent.parent / "deploy" / "lxc" / "localorchestra.service"
    unit = unit_path.read_text(encoding="utf-8")
    assert "CacheDirectory=orchestrator" in unit
