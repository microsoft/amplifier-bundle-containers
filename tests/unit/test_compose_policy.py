"""Focused unit tests for the optional Compose safety boundary."""

from __future__ import annotations

import json
import os
import stat
import sys
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

sys.path.insert(0, str(Path(__file__).parents[2] / "modules" / "hooks-container-safety"))

from amplifier_module_hooks_container_safety import (
    COMPOSE_POLICY_CAPABILITY,
    ContainerSafetyHooks,
    mount as mount_safety,
)
from amplifier_module_tool_containers import ContainersTool, MetadataStore
from amplifier_module_tool_containers.compose import ComposeManager
from amplifier_module_tool_containers.runtime import CommandResult, ContainerRuntime


class ApprovalDecision(str):
    """Matches Amplifier Unified's str-subclass approval reply."""

    def __new__(cls, decision: str, comment: str | None = None):
        value = super().__new__(cls, decision)
        value.comment = comment
        return value


def _coordinator(response: object = "allow", *, with_approval: bool = True):
    capabilities: dict[str, object] = {}
    coord = SimpleNamespace(
        session_id="test-session",
        get_capability=capabilities.get,
        register_capability=capabilities.__setitem__,
        hooks=SimpleNamespace(register=lambda *a, **kw: None),
        approval_system=(
            SimpleNamespace(request_approval=AsyncMock(return_value=response))
            if with_approval
            else None
        ),
    )
    return coord, capabilities


def _benign_plan(extra: dict | None = None) -> dict:
    plan: dict = {
        "name": "demo",
        "services": {
            "app": {
                "image": "python:3.12-slim",
                "environment": {"APP_SECRET": "do-not-leak-me-12345"},
                "volumes": [
                    {"type": "bind", "source": "/home/dev/project", "target": "/workspace"}
                ],
            }
        },
    }
    if extra:
        plan.update(extra)
    return plan


@pytest.mark.asyncio
async def test_benign_plan_and_x_anchors_run_without_approval_adapter(tmp_path: Path):
    """Benign normalized plans (including x-* anchors) run once via frozen 0600 JSON."""
    hooks = ContainerSafetyHooks()
    plan_data = _benign_plan({"x-common": {"restart": "unless-stopped"}})
    assert hooks.evaluate_compose(plan_data) == []

    compose_file = tmp_path / "compose.yml"
    compose_file.write_text("services:\n  app:\n    image: python:3.12-slim\n")

    calls: list[tuple[tuple[str, ...], str | None, int | None]] = []
    runtime = ContainerRuntime()
    runtime._runtime = "docker"

    async def _run(*args: str, **kwargs: object) -> CommandResult:
        if "config" in args:
            return CommandResult(0, json.dumps(plan_data), "")
        if "up" in args:
            f_idx = args.index("-f") + 1
            frozen_path = Path(args[f_idx])
            mode = stat.S_IMODE(os.stat(frozen_path).st_mode)
            calls.append((args, frozen_path.read_text(), mode))
            return CommandResult(0, "", "")
        return CommandResult(0, "", "")

    runtime.run = _run  # type: ignore[assignment]
    coord, _ = _coordinator(with_approval=False)
    res = await ComposeManager(runtime).guarded_up(str(compose_file), "demo", coord, hooks)
    assert res.success is True
    assert len(calls) == 1
    _, frozen_text, mode = calls[0]
    assert mode == 0o600
    assert json.loads(frozen_text) == plan_data


@pytest.mark.parametrize(
    "case,plan",
    [
        ("privileged", {"services": {"app": {"image": "alpine", "privileged": True}}}),
        ("cap_add", {"services": {"app": {"image": "alpine", "cap_add": ["SYS_ADMIN"]}}}),
        ("host_net", {"services": {"app": {"image": "alpine", "network_mode": "host"}}}),
        (
            "docker_sock",
            {
                "services": {
                    "app": {
                        "image": "alpine",
                        "volumes": [
                            {"type": "bind", "source": "/var/run/docker.sock", "target": "/var/run/docker.sock"}
                        ],
                    }
                }
            },
        ),
        (
            "secret_ssh_file",
            {
                "services": {"app": {"image": "alpine"}},
                "secrets": {"key": {"file": "~/.ssh/id_rsa"}},
            },
        ),
        (
            "config_etc_shadow",
            {
                "services": {"app": {"image": "alpine"}},
                "configs": {"shadow": {"file": "/etc/shadow"}},
            },
        ),
        (
            "build_ssh_context",
            {
                "services": {
                    "app": {"build": {"context": "~/.ssh", "dockerfile": "Dockerfile"}}
                }
            },
        ),
        (
            "build_sensitive_additional_context",
            {
                "services": {
                    "app": {
                        "build": {
                            "context": "/home/dev/project",
                            "additional_contexts": {"etc": "/etc"},
                        }
                    }
                }
            },
        ),
    ],
)
def test_evaluate_compose_flags_elevated_settings_and_sensitive_host_files(case: str, plan: dict):
    hooks = ContainerSafetyHooks()
    risks = hooks.evaluate_compose(plan)
    assert risks, f"Expected risk for {case}"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "reply,with_approval,expect_ok",
    [
        ("allow", True, True),
        (ApprovalDecision("allow", "ok"), True, True),
        ("deny", True, False),
        ("approve", True, False),
        (None, False, False),
    ],
)
async def test_risky_plan_approval_decisions_and_non_secret_prompt(
    tmp_path: Path, reply: object, with_approval: bool, expect_ok: bool
):
    hooks = ContainerSafetyHooks()
    risky_plan = _benign_plan()
    risky_plan["services"]["app"]["privileged"] = True
    compose_file = tmp_path / "compose.yml"
    compose_file.write_text("services:\n  app:\n    privileged: true\n")

    up_called = False
    runtime = ContainerRuntime()
    runtime._runtime = "docker"

    async def _run(*args: str, **kwargs: object) -> CommandResult:
        nonlocal up_called
        if "config" in args:
            return CommandResult(0, json.dumps(risky_plan), "")
        if "up" in args:
            up_called = True
            return CommandResult(0, "", "")
        return CommandResult(0, "", "")

    runtime.run = _run  # type: ignore[assignment]
    coord, _ = _coordinator(response=reply, with_approval=with_approval)
    res = await ComposeManager(runtime).guarded_up(str(compose_file), "demo", coord, hooks)

    assert res.success is expect_ok
    assert up_called is expect_ok
    if with_approval:
        prompt = coord.approval_system.request_approval.await_args.kwargs["prompt"]
        assert "privileged" in prompt
        assert "app" in prompt
        assert "do-not-leak-me-12345" not in prompt


@pytest.mark.asyncio
async def test_paired_tool_and_safety_hook_block_denied_compose_in_execute(tmp_path: Path):
    """Mounting hooks-container-safety registers capability and gates ContainersTool.execute()."""
    coord, caps = _coordinator(response="deny", with_approval=True)
    await mount_safety(coord)
    assert COMPOSE_POLICY_CAPABILITY in caps

    tool = ContainersTool(coordinator=coord)
    tool.store = MetadataStore(base_dir=tmp_path)
    tool.runtime._runtime = "docker"
    tool.provisioner.runtime = tool.runtime
    tool._preflight_passed = True
    tool._wrap_result = lambda r: r

    risky_plan = {"services": {"db": {"image": "postgres:16", "privileged": True}}}

    async def _run(*args: str, **kwargs: object) -> CommandResult:
        if "version" in args:
            return CommandResult(0, "Docker Compose v2", "")
        if "config" in args:
            return CommandResult(0, json.dumps(risky_plan), "")
        raise AssertionError(f"Unexpected runtime command after denial: {args}")

    tool.runtime.run = _run  # type: ignore[assignment]
    result = await tool.execute(
        {
            "operation": "create",
            "name": "denied-stack",
            "compose_content": "services:\n  db:\n    privileged: true\n",
        }
    )
    assert "error" in result
    assert "not approved" in result["error"].lower()
