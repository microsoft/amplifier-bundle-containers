"""Safety policies for container operations.

Provides approval gates for dangerous container operations, session-scoped
cleanup, and container count limits. This is an OPTIONAL behavior — include
it for environments where safety policies are desired.
"""

from __future__ import annotations

import logging
import os
import stat
from typing import Any

from amplifier_core.models import HookResult

__amplifier_module_type__ = "hook"

logger = logging.getLogger(__name__)

COMPOSE_POLICY_CAPABILITY = "containers.compose_policy.v1"

# Fields with understood semantics. New engine fields require review, not a
# silent safe classification. Values/names are never copied into risk summaries.
COMPOSE_SERVICE_FIELDS = set("""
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

    def compose_policy(self) -> dict[str, Any]:
        """Serializable identity of the effective policy, bound into plan approval."""
        return {
            "version": 1,
            "require_approval_for": sorted(self.require_approval),
            "sensitive_mount_prefixes": list(self.sensitive_prefixes),
        }

    def evaluate_compose(self, data: dict[str, Any]) -> list[str]:
        """Classify the engine-resolved plan; no raw config in returned categories."""
        risks: set[str] = set()
        if set(data) - {"name", "services", "networks", "volumes", "configs", "secrets"}:
            risks.add("unrecognized_configuration")
        for service in data["services"].values():
            if set(service) - COMPOSE_SERVICE_FIELDS:
                risks.add("unrecognized_service_settings")
            if service.get("privileged"):
                risks.add("privileged")
            if service.get("cap_add"):
                risks.add("added_capabilities")
            if (
                service.get("devices") or service.get("device_cgroup_rules")
                or service.get("blkio_config")
            ):
                risks.add("devices")
            if any(service.get(key) == "host" for key in ("pid", "ipc", "uts", "userns_mode")):
                risks.add("host_namespaces")
            if service.get("network_mode") == "host" and "host_network" in self.require_approval:
                risks.add("host_network")
            if (
                str(service.get("network_mode", "")).startswith(("container:", "service:"))
                or service.get("pid") not in (None, "", "private")
                or service.get("ipc") not in (None, "", "private", "shareable")
            ):
                risks.add("shared_namespaces")
            if service.get("gpus") and "gpu_access" in self.require_approval:
                risks.add("gpu_access")
            # Security-related constructs whose full semantics aren't classified
            # here stay usable through explicit host approval.
            for key in (
                "cgroup", "cgroup_parent", "credential_spec", "develop", "isolation",
                "post_start", "pre_stop", "runtime", "sysctls", "use_api_socket",
                "volumes_from", "storage_opt", "label_file", "oom_kill_disable",
            ):
                if service.get(key):
                    risks.add("additional_security_settings")
            if any(
                opt not in ("no-new-privileges", "no-new-privileges:true")
                for opt in service.get("security_opt", [])
            ):
                risks.add("security_options")
            for volume in service.get("volumes", []):
                if set(volume) - {
                    "type", "source", "target", "read_only", "bind", "volume", "tmpfs", "consistency",
                }:
                    risks.add("unrecognized_mount_settings")
                if volume.get("type") == "bind":
                    bind = volume.get("bind", {})
                    if (
                        set(bind) - {"create_host_path", "propagation", "selinux"}
                        or bind.get("propagation") not in (None, "", "rprivate")
                        or bind.get("selinux")
                    ):
                        risks.add("bind_permissions")
                    source = os.path.realpath(volume.get("source", ""))
                    target = volume.get("target", "")
                    try:
                        socket_source = stat.S_ISSOCK(os.stat(source).st_mode)
                    except OSError:
                        socket_source = False  # May be a not-yet-created bind directory.
                    if (
                        socket_source or source.endswith((".sock", ".socket"))
                        or target.endswith((".sock", ".socket"))
                        or source == "/run" or source.startswith("/run/")
                    ):
                        risks.add("socket_binds")
                    if (
                        "sensitive_mounts" in self.require_approval
                        and (
                            self._is_sensitive_path(source)
                            or any(
                                source.startswith(prefix.rstrip("/") + "/")
                                for prefix in self.sensitive_prefixes
                                if prefix.rstrip("/") not in ("", "/home")
                            )
                        )
                    ):
                        risks.add("sensitive_mounts")
                    if (
                        "ssh_forwarding" in self.require_approval
                        and ".ssh" in source.split("/")
                    ):
                        risks.add("ssh_forwarding")
                elif volume.get("type") not in ("volume", "tmpfs"):
                    risks.add("unrecognized_mount_type")
            deploy = service.get("deploy", {})
            if set(deploy) - {
                "endpoint_mode", "labels", "mode", "placement", "replicas", "resources",
                "restart_policy", "rollback_config", "update_config",
            }:
                risks.add("unrecognized_deployment_settings")
            devices = deploy.get("resources", {}).get("reservations", {}).get("devices", [])
            if devices:
                risks.add("devices")
            build = service.get("build", {})
            if isinstance(build, dict) and (
                set(build) - {
                    "context", "dockerfile", "dockerfile_inline", "args", "additional_contexts",
                    "cache_from", "cache_to", "extra_hosts", "isolation", "labels", "network",
                    "no_cache", "platforms", "privileged", "pull", "secrets", "shm_size", "ssh",
                    "tags", "target", "ulimits", "entitlements", "provenance", "sbom",
                }
                or any(build.get(key) for key in ("privileged", "entitlements", "ssh", "isolation"))
                or build.get("network") == "host"
            ):
                risks.add("build_permissions")
        for volume in data.get("volumes", {}).values():
            if (
                volume.get("driver_opts") or volume.get("driver") not in (None, "local")
                or set(volume) - {"name", "driver", "driver_opts", "external", "labels"}
            ):
                risks.add("volume_driver_settings")
            if volume.get("external"):
                risks.add("external_resources")
        for network in data.get("networks", {}).values():
            ipam = network.get("ipam", {})
            if (
                network.get("driver_opts") or network.get("driver") not in (None, "bridge")
                or ipam.get("driver") not in (None, "default")
                or set(ipam) - {"driver", "config", "options"}
                or ipam.get("options")
                or set(network) - {
                    "name", "driver", "driver_opts", "external", "labels", "attachable",
                    "enable_ipv4", "enable_ipv6", "internal", "ipam",
                }
            ):
                risks.add("network_driver_settings")
            if network.get("external"):
                risks.add("external_resources")
        for kind in ("configs", "secrets"):
            for resource in data.get(kind, {}).values():
                if set(resource) - {"name", "file", "external", "environment", "content", "labels"}:
                    risks.add("unrecognized_resource_settings")
        return sorted(risks)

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
