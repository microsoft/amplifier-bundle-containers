"""Docker Compose lifecycle management via CLI."""

from __future__ import annotations

import hashlib
import json
import os
import tempfile
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from .runtime import ContainerRuntime

COMPOSE_POLICY_CAPABILITY = "containers.compose_policy.v1"


class ComposePolicyError(Exception):
    """A safe, fixed-text failure at the protected Compose boundary."""


@dataclass(frozen=True)
class PreparedCompose:
    """Resolved settings, not an immutable snapshot of external data files."""

    source: str
    project: str
    directory: str
    cwd: str
    runtime: str
    source_hash: str
    environment: dict[str, str] = field(repr=False)
    env_files: tuple[tuple[str, str], ...] = field(repr=False)
    canonical: str = field(repr=False)

    def identity(self, policy: dict[str, Any], session_id: str) -> str:
        binding = {
            **vars(self),
            "policy": policy,
            "session_id": session_id,
        }
        return hashlib.sha256(json.dumps(binding, sort_keys=True).encode()).hexdigest()


@dataclass
class ComposeResult:
    """Result of a Docker Compose CLI operation."""

    success: bool
    stdout: str
    stderr: str


class ComposeManager:
    """Manages Docker Compose lifecycle via CLI.

    Compose services are created as sibling containers on the Docker daemon.
    The primary workspace container joins the compose network to communicate
    with infrastructure services (databases, caches, etc.) by name.
    """

    def __init__(self, runtime: ContainerRuntime) -> None:
        self.runtime = runtime

    async def detect_compose(self) -> bool:
        """Check if docker compose (v2 plugin) is available."""
        result = await self.runtime.run("compose", "version", timeout=10)
        return result.returncode == 0

    async def prepare(self, compose_file: str, project_name: str) -> PreparedCompose:
        """Use the engine's resolver with the same source base/env/profile context."""
        source = os.path.abspath(compose_file)
        directory = os.path.dirname(source)
        environment = dict(os.environ)
        cwd = os.getcwd()
        # With explicit --project-directory, Compose defaults to that .env.
        # Freeze dotenv inputs too: they can select profiles or execution modes,
        # not merely interpolate service values. Explicit COMPOSE_ENV_FILES are
        # relative to the original cwd. The engine roundtrip below is the arbiter.
        env_paths = environment.get("COMPOSE_ENV_FILES", "").split(",")
        if not any(env_paths):
            dotenv = Path(directory) / ".env"
            disabled = environment.get("COMPOSE_DISABLE_ENV_FILE", "").lower() in ("true", "1")
            env_paths = [str(dotenv)] if not disabled and dotenv.exists() else []
        env_files = tuple(
            (os.path.abspath(path), Path(path).read_text()) for path in env_paths
        )
        runtime = await self.runtime.detect()
        if runtime is None:
            raise ComposePolicyError("Compose runtime is unavailable.")
        source_hash = hashlib.sha256(Path(source).read_bytes()).hexdigest()
        result = await self.runtime.run(
            "compose", "-f", source, "-p", project_name,
            "--project-directory", directory, "config", "--format", "json",
            timeout=60, env=environment, cwd=cwd,
        )
        if result.returncode != 0:
            # Resolver errors/warnings can contain interpolated secrets.
            raise ComposePolicyError("Compose effective configuration could not be resolved.")
        try:
            data = json.loads(result.stdout)
            if not isinstance(data, dict) or not isinstance(data.get("services"), dict):
                raise ValueError
            # These must have been merged by the engine, not deferred until up.
            if "include" in data or any(
                key in service
                for service in data["services"].values()
                for key in ("extends", "env_file")
            ):
                raise ValueError
        except (ValueError, TypeError):
            raise ComposePolicyError("Compose configuration is not fully normalized.") from None
        return PreparedCompose(
            source, project_name, directory, cwd, runtime, source_hash,
            environment, env_files, json.dumps(data, sort_keys=True),
        )

    async def guarded_up(
        self, compose_file: str, project_name: str, coordinator: Any, policy: Any
    ) -> ComposeResult:
        """Enforce optional policy even for direct execute, then run the checked plan."""
        startup_attempted = False
        try:
            plan = await self.prepare(compose_file, project_name)
            rules = policy.compose_policy()
            identity = plan.identity(rules, coordinator.session_id)
            risks = policy.evaluate_compose(json.loads(plan.canonical))
            if risks:
                approval = getattr(coordinator, "approval_system", None)
                request = getattr(approval, "request_approval", None)
                if not callable(request):
                    raise ComposePolicyError("Compose approval capability is unavailable.")
                # No service names, paths, expanded values, or arbitrary config in prompts.
                prompt = (
                    "Container Compose safety review required.\n"
                    f"Plan: {identity}\n"
                    "Risk categories: " + ", ".join(sorted(risks)) + "\n"
                    "External file data and image/build contents are not frozen.\n"
                    "Allow this exact plan?"
                )
                decision = await request(
                    prompt=prompt, options=["allow", "deny"], timeout=300.0, default="deny"
                )
                if decision != "allow":
                    raise ComposePolicyError("Compose operation was not approved.")

            # Always re-resolve; any change across approval invalidates the decision.
            current = await self.prepare(compose_file, project_name)
            active = coordinator.get_capability(COMPOSE_POLICY_CAPABILITY)
            if (
                active is not policy
                or current.identity(policy.compose_policy(), coordinator.session_id) != identity
            ):
                raise ComposePolicyError("Compose plan or execution context changed; retry review.")

            # Compose's JSON output is already interpolation-escaped. Roundtrip it
            # through the actual resolver rather than guessing dollar/path semantics.
            with tempfile.TemporaryDirectory(prefix="amp-compose-plan-") as private_dir:
                os.chmod(private_dir, 0o700)
                frozen = Path(private_dir) / "compose.json"
                fd = os.open(frozen, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
                with os.fdopen(fd, "w") as stream:
                    stream.write(plan.canonical)
                env_args = []
                for index, (_, content) in enumerate(plan.env_files):
                    env_path = Path(private_dir) / f"env-{index}"
                    fd = os.open(env_path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
                    with os.fdopen(fd, "w") as stream:
                        stream.write(content)
                    env_args.extend(["--env-file", str(env_path)])
                if not env_args:
                    env_args = ["--env-file", os.devnull]
                verified = await self.runtime.run(
                    "compose", "-f", str(frozen), "-p", plan.project,
                    "--project-directory", plan.directory, *env_args,
                    "config", "--format", "json",
                    timeout=60, env=plan.environment, cwd=plan.cwd,
                )
                if (
                    verified.returncode != 0
                    or json.dumps(json.loads(verified.stdout), sort_keys=True) != plan.canonical
                ):
                    raise ComposePolicyError("Compose cannot preserve the prepared configuration.")
                # Recheck context after the last await; up uses the captured env/cwd.
                detected = await self.runtime.detect()
                if (
                    dict(os.environ) != plan.environment or os.getcwd() != plan.cwd
                    or detected != plan.runtime
                    or coordinator.get_capability(COMPOSE_POLICY_CAPABILITY) is not policy
                    or plan.identity(policy.compose_policy(), coordinator.session_id) != identity
                ):
                    raise ComposePolicyError("Compose execution context changed; retry review.")
                startup_attempted = True
                result = await self.runtime.run(
                    "compose", "-f", str(frozen), "-p", plan.project,
                    "--project-directory", plan.directory, *env_args, "up", "-d",
                    timeout=300, env=plan.environment, cwd=plan.cwd,
                )
                # Do not return expanded config or engine output that may echo secrets.
                return ComposeResult(
                    result.returncode == 0, "",
                    "" if result.returncode == 0
                    else "Compose startup failed; inspect runtime state.",
                )
        except ComposePolicyError as exc:
            return ComposeResult(False, "", str(exc))
        except Exception:
            # Approval/adapter/resolution exceptions must fail closed without raw text.
            if startup_attempted:
                return ComposeResult(
                    False, "",
                    "Compose startup outcome is unknown after a runtime exception; "
                    "inspect state before retrying.",
                )
            return ComposeResult(
                False, "", "Compose policy check or execution failed; inspect state."
            )

    async def up(
        self,
        compose_file: str,
        project_name: str,
        detach: bool = True,
    ) -> ComposeResult:
        """Run docker compose up.

        Args:
            compose_file: Path to the compose YAML file on the host.
            project_name: Compose project name (used for network naming).
            detach: Run in detached mode (default True).
        """
        args = ["compose", "-f", compose_file, "-p", project_name, "up"]
        if detach:
            args.append("-d")
        result = await self.runtime.run(*args, timeout=300)
        return ComposeResult(
            success=result.returncode == 0,
            stdout=result.stdout,
            stderr=result.stderr,
        )

    async def down(self, project_name: str) -> ComposeResult:
        """Run docker compose down for a project.

        No -f flag needed — docker compose stores project metadata
        and can tear down by project name alone.
        """
        result = await self.runtime.run(
            "compose",
            "-p",
            project_name,
            "down",
            "--remove-orphans",
            timeout=120,
        )
        return ComposeResult(
            success=result.returncode == 0,
            stdout=result.stdout,
            stderr=result.stderr,
        )

    async def ps(self, project_name: str) -> list[dict[str, Any]]:
        """Get status of compose services.

        Returns a list of service dicts from ``docker compose ps --format json``.
        Returns empty list on failure.
        """
        result = await self.runtime.run(
            "compose",
            "-p",
            project_name,
            "ps",
            "--format",
            "json",
            timeout=10,
        )
        if result.returncode != 0:
            return []
        try:
            data = json.loads(result.stdout)
            # docker compose ps --format json may return a single object
            # or a list depending on version
            if isinstance(data, dict):
                return [data]
            return data if isinstance(data, list) else []
        except json.JSONDecodeError:
            # Some versions output one JSON object per line (not valid JSON array)
            services: list[dict[str, Any]] = []
            for line in result.stdout.strip().split("\n"):
                line = line.strip()
                if line:
                    try:
                        services.append(json.loads(line))
                    except json.JSONDecodeError:
                        continue
            return services

    async def get_network_name(self, project_name: str) -> str | None:
        """Get the default network created by compose for this project.

        Compose creates a network named ``{project}_default``.
        Returns the network name if it exists, None otherwise.
        """
        network_name = f"{project_name}_default"
        result = await self.runtime.run(
            "network",
            "inspect",
            network_name,
            timeout=10,
        )
        if result.returncode == 0:
            return network_name
        return None
