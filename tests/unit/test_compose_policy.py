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
        (
            "unknown_service_provider_host_exec",
            {
                "services": {
                    "app": {"provider": {"type": "/tmp/run-on-host.sh"}}
                }
            },
        ),
        (
            "embedded_url_separator_in_bind_source",
            {
                "services": {
                    "app": {
                        "image": "alpine",
                        "volumes": [
                            {
                                "type": "bind",
                                "source": "/tmp/x://../../../../var/run/docker.sock",
                                "target": "/mnt/sock",
                            }
                        ],
                    }
                }
            },
        ),
        (
            "relative_dockerfile_against_build_context",
            {
                "services": {
                    "app": {
                        "build": {
                            "context": "/etc",
                            "dockerfile": "shadow",
                        }
                    }
                }
            },
        ),
        (
            "buildx_cwd_scheme_sensitive_path",
            {"services": {"app": {"build": {"context": "cwd:///etc"}}}},
        ),
        (
            "buildx_unknown_scheme_context",
            {"services": {"app": {"build": {"context": "x://../../../../.ssh"}}}},
        ),
        (
            "buildx_uppercase_http_scheme_context",
            {"services": {"app": {"build": {"context": "HTTP://127.0.0.1:9/../../../../../.ssh"}}}},
        ),
        (
            "buildx_git_url_traversal_fallback",
            {"services": {"app": {"build": {"context": "git://127.0.0.1:9/%zz/../../../../../../.ssh"}}}},
        ),
        (
            "buildx_docker_image_main_context",
            {"services": {"app": {"build": {"context": "docker-image://127.0.0.1:9/../../../../../.ssh"}}}},
        ),
        (
            "buildx_cwd_dockerfile",
            {"services": {"app": {"build": {"context": "/home/dev/project", "dockerfile": "cwd:///etc/hostname"}}}},
        ),
        (
            "lexical_dotdot_symlink_bind_collapse",
            {
                "services": {
                    "app": {
                        "image": "alpine",
                        "volumes": [{"type": "bind", "source": "/bin/../etc", "target": "/mnt/etc"}],
                    }
                }
            },
        ),
        (
            "lexical_dotdot_symlink_secret_file",
            {
                "services": {"app": {"image": "alpine"}},
                "secrets": {"s": {"file": "/bin/../etc/shadow"}},
            },
        ),
        (
            "buildx_hcl_dollar_interpolation",
            {"services": {"app": {"build": {"context": '/home/dev/project/${".ss"}h'}}}},
        ),
        (
            "buildx_hcl_percent_directive",
            {"services": {"app": {"build": {"context": "/home/dev/project/%{ if true }.ss%{ endif }h"}}}},
        ),
        (
            "buildx_hcl_secret_file_interpolation",
            {
                "services": {"app": {"build": {"context": "/home/dev/project", "secrets": ["k"]}}},
                "secrets": {"k": {"file": '/home/dev/project/${".ss"}h/id_probe'}},
            },
        ),
        (
            "buildx_secret_file_csv_injection",
            {
                "services": {"app": {"build": {"context": "/home/dev/project", "secrets": ["k"]}}},
                "secrets": {"k": {"file": "/home/dev/project/ok.txt,src=/etc/hostname"}},
            },
        ),
        (
            "buildx_secret_env_csv_injection",
            {
                "services": {"app": {"build": {"context": "/home/dev/project", "secrets": ["k"]}}},
                "secrets": {"k": {"environment": "X,env=,type=file,src=/etc/hostname"}},
            },
        ),
    ],
)
def test_evaluate_compose_flags_elevated_settings_and_sensitive_host_files(case: str, plan: dict):
    hooks = ContainerSafetyHooks()
    risks = hooks.evaluate_compose(plan, base_dir="/home/dev/project", cwd="/home/dev/project")
    assert risks, f"Expected risk for {case}"


def test_benign_remote_build_urls_and_docker_image_additional_context_stay_quiet():
    hooks = ContainerSafetyHooks()
    plan = {
        "services": {
            "app": {
                "build": {
                    "context": "https://github.com/example/app.git#main",
                    "additional_contexts": {"base": "docker-image://alpine:3.20"},
                }
            }
        }
    }
    assert hooks.evaluate_compose(plan, base_dir="/home/dev/project", cwd="/home/dev/project") == []


def test_relative_dockerfile_resolves_against_build_context_not_project_dir():
    hooks = ContainerSafetyHooks()
    # context is /home/dev/project/sub, dockerfile is ../../../../etc/shadow -> resolves to /etc/shadow
    plan = {
        "services": {
            "app": {
                "build": {
                    "context": "/home/dev/project/sub",
                    "dockerfile": "../../../../etc/shadow",
                }
            }
        }
    }
    risks = hooks.evaluate_compose(plan, base_dir="/home/dev")
    assert any("dockerfile" in r for r in risks)


@pytest.mark.asyncio
async def test_legacy_compose_up_timeout_reports_unknown_outcome():
    runtime = ContainerRuntime()
    runtime._runtime = "docker"
    runtime.run = AsyncMock(  # type: ignore[method-assign]
        return_value=CommandResult(-1, "", "Command timed out after 300s")
    )
    res = await ComposeManager(runtime).up("/tmp/compose.yml", "demo")
    assert res.success is False
    assert "unknown" in res.stderr.lower()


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
