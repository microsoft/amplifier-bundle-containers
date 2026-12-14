"""Safety policies for container operations.

Provides approval gates for dangerous container operations, session-scoped
cleanup, and container count limits. This is an OPTIONAL behavior — include
it for environments where safety policies are desired.
"""

from __future__ import annotations

import logging
import os
import re
import stat
from typing import Any

from amplifier_core.models import HookResult

__amplifier_module_type__ = "hook"

logger = logging.getLogger(__name__)

COMPOSE_POLICY_CAPABILITY = "containers.compose_policy.v1"

# Understood service fields; unknown engine fields (e.g. host-executing `provider`) require review.
_KNOWN_SERVICE_FIELDS = set("""
attach annotations blkio_config build cap_add cap_drop cgroup cgroup_parent
command configs container_name cpu_count cpu_percent cpu_period cpu_quota cpu_rt_period
cpu_rt_runtime cpu_shares cpus cpuset credential_spec depends_on deploy develop
device_cgroup_rules devices dns dns_opt dns_search domainname entrypoint environment
expose extra_hosts gpus group_add healthcheck hostname image init ipc isolation labels
label_file links logging mac_address mem_limit mem_reservation mem_swappiness memswap_limit
network_mode networks oom_kill_disable oom_score_adj pid pids_limit platform ports
post_start pre_stop privileged profiles pull_policy read_only restart runtime scale
secrets security_opt shm_size stdin_open stop_grace_period stop_signal storage_opt
sysctls tmpfs tty ulimits use_api_socket user userns_mode uts volumes volumes_from
working_dir
""".split())

_REMOTE_CONTEXT_SCHEME_RE = re.compile(r"^(?:https?|git|ssh)://")
_ADDITIONAL_CONTEXT_SCHEME_RE = re.compile(r"^(?:https?|git|ssh|docker-image)://")
_ANY_SCHEME_RE = re.compile(r"^[A-Za-z][A-Za-z0-9+.-]*://")
_ENV_VAR_NAME_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")

_ELEVATED_SERVICE_KEYS = (
    "cgroup", "cgroup_parent", "credential_spec", "develop", "isolation",
    "post_start", "pre_stop", "runtime", "sysctls", "use_api_socket",
    "volumes_from", "storage_opt", "label_file", "oom_kill_disable",
)

def _has_bake_interpolation(value: Any) -> bool:
    """Return True if a build configuration contains buildx HCL interpolation tokens."""
    if isinstance(value, str):
        return "${" in value or "%{" in value
    if isinstance(value, dict):
        return any(
            _has_bake_interpolation(k) or _has_bake_interpolation(v) for k, v in value.items()
        )
    if isinstance(value, list):
        return any(_has_bake_interpolation(item) for item in value)
    return False


# Paths that require approval when used as bind mount sources
DEFAULT_SENSITIVE_PREFIXES = (
    "/",
    "/etc",
    "/var",
    "/root",
    "/home",
    "/boot",
    "/sys",
    "/proc",
)


class ContainerSafetyHooks:
    """Hook handler that enforces safety policies on container operations."""

    def __init__(self, config: dict[str, Any] | None = None) -> None:
        self.config = config or {}
        self.require_approval = set(
            self.config.get(
                "require_approval_for",
                [
                    "gpu_access",
                    "host_network",
                    "sensitive_mounts",
                    "ssh_forwarding",
                    "all_env_passthrough",
                    "destroy_all",
                ],
            )
        )
        self.sensitive_prefixes = tuple(
            self.config.get("sensitive_mount_prefixes", DEFAULT_SENSITIVE_PREFIXES)
        )
        self.max_containers = self.config.get("max_containers_per_session", 10)
        self.auto_cleanup = self.config.get("auto_cleanup_on_session_end", True)
        self._session_containers: list[str] = []

    def _classify_resolved_path(self, resolved: str) -> str | None:
        """Classify an already-resolved host path as socket, ssh, or sensitive."""
        try:
            is_socket = stat.S_ISSOCK(os.stat(resolved).st_mode)
        except OSError:
            is_socket = False
        if (
            is_socket
            or resolved.endswith((".sock", ".socket"))
            or resolved == "/run"
            or resolved.startswith("/run/")
        ):
            return "socket"
        if "ssh_forwarding" in self.require_approval and ".ssh" in resolved.split("/"):
            return "ssh"
        if "sensitive_mounts" in self.require_approval:
            expanded_prefixes = {
                p.rstrip("/")
                for prefix in self.sensitive_prefixes
                for p in (prefix, os.path.realpath(prefix))
            }
            if (
                self._is_sensitive_path(resolved)
                or resolved.rstrip("/") in expanded_prefixes
                or any(
                    resolved.startswith(p + "/")
                    for p in expanded_prefixes
                    if p not in ("", "/home", os.path.realpath("/home").rstrip("/"))
                )
            ):
                return "sensitive"
        return None

    def _classify_host_path(
        self,
        raw_path: str,
        *,
        base_dir: str | None = None,
        cwd: str | None = None,
        allow_url: bool = False,
        allow_docker_image: bool = False,
        allow_cwd: bool = False,
    ) -> str | None:
        """Classify a host path reference, also checking URL-like strings as local paths."""
        if not raw_path:
            return None
        candidate = raw_path
        if (allow_url or allow_cwd) and candidate.startswith("cwd://"):
            candidate = candidate[6:]
        elif allow_url and _ANY_SCHEME_RE.match(candidate):
            allowed_re = _ADDITIONAL_CONTEXT_SCHEME_RE if allow_docker_image else _REMOTE_CONTEXT_SCHEME_RE
            if not allowed_re.match(candidate):
                return "unrecognized_scheme"
            # Do not return early: buildx can fall back to interpreting URL-like strings locally.
        # Check both literal and ~-expanded forms, and both realpath(p) and
        # realpath(normpath(p)) to match engines that lexically collapse '..'
        # before resolving symlinks (e.g. /bin/../etc on merged-/usr Linux).
        forms = {candidate, os.path.expanduser(candidate)}
        bases = [b for b in (base_dir, cwd) if b] or [None]
        for form in forms:
            targets = [form] if os.path.isabs(form) else [
                os.path.join(base, form) if base else form for base in bases
            ]
            for target in targets:
                for resolved in (
                    os.path.realpath(target),
                    os.path.realpath(os.path.normpath(target)),
                ):
                    if kind := self._classify_resolved_path(resolved):
                        return kind
        return None

    def evaluate_compose(
        self,
        data: dict[str, Any],
        *,
        base_dir: str | None = None,
        cwd: str | None = None,
    ) -> list[str]:
        """Return readable, non-secret risk summaries for an engine-resolved Compose plan."""
        risks: list[str] = []
        unknown_top = sorted(
            k for k in data
            if k not in {"name", "services", "networks", "volumes", "configs", "secrets"}
            and not k.startswith("x-")
        )
        if unknown_top:
            risks.append(f"unrecognized top-level sections: {', '.join(unknown_top)}")

        for svc_name, service in data["services"].items():
            if not isinstance(service, dict):
                risks.append(f"service '{svc_name}': invalid configuration")
                continue
            unknown_svc = sorted(
                k for k in service if k not in _KNOWN_SERVICE_FIELDS and not k.startswith("x-")
            )
            if unknown_svc:
                risks.append(
                    f"service '{svc_name}': unrecognized settings ({', '.join(unknown_svc)})"
                )
            if service.get("privileged"):
                risks.append(f"service '{svc_name}': privileged mode")
            if service.get("cap_add"):
                risks.append(f"service '{svc_name}': added capabilities")
            deploy_devices = (
                service.get("deploy", {}).get("resources", {}).get("reservations", {}).get("devices")
            )
            if (
                service.get("devices")
                or service.get("device_cgroup_rules")
                or service.get("blkio_config")
                or deploy_devices
            ):
                risks.append(f"service '{svc_name}': host device access")
            if any(service.get(key) == "host" for key in ("pid", "ipc", "uts", "userns_mode")):
                risks.append(f"service '{svc_name}': host namespace sharing")
            if service.get("network_mode") == "host" and "host_network" in self.require_approval:
                risks.append(f"service '{svc_name}': host network mode")
            if (
                str(service.get("network_mode", "")).startswith(("container:", "service:"))
                or service.get("pid") not in (None, "", "private")
                or service.get("ipc") not in (None, "", "private", "shareable")
            ):
                risks.append(f"service '{svc_name}': shared namespaces")
            if service.get("gpus") and "gpu_access" in self.require_approval:
                risks.append(f"service '{svc_name}': GPU access")
            elevated = [k for k in _ELEVATED_SERVICE_KEYS if service.get(k)]
            if elevated:
                risks.append(f"service '{svc_name}': elevated settings ({', '.join(elevated)})")
            if any(
                opt not in ("no-new-privileges", "no-new-privileges:true")
                for opt in service.get("security_opt", [])
            ):
                risks.append(f"service '{svc_name}': custom security_opt")

            for volume in service.get("volumes", []):
                vtype = volume.get("type")
                if vtype == "bind":
                    bind = volume.get("bind", {})
                    if bind.get("propagation") not in (None, "", "rprivate") or bind.get("selinux"):
                        risks.append(f"service '{svc_name}': custom bind propagation/selinux")
                    source = volume.get("source", "")
                    target = volume.get("target", "")
                    kind = self._classify_host_path(source, base_dir=base_dir)
                    if kind or target.endswith((".sock", ".socket")):
                        risks.append(
                            f"service '{svc_name}': {kind or 'socket'} bind mount '{source}'"
                        )
                elif vtype not in ("volume", "tmpfs"):
                    risks.append(f"service '{svc_name}': unrecognized mount type '{vtype}'")

            build = service.get("build")
            if build and _has_bake_interpolation(build):
                risks.append(f"service '{svc_name}': build contains template interpolation")
            if isinstance(build, str):
                if kind := self._classify_host_path(
                    build, base_dir=base_dir, cwd=cwd, allow_url=True
                ):
                    risks.append(f"service '{svc_name}': {kind} build context '{build}'")
            elif isinstance(build, dict):
                if (
                    any(build.get(k) for k in ("privileged", "entitlements", "ssh", "isolation"))
                    or build.get("network") == "host"
                ):
                    risks.append(f"service '{svc_name}': elevated build permissions")
                ctx_base = base_dir
                ctx_val = build.get("context")
                if isinstance(ctx_val, str):
                    if kind := self._classify_host_path(
                        ctx_val, base_dir=base_dir, cwd=cwd, allow_url=True
                    ):
                        risks.append(f"service '{svc_name}': {kind} build context '{ctx_val}'")
                    if not _REMOTE_CONTEXT_SCHEME_RE.match(ctx_val):
                        local_ctx = ctx_val[6:] if ctx_val.startswith("cwd://") else ctx_val
                        expanded_ctx = os.path.expanduser(local_ctx)
                        anchor = cwd if ctx_val.startswith("cwd://") and cwd else base_dir
                        ctx_base = (
                            expanded_ctx
                            if os.path.isabs(expanded_ctx) or not anchor
                            else os.path.join(anchor, expanded_ctx)
                        )
                if isinstance(build.get("dockerfile"), str):
                    df = build["dockerfile"]
                    if kind := self._classify_host_path(
                        df, base_dir=ctx_base, cwd=cwd, allow_cwd=True
                    ):
                        risks.append(f"service '{svc_name}': {kind} dockerfile '{df}'")
                extra_ctx = build.get("additional_contexts")
                extra_paths: list[str] = []
                if isinstance(extra_ctx, dict):
                    extra_paths = [v for v in extra_ctx.values() if isinstance(v, str)]
                elif isinstance(extra_ctx, list):
                    extra_paths = [
                        item.split("=", 1)[1]
                        for item in extra_ctx
                        if isinstance(item, str) and "=" in item
                    ]
                for bpath in extra_paths:
                    if kind := self._classify_host_path(
                        bpath,
                        base_dir=base_dir,
                        cwd=cwd,
                        allow_url=True,
                        allow_docker_image=True,
                    ):
                        risks.append(f"service '{svc_name}': {kind} additional_context '{bpath}'")

        for vol_name, volume in (data.get("volumes") or {}).items():
            if not isinstance(volume, dict):
                continue
            if volume.get("driver_opts") or volume.get("driver") not in (None, "local"):
                risks.append(f"volume '{vol_name}': custom driver settings")
            if volume.get("external"):
                risks.append(f"volume '{vol_name}': external resource")
        for net_name, network in (data.get("networks") or {}).items():
            if not isinstance(network, dict):
                continue
            ipam = network.get("ipam") or {}
            if (
                network.get("driver_opts")
                or network.get("driver") not in (None, "bridge")
                or ipam.get("driver") not in (None, "default")
                or ipam.get("options")
            ):
                risks.append(f"network '{net_name}': custom driver settings")
            if network.get("external"):
                risks.append(f"network '{net_name}': external resource")
        for res_kind in ("configs", "secrets"):
            for res_name, resource in (data.get(res_kind) or {}).items():
                if not isinstance(resource, dict):
                    continue
                file_path = resource.get("file")
                if isinstance(file_path, str):
                    if "," in file_path or _has_bake_interpolation(file_path):
                        risks.append(
                            f"{res_kind[:-1]} '{res_name}': file path contains option/template syntax"
                        )
                    elif kind := self._classify_host_path(file_path, base_dir=base_dir, cwd=cwd):
                        risks.append(
                            f"{res_kind[:-1]} '{res_name}': {kind} host file '{file_path}'"
                        )
                env_name = resource.get("environment")
                if isinstance(env_name, str) and not _ENV_VAR_NAME_RE.match(env_name):
                    risks.append(f"{res_kind[:-1]} '{res_name}': non-identifier environment name")
                if resource.get("external"):
                    risks.append(f"{res_kind[:-1]} '{res_name}': external resource")
        return sorted(set(risks))

    async def handle_tool_pre(self, event: str, data: dict[str, Any]) -> HookResult:
        """Inspect container tool calls and enforce policies."""
        tool_name = data.get("tool_name", "")
        tool_input = data.get("tool_input", {})

        if tool_name != "containers":
            return HookResult(action="continue")

        operation = tool_input.get("operation", "")
        reasons: list[str] = []

        # Check: GPU access
        if (
            operation == "create"
            and tool_input.get("gpu")
            and "gpu_access" in self.require_approval
        ):
            reasons.append("GPU passthrough requested (--gpus all)")

        # Check: Host network
        if (
            operation == "create"
            and tool_input.get("network") == "host"
            and "host_network" in self.require_approval
        ):
            reasons.append("Host network mode requested (no network isolation)")

        # Check: Sensitive mounts
        if operation == "create" and "sensitive_mounts" in self.require_approval:
            for mount in tool_input.get("mounts", []):
                host_path = mount.get("host", "")
                if self._is_sensitive_path(host_path):
                    reasons.append(f"Sensitive host path mount: {host_path}")

        # Check: SSH forwarding
        if (
            operation == "create"
            and tool_input.get("forward_ssh")
            and "ssh_forwarding" in self.require_approval
        ):
            reasons.append("SSH key forwarding requested (private key access)")

        # Check: All env passthrough
        if (
            operation == "create"
            and tool_input.get("env_passthrough") == "all"
            and "all_env_passthrough" in self.require_approval
        ):
            reasons.append("All environment variables requested (may include secrets)")

        # Check: Destroy all
        if operation == "destroy_all" and "destroy_all" in self.require_approval:
            reasons.append("Destroying ALL managed containers")

        # Check: Container limit
        if operation == "create" and len(self._session_containers) >= self.max_containers:
            return HookResult(
                action="deny",
                reason=(
                    f"Container limit reached ({self.max_containers}). "
                    "Destroy existing containers before creating new ones."
                ),
            )

        if reasons:
            return HookResult(
                action="ask_user",
                approval_prompt=(
                    "Container safety review required:\n"
                    + "\n".join(f"  - {r}" for r in reasons)
                    + "\n\nAllow this operation?"
                ),
            )

        return HookResult(action="continue")

    async def handle_tool_post(self, event: str, data: dict[str, Any]) -> HookResult:
        """Track containers created in this session."""
        tool_name = data.get("tool_name", "")
        tool_input = data.get("tool_input", {})
        tool_output = data.get("tool_output", {})

        if tool_name != "containers":
            return HookResult(action="continue")

        operation = tool_input.get("operation", "")

        # Track created containers
        if operation == "create" and isinstance(tool_output, dict):
            container_name = tool_output.get("container")
            if container_name and tool_output.get("success"):
                self._session_containers.append(container_name)

        # Track destroyed containers
        if operation in ("destroy", "destroy_all") and isinstance(tool_output, dict):
            if operation == "destroy":
                container_name = tool_input.get("container", "")
                if container_name in self._session_containers:
                    self._session_containers.remove(container_name)
            elif operation == "destroy_all":
                self._session_containers.clear()

        return HookResult(action="continue")

    async def handle_session_end(self, event: str, data: dict[str, Any]) -> HookResult:
        """Clean up non-persistent containers when session ends."""
        if not self.auto_cleanup or not self._session_containers:
            return HookResult(action="continue")

        logger.info(
            "Session ending — cleaning up %d container(s): %s",
            len(self._session_containers),
            ", ".join(self._session_containers),
        )
        # The actual cleanup is best-effort — we emit the intent
        # and the orchestrator/tool handles execution
        return HookResult(
            action="continue",
            data={"cleanup_containers": list(self._session_containers)},
        )

    def _is_sensitive_path(self, path: str) -> bool:
        """Check if a host path is considered sensitive."""
        if not path:
            return False
        # Exact match on sensitive prefixes (but not subdirs of /home/user/projects)
        # /home is sensitive, /home/user/projects/myapp is not
        normalized = path.rstrip("/")
        for prefix in self.sensitive_prefixes:
            prefix = prefix.rstrip("/")
            if normalized == prefix:
                return True
        return False


async def mount(coordinator: Any, config: dict[str, Any] | None = None) -> Any:
    """Amplifier module mount point."""
    hooks = ContainerSafetyHooks(config=config)
    # A paired tool queries this at execution time, including direct execute().
    # Refuse an unsupported coordinator rather than silently claiming protection.
    coordinator.register_capability(COMPOSE_POLICY_CAPABILITY, hooks)

    # Register hook handlers
    if hasattr(coordinator, "hooks"):
        coordinator.hooks.register("tool:pre", hooks.handle_tool_pre)
        coordinator.hooks.register("tool:post", hooks.handle_tool_post)
        coordinator.hooks.register("session:end", hooks.handle_session_end)

    return hooks
