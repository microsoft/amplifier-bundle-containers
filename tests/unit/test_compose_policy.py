"""Compose execution-boundary checks. Real engine checks only run `config`."""

from __future__ import annotations

import asyncio
import json
import os
import shutil
import stat
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

sys.path.insert(0, str(Path(__file__).parents[2] / "modules" / "hooks-container-safety"))

from amplifier_module_hooks_container_safety import (
    ContainerSafetyHooks,
    mount as mount_safety,
)
from amplifier_module_tool_containers import MetadataStore, mount as mount_tool
from amplifier_module_tool_containers.compose import (
    COMPOSE_POLICY_CAPABILITY,
    ComposeManager,
)
from amplifier_module_tool_containers.runtime import CommandResult, ContainerRuntime


@pytest.fixture(autouse=True)
def synthetic_environment(monkeypatch, tmp_path):
    """Never pass inherited credentials or user Docker configuration to a resolver."""
    for name in tuple(os.environ):
        monkeypatch.delenv(name)
    home = tmp_path / "synthetic-home"
    home.mkdir()
    monkeypatch.setenv("PATH", "/usr/bin:/bin")
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("DOCKER_HOST", "unix:///nonexistent-compose-policy-test.sock")


class Coordinator:
    def __init__(self):
        self.capabilities = {}
        self.session_id = "compose-policy-test"
        self.approval_system = SimpleNamespace(request_approval=AsyncMock(return_value="allow"))
        self.hooks = SimpleNamespace(register=MagicMock())
        self.mount = AsyncMock()

    def register_capability(self, name, value):
        self.capabilities[name] = value

    def get_capability(self, name):
        return self.capabilities.get(name)


@pytest.fixture
def paired():
    coordinator = Coordinator()
    policy = ContainerSafetyHooks()
    coordinator.register_capability(COMPOSE_POLICY_CAPABILITY, policy)
    return coordinator, policy


def write_source(tmp_path, **attributes):
    path = tmp_path / "source.json"
    data = {"name": "test-stack", "services": {"app": {"image": "alpine:3.19", **attributes}}}
    path.write_text(json.dumps(data))
    return path


def mock_engine(runtime, source):
    calls = []
    private_paths = []

    async def run(*args, **kwargs):
        calls.append((args, kwargs))
        if "version" in args:
            return CommandResult(0, "test", "")
        if "config" in args:
            return CommandResult(0, Path(args[args.index("-f") + 1]).read_text(), "")
        if "up" in args:
            path = Path(args[args.index("-f") + 1])
            private_paths.append(path)
            assert path != source
            assert stat.S_IMODE(path.stat().st_mode) == 0o600
            assert stat.S_IMODE(path.parent.stat().st_mode) == 0o700
            assert args[args.index("--project-directory") + 1] == str(source.parent)
            assert kwargs["env"] == dict(os.environ)
            assert kwargs["cwd"] == os.getcwd()
            return CommandResult(0, "", "")
        # End the high-level create after the mocked compose boundary.
        return CommandResult(1, "", "mock primary runtime stopped")

    runtime.run = AsyncMock(side_effect=run)
    return calls, private_paths


@pytest.mark.asyncio
@pytest.mark.parametrize("inline", [False, True])
@pytest.mark.parametrize("decision", ["allow", "deny"])
async def test_direct_execute_checks_both_inputs(tool, tmp_path, paired, inline, decision):
    coordinator, _ = paired
    coordinator.approval_system.request_approval.return_value = decision
    tool.coordinator = coordinator
    tool._preflight_passed = True
    source = write_source(tmp_path, privileged=True, environment={"TOKEN": "secret-sentinel"})
    original = source.read_text()
    calls, paths = mock_engine(tool.runtime, source)
    # Inline's existing source base is its host temporary file directory.
    if inline:
        tool_input = {"compose_content": original}
        import tempfile
        source = Path(tempfile.gettempdir()) / "unused"
        calls, paths = mock_engine(tool.runtime, source)
    else:
        tool_input = {"compose_file": str(source)}
    result = await tool.execute({
        "operation": "create", "name": "test-stack", "mount_cwd": False,
        "forward_gh": False, "env_passthrough": "none", **tool_input,
        "approved": True,  # A model-supplied flag has no effect.
    })
    if decision == "allow":
        assert "mock primary runtime stopped" in result["error"]
        assert len([args for args, _ in calls if "config" in args]) == 3
        assert len(paths) == 1 and not paths[0].exists()
    else:
        assert "not approved" in result["error"]
        assert not any("up" in args for args, _ in calls)
        assert not any(args[0] == "run" for args, _ in calls)
    coordinator.approval_system.request_approval.assert_awaited_once()
    request = coordinator.approval_system.request_approval.call_args.kwargs
    assert request["options"] == ["allow", "deny"]
    assert request["default"] == "deny"
    assert "privileged" in request["prompt"]
    assert "secret-sentinel" not in str(request)
    assert "TOKEN" not in str(request)
    assert "alpine" not in str(request)
    if not inline:
        assert source.read_text() == original


@pytest.mark.asyncio
async def test_benign_plan_no_prompt_preserves_attributes(mock_runtime, tmp_path, paired):
    coordinator, policy = paired
    source = write_source(
        tmp_path, environment={"TOKEN": "not-for-prompt"}, read_only=True,
        ports=[{"target": 80, "published": "8080"}],
        volumes=[{"type": "bind", "source": str(tmp_path), "target": "/workspace"}],
        security_opt=["no-new-privileges:true"],
    )
    calls, paths = mock_engine(mock_runtime, source)
    result = await ComposeManager(mock_runtime).guarded_up(str(source), "test-stack", *paired)
    assert result.success
    coordinator.approval_system.request_approval.assert_not_awaited()
    assert len(paths) == 1 and not paths[0].exists()
    assert [a for a, _ in calls if "up" in a]
    assert policy.evaluate_compose(json.loads(source.read_text())) == []


@pytest.mark.asyncio
@pytest.mark.parametrize("decision", ["deny", True, None, RuntimeError("adapter-secret-sentinel")])
async def test_risk_denied_or_adapter_failure_never_up(mock_runtime, tmp_path, paired, decision):
    coordinator, _ = paired
    request = coordinator.approval_system.request_approval
    if isinstance(decision, Exception):
        request.side_effect = decision
    else:
        request.return_value = decision
    source = write_source(tmp_path, privileged=True)
    calls, _ = mock_engine(mock_runtime, source)
    result = await ComposeManager(mock_runtime).guarded_up(str(source), "test-stack", *paired)
    assert not result.success
    assert "sentinel" not in result.stderr
    assert not any("up" in args for args, _ in calls)


@pytest.mark.asyncio
@pytest.mark.parametrize("risky", [False, True])
async def test_missing_approval_required_only_for_risks(mock_runtime, tmp_path, paired, risky):
    coordinator, _ = paired
    coordinator.approval_system = None
    source = write_source(tmp_path, privileged=risky)
    calls, _ = mock_engine(mock_runtime, source)
    result = await ComposeManager(mock_runtime).guarded_up(str(source), "test-stack", *paired)
    assert result.success is not risky
    if risky:
        assert "approval capability" in result.stderr
    assert len([args for args, _ in calls if "up" in args]) == int(not risky)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "change", ["source", "environment", "policy", "session", "capability", "dotenv"]
)
async def test_changes_during_approval_invalidate(
    mock_runtime, tmp_path, paired, monkeypatch, change
):
    coordinator, policy = paired
    source = write_source(tmp_path, privileged=True)
    (tmp_path / ".env").write_text("COMPOSE_PROFILES=dev\n")
    calls, _ = mock_engine(mock_runtime, source)

    async def approve(**kwargs):
        if change == "source":
            source.write_text(source.read_text() + "\n")  # Even root-source identity changed.
        elif change == "environment":
            monkeypatch.setenv("COMPOSE_PROFILES", "another")
        elif change == "policy":
            policy.require_approval.clear()
        elif change == "session":
            coordinator.session_id = "different"
        elif change == "capability":
            coordinator.capabilities.clear()
        else:
            (tmp_path / ".env").write_text("COMPOSE_PROFILES=other\n")
        return "allow"

    coordinator.approval_system.request_approval.side_effect = approve
    result = await ComposeManager(mock_runtime).guarded_up(str(source), "test-stack", *paired)
    assert not result.success
    assert "changed" in result.stderr
    assert not any("up" in args for args, _ in calls)


@pytest.mark.asyncio
async def test_roundtrip_mismatch_and_engine_errors_are_private(mock_runtime, tmp_path, paired):
    source = write_source(tmp_path)
    calls, _ = mock_engine(mock_runtime, source)
    base = mock_runtime.run.side_effect

    async def changed(*args, **kwargs):
        if "config" in args and args[args.index("-f") + 1] != str(source):
            return CommandResult(1, "", "expanded-secret-sentinel")
        return await base(*args, **kwargs)

    mock_runtime.run.side_effect = changed
    result = await ComposeManager(mock_runtime).guarded_up(str(source), "test-stack", *paired)
    assert not result.success
    assert "secret-sentinel" not in result.stderr
    assert not any("up" in args for args, _ in calls)


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", ["nonzero", "invalid-json", "exception", "unresolved"])
async def test_resolver_failure_never_starts_or_echoes_config(
    mock_runtime, tmp_path, paired, failure
):
    source = write_source(tmp_path, environment={"TOKEN": "secret-sentinel"})
    if failure == "exception":
        mock_runtime.run = AsyncMock(side_effect=RuntimeError("expanded-secret-sentinel"))
    else:
        stdout = {
            "nonzero": "",
            "invalid-json": "expanded-secret-sentinel",
            "unresolved": '{"services":{"app":{"extends":"secret-sentinel"}}}',
        }[failure]
        mock_runtime.run = AsyncMock(
            return_value=CommandResult(1 if failure == "nonzero" else 0, stdout, "secret-sentinel")
        )
    result = await ComposeManager(mock_runtime).guarded_up(str(source), "test-stack", *paired)
    assert not result.success
    assert "secret-sentinel" not in result.stderr
    assert not any("up" in call.args for call in mock_runtime.run.call_args_list)
    paired[0].approval_system.request_approval.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("stage", ["approval", "up"])
async def test_cancellation_propagates_and_private_plan_is_removed(
    mock_runtime, tmp_path, paired, stage
):
    source = write_source(tmp_path, privileged=True)
    calls, paths = mock_engine(mock_runtime, source)
    base = mock_runtime.run.side_effect
    if stage == "approval":
        paired[0].approval_system.request_approval.side_effect = asyncio.CancelledError
    else:
        async def cancel_up(*args, **kwargs):
            if "up" in args:
                paths.append(Path(args[args.index("-f") + 1]))
                raise asyncio.CancelledError
            return await base(*args, **kwargs)
        mock_runtime.run.side_effect = cancel_up
    with pytest.raises(asyncio.CancelledError):
        await ComposeManager(mock_runtime).guarded_up(str(source), "test-stack", *paired)
    assert all(not path.exists() for path in paths)
    assert len(paths) == int(stage == "up")


@pytest.mark.asyncio
async def test_up_exception_reports_unknown_outcome_without_exception_text(
    mock_runtime, tmp_path, paired
):
    source = write_source(tmp_path)
    calls, paths = mock_engine(mock_runtime, source)
    base = mock_runtime.run.side_effect

    async def raise_on_up(*args, **kwargs):
        if "up" in args:
            paths.append(Path(args[args.index("-f") + 1]))
            raise OSError("runtime-credential-sentinel")
        return await base(*args, **kwargs)

    mock_runtime.run.side_effect = raise_on_up
    result = await ComposeManager(mock_runtime).guarded_up(str(source), "test-stack", *paired)
    assert not result.success
    assert "unknown" in result.stderr
    assert "before retrying" in result.stderr
    assert "runtime-credential-sentinel" not in result.stderr
    assert len(paths) == 1 and not paths[0].exists()


@pytest.mark.asyncio
async def test_no_safety_capability_explicit_legacy_path(tool, tmp_path):
    tool.coordinator = Coordinator()
    tool._preflight_passed = True
    source = write_source(tmp_path, privileged=True)
    tool.runtime.run = AsyncMock(return_value=CommandResult(1, "", "legacy runtime error"))
    with patch("amplifier_module_tool_containers.compose.ComposeManager.detect_compose",
               return_value=True):
        result = await tool.execute({
            "operation": "create", "name": "test-stack", "compose_file": str(source),
        })
    assert "legacy runtime error" in result["error"]
    assert tool.runtime.run.call_args.args == (
        "compose", "-f", str(source), "-p", "test-stack", "up", "-d",
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("order", ["tool-first", "hook-first"])
async def test_mount_joins_runtime_capability(order):
    coordinator = Coordinator()
    if order == "tool-first":
        tool = await mount_tool(coordinator)
        policy = await mount_safety(coordinator)
    else:
        policy = await mount_safety(coordinator)
        tool = await mount_tool(coordinator)
    assert tool.coordinator is coordinator
    assert coordinator.get_capability(COMPOSE_POLICY_CAPABILITY) is policy
    assert len(coordinator.hooks.register.call_args_list) == 3


@pytest.mark.asyncio
async def test_installed_sdk_mount_and_denial_result(tmp_path):
    """Use the installed coordinator capability/approval and ToolResult contracts."""
    from amplifier_core.coordinator import ModuleCoordinator
    from amplifier_core.models import ToolResult

    adapter = SimpleNamespace(request_approval=AsyncMock(return_value="deny"))
    coordinator = ModuleCoordinator(approval_system=adapter)
    tool = await mount_tool(coordinator)
    policy = await mount_safety(coordinator)
    assert coordinator.get_capability(COMPOSE_POLICY_CAPABILITY) is policy
    tool._preflight_passed = True
    tool.runtime._runtime = "docker"
    source = write_source(tmp_path, privileged=True)
    calls, _ = mock_engine(tool.runtime, source)
    result = await tool.execute({
        "operation": "create", "name": "test-stack", "compose_file": str(source),
    })
    assert isinstance(result, ToolResult)
    assert result.success is False
    assert "not approved" in result.output
    assert not any("up" in args for args, _ in calls)
    adapter.request_approval.assert_awaited_once()


@pytest.mark.parametrize("attributes,category", [
    ({"privileged": True}, "privileged"),
    ({"cap_add": ["SYS_ADMIN"]}, "added_capabilities"),
    ({"devices": [{"source": "/dev/fake", "target": "/dev/fake"}]}, "devices"),
    ({"pid": "host"}, "host_namespaces"),
    ({"ipc": "host"}, "host_namespaces"),
    ({"network_mode": "host"}, "host_network"),
    ({"gpus": "all"}, "gpu_access"),
    ({"volumes": [{"type": "bind", "source": "/var/run/docker.sock",
                  "target": "/var/run/docker.sock"}]}, "socket_binds"),
    ({"volumes": [{"type": "bind", "source": "/run/user/1000",
                  "target": "/host-sockets"}]}, "socket_binds"),
    ({"volumes": [{"type": "bind", "source": "/etc/passwd",
                  "target": "/host-passwd"}]}, "sensitive_mounts"),
    ({"future_security_knob": True}, "unrecognized_service_settings"),
    ({"security_opt": ["seccomp:unconfined"]}, "security_options"),
    ({"build": {"context": "/project", "privileged": True}}, "build_permissions"),
])
def test_effective_risks_require_review(attributes, category):
    assert category in ContainerSafetyHooks().evaluate_compose({"services": {"app": attributes}})


def test_compose_path_checks_do_not_change_ordinary_mount_policy():
    policy = ContainerSafetyHooks()
    assert policy._is_sensitive_path("/etc/passwd") is False
    assert policy._is_sensitive_path("/home/user/project") is False
    assert policy.evaluate_compose({"services": {"app": {
        "volumes": [{"type": "bind", "source": "/home/user/project", "target": "/workspace"}],
    }}}) == []


@pytest.fixture
def compose_engine(monkeypatch):
    if shutil.which("docker") is None:
        pytest.skip("Docker Compose CLI is unavailable")
    check = subprocess.run(["docker", "compose", "version"], capture_output=True)
    if check.returncode:
        pytest.skip("Docker Compose config is unavailable")
    # No real daemon calls in these tests, even if a production call path changes.
    monkeypatch.setenv("DOCKER_HOST", "unix:///nonexistent-compose-policy-test.sock")
    for name in (
        "COMPOSE_PROFILES", "COMPOSE_FILE", "COMPOSE_ENV_FILES", "COMPOSE_DISABLE_ENV_FILE"
    ):
        monkeypatch.delenv(name, raising=False)
    runtime = ContainerRuntime()
    runtime._runtime = "docker"
    real_run = runtime.run
    observed = []

    async def config_only(*args, **kwargs):
        assert args[0] == "compose" and "config" in args, "Only config is permitted"
        observed.append((args, kwargs))
        return await real_run(*args, **kwargs)

    runtime.run = config_only
    return runtime, observed


@pytest.mark.asyncio
@pytest.mark.parametrize("risky", [False, True])
async def test_real_core_no_adapter_direct_execute(compose_engine, tmp_path, risky):
    """A benign checked plan needs no approval system; risky plans still fail closed."""
    from amplifier_core.coordinator import ModuleCoordinator
    from amplifier_core.models import ToolResult

    coordinator = ModuleCoordinator()
    assert coordinator.approval_system is None
    tool = await mount_tool(coordinator)
    policy = await mount_safety(coordinator)
    runtime, observed = compose_engine
    tool.runtime = runtime
    tool.provisioner.runtime = runtime
    tool.provisioner.get_container_home = AsyncMock(return_value="/root")
    tool.store = MetadataStore(base_dir=tmp_path / "metadata")
    tool._preflight_passed = True
    source = write_source(
        tmp_path,
        **({"privileged": True} if risky else {}),
        read_only=True,
        environment={"SETTING": "synthetic-value"},
        ports=[{"target": 80, "published": "8080"}],
        volumes=[{"type": "bind", "source": str(tmp_path / "data"), "target": "/data"}],
    )
    original = source.read_text()
    manager = ComposeManager(runtime)
    prepared = await manager.prepare(str(source), "test-stack")
    expected = json.loads(prepared.canonical)
    assert bool(policy.evaluate_compose(expected)) is risky
    config_run = runtime.run
    attempted = []
    primary = []

    async def only_config_is_real(*args, **kwargs):
        if "config" in args:
            return await config_run(*args, **kwargs)
        if "up" in args:
            frozen = Path(args[args.index("-f") + 1])
            assert json.loads(frozen.read_text()) == expected
            assert kwargs["env"] == dict(os.environ)
            assert args[args.index("--project-directory") + 1] == str(tmp_path)
            attempted.append(frozen)
        elif args[0] == "run":
            primary.append(args)
            return CommandResult(0, "synthetic-id\n", "")
        elif "ps" in args:
            return CommandResult(0, '[{"Service":"app","State":"running"}]', "")
        # Version/network detection and primary execution are mocked too.
        return CommandResult(0, "", "")

    runtime.run = only_config_is_real
    result = await tool.execute({
        "operation": "create", "name": "test-stack", "compose_file": str(source),
        "mount_cwd": False, "forward_git": False, "forward_gh": False,
        "forward_ssh": False, "dotfiles_skip": True, "env_passthrough": "none",
    })
    assert isinstance(result, ToolResult)
    assert result.success is not risky
    assert len(attempted) == len(primary) == int(not risky)
    assert all(not path.exists() for path in attempted)
    assert source.read_text() == original
    assert all("config" in args for args, _ in observed)
    if risky:
        assert "approval capability is unavailable" in result.output
        assert tool.store.load("test-stack") is None
    else:
        assert result.output["success"] is True
        assert result.output["container"] == "test-stack"
        assert tool.store.load("test-stack")["compose_file"] == str(source)


@pytest.mark.asyncio
@pytest.mark.parametrize("profiles", ["none", "dotenv", "env-files", "environment"])
async def test_real_engine_normalization_roundtrip(
    compose_engine, tmp_path, paired, monkeypatch, profiles
):
    runtime, observed = compose_engine
    project = tmp_path / "project"
    project.mkdir()
    env_content = "VALUE=expanded$$literal\n"
    if profiles in ("dotenv", "env-files"):
        env_content += "COMPOSE_PROFILES=dev\n"
    (project / ".env").write_text(env_content)
    if profiles == "env-files":
        first = project / "first.env"
        second = project / "second.env"
        first.write_text("VALUE=overridden\n")
        second.write_text(env_content)
        monkeypatch.setenv("COMPOSE_ENV_FILES", f"{first},{second}")
    if profiles == "environment":
        monkeypatch.setenv("COMPOSE_PROFILES", "dev")
    (project / "service.env").write_text("FROM_FILE=env-secret-sentinel\n")
    (project / "secret.txt").write_text("file-data-sentinel")
    (project / "config.txt").write_text("config-data")
    (project / "common.yml").write_text(
        "services:\n  common:\n    image: alpine:3.19\n    env_file: service.env\n"
    )
    (project / "base.yml").write_text(
        "services:\n  base:\n    extends:\n      file: common.yml\n      service: common\n"
        "    environment:\n      VALUE: ${VALUE}\n"
    )
    (project / "nested").mkdir()
    (project / "nested" / "leaf.yml").write_text(
        "services:\n  leaf:\n    image: alpine:3.19\n    volumes:\n      - ./leaf-data:/data\n"
    )
    (project / "extra.yml").write_text(
        "include:\n  - nested/leaf.yml\nservices:\n  cache:\n    image: redis:7\n"
    )
    source = project / "compose.yml"
    source.write_text(
        "include:\n  - extra.yml\nservices:\n"
        "  app:\n    extends:\n      file: base.yml\n      service: base\n"
        "    build:\n      context: .\n      dockerfile: Dockerfile\n"
        "    volumes:\n      - ./data:/data\n"
        "    configs: [settings]\n    secrets: [key]\n"
        "    command: [echo, '$$HOME']\n"
        "  device-profile:\n    image: alpine:3.19\n    profiles: [dev]\n    privileged: true\n"
        "configs:\n  settings:\n    file: ./config.txt\n"
        "secrets:\n  key:\n    file: ./secret.txt\n"
    )
    coordinator, policy = paired
    plan = await ComposeManager(runtime).prepare(str(source), "test-stack")
    data = json.loads(plan.canonical)
    assert "include" not in data
    assert "extends" not in data["services"]["app"]
    assert "env_file" not in data["services"]["app"]
    assert data["services"]["app"]["environment"]["FROM_FILE"] == "env-secret-sentinel"
    assert data["services"]["app"]["volumes"][0]["source"] == str(project / "data")
    assert data["services"]["leaf"]["volumes"][0]["source"] == str(project / "nested" / "leaf-data")
    assert data["services"]["app"]["build"]["context"] == str(project)
    assert data["configs"]["settings"]["file"] == str(project / "config.txt")
    assert data["secrets"]["key"]["file"] == str(project / "secret.txt")
    if profiles != "none":
        assert "privileged" in policy.evaluate_compose(data)
    else:
        assert "device-profile" not in data["services"]

    # Intercept only up: all source and frozen-plan config resolutions are real.
    config_run = runtime.run
    ran_up = []

    async def config_or_fake_up(*args, **kwargs):
        if "up" not in args:
            return await config_run(*args, **kwargs)
        frozen = Path(args[args.index("-f") + 1])
        assert stat.S_IMODE(frozen.stat().st_mode) == 0o600
        assert json.loads(frozen.read_text()) == data
        assert kwargs["cwd"] == os.getcwd()
        ran_up.append(frozen)
        return CommandResult(0, "", "")

    runtime.run = config_or_fake_up
    result = await ComposeManager(runtime).guarded_up(
        str(source), "test-stack", coordinator, policy
    )
    assert result.success, result.stderr
    assert len(ran_up) == 1 and not ran_up[0].exists()
    assert all("config" in args for args, _ in observed)
    request = coordinator.approval_system.request_approval
    assert request.await_count == int(profiles != "none")
    assert "env-secret-sentinel" not in str(request.call_args)
    assert "expanded" not in str(request.call_args)


@pytest.mark.asyncio
@pytest.mark.parametrize("external_data_only", [False, True])
async def test_real_engine_changed_settings_vs_external_file_data(
    compose_engine, tmp_path, paired, external_data_only
):
    runtime, _ = compose_engine
    source = tmp_path / "compose.yml"
    data_file = tmp_path / "data.txt"
    env_file = tmp_path / "service.env"
    data_file.write_text("old external data")
    env_file.write_text("SETTING=old\n")
    source.write_text(
        "services:\n  app:\n    image: alpine:3.19\n    privileged: true\n"
        "    env_file: service.env\n    configs: [data]\n"
        "configs:\n  data:\n    file: ./data.txt\n"
    )
    coordinator, policy = paired

    async def approve(**kwargs):
        if external_data_only:
            data_file.write_text("new external data")
        else:
            env_file.write_text("SETTING=new-secret-sentinel\n")
        return "allow"

    coordinator.approval_system.request_approval.side_effect = approve
    config_run = runtime.run
    attempted = []

    async def no_real_up(*args, **kwargs):
        if "up" in args:
            attempted.append(args)
            return CommandResult(0, "", "")
        return await config_run(*args, **kwargs)

    runtime.run = no_real_up
    result = await ComposeManager(runtime).guarded_up(
        str(source), "test-stack", coordinator, policy
    )
    assert result.success is external_data_only
    assert len(attempted) == int(external_data_only)
    if not external_data_only:
        assert "changed" in result.stderr
    assert "new-secret-sentinel" not in result.stderr