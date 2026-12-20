"""Managed Docker images, cleanup, and host preflight operations."""

from __future__ import annotations

import os
import shutil
import socket
from pathlib import Path
from typing import Any

from docker.errors import APIError, BuildError, ImageNotFound, NotFound

from pg_stand.assets import docker_build_context
from pg_stand.config import NodeConfig
from pg_stand.credentials import clean_credentials, credentials_status, validate_cleanup_credentials
from pg_stand.errors import DockerRuntimeError
from pg_stand.locking import serialized
from pg_stand.runtime_common import (
    CREDENTIAL_ROOT_LABEL,
    IMAGE_BASE_LABEL,
    IMAGE_FAMILY_LABEL,
    IMAGE_MAJOR_LABEL,
    IMAGE_PGBOUNCER_LABEL,
    IMAGE_RESOURCE_KIND,
    IMAGE_SCHEMA_LABEL,
    IMAGE_SCHEMA_VERSION,
    INSTANCE_LABEL,
    MANAGED_LABEL,
    MANAGED_RESOURCE_SUFFIX,
    NODE_LABEL,
    PGBOUNCER_SESSION_PORT,
    PGBOUNCER_TRANSACTION_PORT,
    PGBOUNCER_VERSION,
    PROJECT_LABEL,
    RESOURCE_KIND_LABEL,
    STORAGE_ROOT_LABEL,
    _resource_labels,
    managed_dockerfile,
)


def _docker_bytes(value: str) -> int:
    suffix = value[-1].lower()
    if suffix not in "bkmg":
        return int(value)
    return int(value[:-1]) * 1024 ** "bkmg".index(suffix)


class DockerResourceMixin:
    @staticmethod
    def _node_ports(node: NodeConfig) -> dict[str, tuple[str, int]]:
        return {
            "5432/tcp": (node.bind_address, node.published_port),
            "22/tcp": (node.bind_address, node.ssh_published_port),
            f"{PGBOUNCER_SESSION_PORT}/tcp": (
                node.bind_address,
                node.pgbouncer_session_published_port,
            ),
            f"{PGBOUNCER_TRANSACTION_PORT}/tcp": (
                node.bind_address,
                node.pgbouncer_transaction_published_port,
            ),
        }

    def _container_drift(self, container: Any, name: str, node: NodeConfig) -> list[str]:
        # A reload never changes Docker creation labels. Check the actual resources.
        attrs = container.attrs
        host = attrs.get("HostConfig") or {}
        issues = []
        mounts = {
            m["Destination"]: (m.get("Source"), m.get("RW"))
            for m in attrs.get("Mounts", [])
            if m.get("Type") == "bind"
        }
        paths = self._node_storage(name)
        for source, bind in self._database_binds(paths).items():
            if mounts.get(bind["bind"]) != (source, bind["mode"] == "rw"):
                issues.append(f"{name}.mount.{bind['bind']}")
        config = attrs.get("Config") or {}
        if config.get("Cmd") != self._postgres_command(name):
            issues.append(f"{name}.command")
        if config.get("Image") != self.config.postgres.image_name:
            issues.append(f"{name}.image")
        elif attrs.get("Image"):
            try:
                if self.client.images.get(self.config.postgres.image_name).id != attrs["Image"]:
                    issues.append(f"{name}.image_id")
            except ImageNotFound:
                issues.append(f"{name}.image_id")
        for key, value in {
            "NanoCpus": int(node.cpu_limit * 1_000_000_000),
            "Memory": _docker_bytes(node.memory_limit),
            "ShmSize": _docker_bytes(node.shm_size),
        }.items():
            if host.get(key) != value:
                issues.append(f"{name}.{key}")
        bindings = host.get("PortBindings") or {}
        live = (attrs.get("NetworkSettings") or {}).get("Ports") or {}
        for service, (address, port) in self._node_ports(node).items():
            endpoints = (
                live.get(service) if container.status == "running" else bindings.get(service)
            ) or []
            if len(endpoints) != 1 or (
                endpoints[0].get("HostIp"),
                endpoints[0].get("HostPort"),
            ) != (address, str(port)):
                issues.append(f"{name}.port.{service}")
        return issues

    @staticmethod
    def _require_matching_resources(issues: list[str]) -> None:
        if issues:
            raise DockerRuntimeError(
                "Docker configuration differs, review plan before restart: " + ", ".join(issues)
            )

    def _is_storage_observer(self, container: Any) -> bool:
        labels = _resource_labels(container)
        return (
            labels.get(INSTANCE_LABEL) == self.config.instance_id
            and labels.get(PROJECT_LABEL) == self.config.metadata.name
            and labels.get(MANAGED_LABEL) == "true"
            and labels.get(RESOURCE_KIND_LABEL) == "helper"
            and labels.get(NODE_LABEL) == "storage-helper"
            and all(
                m.get("RW") is False
                for m in container.attrs.get("Mounts", [])
                if m.get("Type") == "bind"
            )
        )

    def _belongs_to_current_stand(self, resource: Any) -> bool:
        labels = _resource_labels(resource)
        return (
            resource.name.endswith(MANAGED_RESOURCE_SUFFIX)
            and labels.get(MANAGED_LABEL) == "true"
            and labels.get(PROJECT_LABEL) == self.config.metadata.name
            and labels.get(INSTANCE_LABEL) == self.config.instance_id
        )

    def _assert_storage_unshared(self, *, credentials: bool = False) -> None:
        roots = [self.config.storage_root]
        if credentials:
            roots.append(self.config.project_directory / ".pg_stand" / "credentials")
        # Leases reserve paths before the first container or storage helper starts.
        # This also covers two concurrent startups with overlapping project roots.
        for lease in self.client.networks.list(
            filters=self._managed_filters(resource_kind="active-lock", project=None)
        ):
            if self._belongs_to_current_stand(lease):
                storage = _resource_labels(lease).get(STORAGE_ROOT_LABEL)
                if storage and storage != str(self._storage_root()):
                    raise DockerRuntimeError("active lease uses another storage root")
                continue
            labels = _resource_labels(lease)
            for label in (STORAGE_ROOT_LABEL, CREDENTIAL_ROOT_LABEL):
                if not labels.get(label):
                    continue
                reserved = Path(labels[label]).resolve()
                if any(
                    reserved == root or root in reserved.parents or reserved in root.parents
                    for root in roots
                ):
                    raise DockerRuntimeError("storage or credentials overlap another stand lease")
        owned = {node.container_name: name for name, node in self._configured_nodes()}
        for container in self.client.containers.list(all=True, ignore_removed=True):
            if self._is_storage_observer(container):
                continue
            if self._belongs_to_current_stand(container) and container.name in owned:
                paths = self._node_storage(owned[container.name])
                mounts = {
                    m.get("Destination"): m.get("Source")
                    for m in container.attrs.get("Mounts", [])
                    if m.get("Type") == "bind"
                }
                if any(mounts.get(v["bind"]) != k for k, v in self._storage_binds(paths).items()):
                    raise DockerRuntimeError(
                        f"{container.name} uses different storage mounts, use the original profile"
                    )
                continue
            for mount in container.attrs.get("Mounts", []):
                if mount.get("Type") != "bind" or not mount.get("Source"):
                    continue
                source = Path(mount["Source"]).resolve()
                if any(
                    source == root or root in source.parents or source in root.parents
                    for root in roots
                ):
                    raise DockerRuntimeError(
                        f"storage or credentials overlap a bind mount of {container.name}"
                    )

    def _external_networks(self) -> list[Any]:
        result = []
        for name in self.config.docker.external_networks:
            try:
                network = self.client.networks.get(name)
            except NotFound:
                raise DockerRuntimeError(f"external network {name} does not exist") from None
            if _resource_labels(network).get(MANAGED_LABEL) == "true":
                raise DockerRuntimeError(f"external network {name} must not be owned by a stand")
            if network.attrs.get("Driver") in {"host", "null"}:
                raise DockerRuntimeError(
                    f"external network {name} must support container endpoints"
                )
            result.append(network)
        return result

    def _connect_external_networks(self, container: Any) -> None:
        if not self.config.docker.external_networks:
            return
        container.reload()
        attached = (container.attrs.get("NetworkSettings") or {}).get("Networks") or {}
        for network in self._external_networks():
            if network.name not in attached:
                network.connect(container)

    def _assert_resource_conflicts(self) -> list[str]:
        """Reject conflicts and report resource differences fixable by replacement."""
        issues = []
        names = {node.container_name: (name, node) for name, node in self._configured_nodes()}
        requested = {
            (node.bind_address, port)
            for _, node in self._configured_nodes()
            for port in (
                node.published_port,
                node.ssh_published_port,
                node.pgbouncer_session_published_port,
                node.pgbouncer_transaction_published_port,
            )
        }
        for container in self.client.containers.list(all=True, ignore_removed=True):
            if self._belongs_to_current_stand(container) and container.name in names:
                issues.extend(self._container_drift(container, *names[container.name]))
                continue
            if container.name in names:
                raise DockerRuntimeError(
                    f"container name {container.name} belongs to another owner"
                )
            if container.status not in {"running", "restarting", "paused"}:
                continue
            bindings = (container.attrs.get("HostConfig") or {}).get("PortBindings") or {}
            active = (container.attrs.get("NetworkSettings") or {}).get("Ports") or {}
            bindings = {
                **bindings,
                **{service: endpoints for service, endpoints in active.items() if endpoints},
            }
            for service, endpoints in bindings.items():
                if not service.endswith("/tcp"):
                    continue
                for endpoint in endpoints or []:
                    address = endpoint.get("HostIp", "")
                    port = int(endpoint.get("HostPort") or 0)
                    if not port:
                        continue
                    if any(
                        port == desired_port
                        and (
                            address == desired_address
                            or address in {"", "0.0.0.0", "::"}
                            or desired_address in {"0.0.0.0", "::"}
                        )
                        for desired_address, desired_port in requested
                    ):
                        raise DockerRuntimeError(
                            f"published port {address}:{port} is used by {container.name}"
                        )
        for network in self.client.networks.list(names=[self.config.docker.network_name]):
            if (
                network.name == self.config.docker.network_name
                and not self._belongs_to_current_stand(network)
            ):
                raise DockerRuntimeError(f"network name {network.name} belongs to another owner")
        self._assert_storage_unshared(credentials=True)
        self._external_networks()
        return sorted(issues)

    def _ensure_image(self) -> None:
        image = self.config.postgres.image_name
        policy = self.config.docker.pull_policy
        if self.config.postgres.uses_managed_image:
            self._ensure_managed_image(image, policy)
            return
        try:
            if policy == "always":
                self.output(f"PULL image={image}")
                self.client.images.pull(image)
                return
            self.client.images.get(image)
        except ImageNotFound:
            if policy == "never":
                raise DockerRuntimeError(
                    f"Docker image {image} is absent and pull_policy is never"
                ) from None
            self.output(f"PULL image={image}")
            try:
                self.client.images.pull(image)
            except APIError as exc:
                raise DockerRuntimeError(f"cannot pull Docker image {image}: {exc}") from exc

    def _ensure_managed_image(self, image_name: str, policy: str) -> None:
        rebuild = policy == "always"
        dockerfile_path, image_family = managed_dockerfile(self.config.postgres.version)
        expected_labels = {
            IMAGE_SCHEMA_LABEL: IMAGE_SCHEMA_VERSION,
            IMAGE_BASE_LABEL: self.config.postgres.base_image_name,
            IMAGE_FAMILY_LABEL: image_family,
            IMAGE_MAJOR_LABEL: str(self.config.postgres.version),
            IMAGE_PGBOUNCER_LABEL: PGBOUNCER_VERSION,
            MANAGED_LABEL: "true",
            RESOURCE_KIND_LABEL: IMAGE_RESOURCE_KIND,
        }
        try:
            image = self.client.images.get(image_name)
            labels = (image.attrs.get("Config") or {}).get("Labels") or {}
            if any(labels.get(key) != value for key, value in expected_labels.items()):
                if policy == "never":
                    raise DockerRuntimeError(
                        f"managed image {image_name} has an incompatible image schema"
                    )
                rebuild = True
        except ImageNotFound:
            if policy == "never":
                raise DockerRuntimeError(
                    f"Docker image {image_name} is absent and pull_policy is never"
                ) from None
            rebuild = True
        if not rebuild:
            return
        build_context = docker_build_context()
        dockerfile = build_context / dockerfile_path
        if not dockerfile.is_file():
            raise DockerRuntimeError(f"managed image Dockerfile does not exist: {dockerfile}")
        self.output(
            f"BUILD image={image_name} base={self.config.postgres.base_image_name} "
            f"dockerfile={dockerfile_path}"
        )
        try:
            self.client.images.build(
                path=str(build_context),
                dockerfile=dockerfile_path,
                tag=image_name,
                buildargs={
                    "POSTGRES_BASE_IMAGE": self.config.postgres.base_image_name,
                    "PG_MAJOR": str(self.config.postgres.version),
                    "PGBOUNCER_VERSION": PGBOUNCER_VERSION,
                },
                pull=policy == "always",
                rm=True,
                forcerm=True,
            )
        except BuildError as exc:
            details = "\n".join(
                str(item.get("stream") or item.get("error") or "").strip()
                for item in exc.build_log
                if item.get("stream") or item.get("error")
            )
            raise DockerRuntimeError(
                f"cannot build managed Docker image {image_name}: {exc}\n{details}"
            ) from exc
        except APIError as exc:
            raise DockerRuntimeError(
                f"cannot build managed Docker image {image_name}: {exc}"
            ) from exc
        except OSError as exc:
            raise DockerRuntimeError(
                f"cannot prepare Docker build context for {image_name}: {exc}"
            ) from exc

    @staticmethod
    def _owned_image_tags(image: Any, *, legacy: bool) -> list[str]:
        result = []
        for tag in image.tags:
            if not tag.startswith("pg-stand/postgres:"):
                continue
            image_tag = tag.split(":", 1)[1]
            if legacy:
                if image_tag.isdigit():
                    result.append(tag)
            elif image_tag.endswith(MANAGED_RESOURCE_SUFFIX):
                result.append(tag)
        return result

    def _managed_images(self, *, include_legacy: bool = True) -> list[tuple[Any, bool]]:
        current = self.client.images.list(
            filters={
                "label": [
                    f"{MANAGED_LABEL}=true",
                    f"{RESOURCE_KIND_LABEL}={IMAGE_RESOURCE_KIND}",
                ]
            }
        )
        result: list[tuple[Any, bool]] = []
        seen: set[str] = set()
        for image in current:
            labels = (image.attrs.get("Config") or {}).get("Labels") or {}
            if (
                labels.get(MANAGED_LABEL) == "true"
                and labels.get(RESOURCE_KIND_LABEL) == IMAGE_RESOURCE_KIND
                and self._owned_image_tags(image, legacy=False)
            ):
                result.append((image, False))
                seen.add(image.id)
        if include_legacy:
            legacy_images = self.client.images.list(filters={"label": f"{IMAGE_SCHEMA_LABEL}=2"})
            for image in legacy_images:
                labels = (image.attrs.get("Config") or {}).get("Labels") or {}
                if (
                    image.id not in seen
                    and labels.get(IMAGE_SCHEMA_LABEL) == "2"
                    and self._owned_image_tags(image, legacy=True)
                ):
                    result.append((image, True))
        return result

    def image_list(self) -> dict[str, Any]:
        self._ping()
        result = []
        for image, legacy in self._managed_images():
            labels = (image.attrs.get("Config") or {}).get("Labels") or {}
            tags = self._owned_image_tags(image, legacy=legacy)
            result.append(
                {
                    "id": image.short_id,
                    "tags": sorted(tags),
                    "postgres_version": labels.get(IMAGE_MAJOR_LABEL),
                    "pgbouncer_version": labels.get(IMAGE_PGBOUNCER_LABEL),
                    "family": labels.get(IMAGE_FAMILY_LABEL),
                    "base_image": labels.get(IMAGE_BASE_LABEL),
                    "schema": labels.get(IMAGE_SCHEMA_LABEL),
                    "legacy_without_suffix": legacy,
                    "size_bytes": int(image.attrs.get("Size", 0) or 0),
                }
            )
        return {
            "images": sorted(result, key=lambda item: item["tags"]),
            "aggregate_size_bytes_including_shared_layers": sum(
                item["size_bytes"] for item in result
            ),
        }

    def image_inspect(self) -> dict[str, Any]:
        self._ping()
        name = self.config.postgres.image_name
        try:
            image = self.client.images.get(name)
        except ImageNotFound:
            return {"image": name, "present": False, "compatible": False}
        labels = (image.attrs.get("Config") or {}).get("Labels") or {}
        dockerfile, family = managed_dockerfile(self.config.postgres.version)
        expected = {
            IMAGE_SCHEMA_LABEL: IMAGE_SCHEMA_VERSION,
            IMAGE_BASE_LABEL: self.config.postgres.base_image_name,
            IMAGE_FAMILY_LABEL: family,
            IMAGE_MAJOR_LABEL: str(self.config.postgres.version),
            IMAGE_PGBOUNCER_LABEL: PGBOUNCER_VERSION,
            MANAGED_LABEL: "true",
            RESOURCE_KIND_LABEL: IMAGE_RESOURCE_KIND,
        }
        compatible = not self.config.postgres.uses_managed_image or all(
            labels.get(key) == value for key, value in expected.items()
        )
        return {
            "image": name,
            "present": True,
            "id": image.short_id,
            "tags": sorted(image.tags),
            "size_bytes": int(image.attrs.get("Size", 0) or 0),
            "managed": self.config.postgres.uses_managed_image,
            "compatible": compatible,
            "dockerfile": dockerfile if self.config.postgres.uses_managed_image else None,
            "labels": labels,
            "expected_labels": expected if self.config.postgres.uses_managed_image else {},
        }

    def image_build(self) -> dict[str, Any]:
        if not self.config.postgres.uses_managed_image:
            raise DockerRuntimeError("image build is available only for managed pg-stand images")
        self._ping()
        self._ensure_managed_image(self.config.postgres.image_name, "always")
        return self.image_inspect()

    def cleanup_status(self) -> dict[str, Any]:
        self._ping()
        containers = self.client.api.containers(
            all=True,
            size=True,
            filters=self._managed_filters(
                resource_kind="stand-node",
                project=self.config.metadata.name,
            ),
        )
        container_rows = []
        for container in containers:
            names = container.get("Names") or []
            name = names[0].lstrip("/") if names else ""
            if not name.endswith(MANAGED_RESOURCE_SUFFIX):
                continue
            labels = container.get("Labels") or {}
            if (
                labels.get(PROJECT_LABEL) != self.config.metadata.name
                or labels.get(INSTANCE_LABEL) != self.config.instance_id
            ):
                continue
            container_rows.append(
                {
                    "container": name,
                    "node": labels.get(NODE_LABEL),
                    "status": container.get("State"),
                    "writable_layer_bytes": int(container.get("SizeRw", 0) or 0),
                    "root_filesystem_bytes": int(container.get("SizeRootFs", 0) or 0),
                    "image": container.get("Image"),
                }
            )
        return {
            "project": self.config.metadata.name,
            "containers": container_rows,
            "container_writable_layers_bytes": sum(
                item["writable_layer_bytes"] for item in container_rows
            ),
            "storage": self.storage_usage(ensure_image=False),
            "credentials": credentials_status(self.config.project_directory),
            "images": self.image_list(),
            "cache_scope": (
                "Only dangling images with pg-stand image ownership labels can be pruned; "
                "Docker BuildKit cache is daemon-global and is never pruned by pg-stand."
            ),
        }

    def _remove_managed_images(self) -> dict[str, Any]:
        removed_tags: list[str] = []
        skipped_tags: list[str] = []
        estimated_bytes = 0
        in_use = {
            container.attrs.get("Image")
            for container in self.client.containers.list(all=True, ignore_removed=True)
        }
        for image, legacy in self._managed_images():
            tags = self._owned_image_tags(image, legacy=legacy)
            if not tags:
                continue
            if image.id in in_use:
                skipped_tags.extend(tags)
                continue
            estimated_bytes += int(image.attrs.get("Size", 0) or 0)
            for tag in tags:
                self.output(f"REMOVE image={tag}")
                try:
                    self.client.images.remove(tag, force=False, noprune=False)
                except APIError as exc:
                    raise DockerRuntimeError(
                        f"cannot remove managed image {tag}; remove its managed containers "
                        f"first: {exc}"
                    ) from exc
                removed_tags.append(tag)
        return {
            "removed_tags": removed_tags,
            "skipped_in_use_tags": skipped_tags,
            "estimated_size_bytes_including_shared_layers": estimated_bytes,
        }

    def _prune_managed_dangling_images(self) -> dict[str, Any]:
        current = self.client.images.prune(
            filters={
                "label": [
                    f"{MANAGED_LABEL}=true",
                    f"{RESOURCE_KIND_LABEL}={IMAGE_RESOURCE_KIND}",
                ]
            }
        )
        legacy = self.client.images.prune(filters={"label": f"{IMAGE_SCHEMA_LABEL}=2"})
        return {
            "deleted": (current.get("ImagesDeleted") or []) + (legacy.get("ImagesDeleted") or []),
            "space_reclaimed_bytes": int(current.get("SpaceReclaimed", 0) or 0)
            + int(legacy.get("SpaceReclaimed", 0) or 0),
        }

    @serialized
    def cleanup(
        self,
        *,
        remove_containers: bool,
        remove_storage: bool,
        remove_images: bool,
        remove_cache: bool,
        remove_credentials: bool = False,
        stop_timeout_seconds: int = 30,
    ) -> dict[str, Any]:
        if not any(
            (
                remove_containers,
                remove_storage,
                remove_images,
                remove_cache,
                remove_credentials,
            )
        ):
            raise DockerRuntimeError("cleanup requires at least one cleanup scope")
        self._ping()
        self._assert_storage_unshared(credentials=remove_credentials)
        if remove_storage:
            self._check_clean_target()
        if remove_credentials:
            validate_cleanup_credentials(self.config.project_directory)
            self._assert_credentials_unshared(clearing_current=remove_storage)
        reserve_active_lock = remove_storage or remove_credentials
        if reserve_active_lock:
            self._acquire_active_lock()
        try:
            if remove_credentials:
                running_nodes = self.client.containers.list(
                    filters={
                        "label": [
                            f"{MANAGED_LABEL}=true",
                            f"{RESOURCE_KIND_LABEL}=stand-node",
                            f"{INSTANCE_LABEL}={self.config.instance_id}",
                        ]
                    }
                )
                blockers = []
                for container in running_nodes:
                    if not container.name.endswith(MANAGED_RESOURCE_SUFFIX):
                        continue
                    labels = (container.attrs.get("Config") or {}).get("Labels") or {}
                    if labels.get(INSTANCE_LABEL) != self.config.instance_id:
                        continue
                    owned_by_cleanup = (
                        remove_containers
                        and labels.get(PROJECT_LABEL) == self.config.metadata.name
                        and labels.get(INSTANCE_LABEL) == self.config.instance_id
                    )
                    if not owned_by_cleanup:
                        blockers.append(container.name)
                if blockers:
                    raise DockerRuntimeError(
                        "cannot remove shared credentials while another managed stand node is "
                        "running: " + ", ".join(sorted(blockers))
                    )
            result: dict[str, Any] = {
                "project": self.config.metadata.name,
                "containers_removed": False,
                "storage_removed": False,
                "credentials_removed": False,
            }
            if remove_containers:
                self.down(
                    clear_data=False,
                    timeout_seconds=stop_timeout_seconds,
                    release_lock=not reserve_active_lock,
                )
                result["containers_removed"] = True
            if remove_storage:
                result["storage_before"] = self.storage_usage(ensure_image=False)
                self.storage_clean(require_absent_containers=True)
                result["storage_removed"] = True
            if remove_credentials:
                running_nodes = self.client.containers.list(
                    filters={
                        "label": [
                            f"{MANAGED_LABEL}=true",
                            f"{RESOURCE_KIND_LABEL}=stand-node",
                            f"{INSTANCE_LABEL}={self.config.instance_id}",
                        ]
                    }
                )
                if any(
                    container.name.endswith(MANAGED_RESOURCE_SUFFIX)
                    and ((container.attrs.get("Config") or {}).get("Labels") or {}).get(
                        INSTANCE_LABEL
                    )
                    == self.config.instance_id
                    for container in running_nodes
                ):
                    raise DockerRuntimeError(
                        "cannot remove shared credentials while a managed stand node is running"
                    )
                result["credentials_removed"] = clean_credentials(self.config.project_directory)
            if remove_images:
                result["images"] = self._remove_managed_images()
            if remove_cache:
                result["cache"] = self._prune_managed_dangling_images()
            return result
        finally:
            if reserve_active_lock and not self._has_running_owned_nodes():
                self._release_active_lock()

    @staticmethod
    def _port_available(address: str, port: int) -> tuple[bool, str]:
        family = socket.AF_INET6 if ":" in address else socket.AF_INET
        sock = socket.socket(family, socket.SOCK_STREAM)
        try:
            sock.bind((address, port))
        except OSError as exc:
            return False, str(exc)
        finally:
            sock.close()
        return True, "available"

    def doctor(self) -> dict[str, Any]:
        """Run non-mutating host, Docker, image, port, and storage preflight checks."""
        checks: list[dict[str, Any]] = []
        self._ping()
        info = self.client.info()
        checks.append(
            {
                "id": "docker.daemon",
                "status": "healthy",
                "summary": (
                    f"Docker {info.get('ServerVersion', 'unknown')}; "
                    f"CPUs={info.get('NCPU', 'unknown')} memory={info.get('MemTotal', 'unknown')}"
                ),
            }
        )
        configured_cpu = sum(node.cpu_limit for _, node in self._configured_nodes())
        configured_memory = sum(
            _docker_bytes(node.memory_limit) for _, node in self._configured_nodes()
        )
        enough_cpu = configured_cpu <= float(info.get("NCPU", 0) or 0)
        enough_memory = configured_memory <= int(info.get("MemTotal", 0) or 0)
        checks.append(
            {
                "id": "host.capacity",
                "status": "healthy" if enough_cpu and enough_memory else "degraded",
                "summary": (
                    f"requested CPUs={configured_cpu:g}, memory={configured_memory}; "
                    f"host CPUs={info.get('NCPU', 0)}, memory={info.get('MemTotal', 0)}"
                ),
            }
        )
        image = self.image_inspect()
        checks.append(
            {
                "id": "docker.image",
                "status": "healthy"
                if image.get("present") and image.get("compatible")
                else "degraded",
                "summary": (
                    "configured image is present and compatible"
                    if image.get("present") and image.get("compatible")
                    else "configured image is absent or requires a managed rebuild"
                ),
                "details": image,
            }
        )
        for node_name, node in self._configured_nodes():
            container = self._owned_container(node, node_name)
            drift = (
                self._container_drift(container, node_name, node) if container is not None else []
            )
            if drift:
                checks.append(
                    {
                        "id": f"node.{node_name}.resources",
                        "status": "degraded",
                        "summary": "Docker configuration differs: " + ", ".join(drift),
                    }
                )
            for service, port in (
                ("postgresql", node.published_port),
                ("ssh", node.ssh_published_port),
                ("pgbouncer_session", node.pgbouncer_session_published_port),
                ("pgbouncer_transaction", node.pgbouncer_transaction_published_port),
            ):
                if container is not None:
                    service_key = next(
                        key for key, (_, value) in self._node_ports(node).items() if value == port
                    )
                    available = f"{node_name}.port.{service_key}" not in drift
                    detail = "reserved by the owned container" if available else "binding differs"
                else:
                    available, detail = self._port_available(node.bind_address, port)
                checks.append(
                    {
                        "id": f"node.{node_name}.port.{service}",
                        "status": "healthy" if available else "unavailable",
                        "summary": f"{node.bind_address}:{port}: {detail}",
                    }
                )
        project_directory = self.config.project_directory.resolve()
        storage_root = self.config.storage_root.resolve()
        inside = storage_root != project_directory and project_directory in storage_root.parents
        existing_parent = storage_root
        while not existing_parent.exists() and existing_parent != existing_parent.parent:
            existing_parent = existing_parent.parent
        writable = os.access(existing_parent, os.W_OK | os.X_OK)
        disk = shutil.disk_usage(existing_parent)
        checks.append(
            {
                "id": "storage.root",
                "status": "healthy" if inside and writable else "unavailable",
                "summary": (
                    f"path={storage_root} boundary_ok={inside} writable={writable} "
                    f"free_bytes={disk.free}"
                ),
            }
        )
        needs_credentials = bool(self._read_applied_state() or self._has_running_owned_nodes())
        credential_report = credentials_status(self.config.project_directory)
        generators_ready = all(credential_report["generators"].values())
        checks.append(
            {
                "id": "credentials.generators",
                "status": "healthy" if generators_ready else "unavailable",
                "summary": (
                    f"ssh-keygen={credential_report['generators']['ssh-keygen']} "
                    f"openssl={credential_report['generators']['openssl']}"
                ),
            }
        )
        for credential_type in ("ssh", "tls", "database"):
            entry = credential_report[credential_type]
            private_modes = [
                item["mode"]
                for name, item in entry["files"].items()
                if name.endswith(".key") or name == "pg_stand_test" or name == "passwords.json"
            ]
            modes_ok = all(mode == "0o600" for mode in private_modes)
            ready = entry["state"] == "ready" and modes_ok
            pending = (
                not needs_credentials
                and entry["state"] == "absent"
                and (credential_type == "database" or generators_ready)
            )
            checks.append(
                {
                    "id": f"credentials.{credential_type}",
                    "status": "healthy" if ready or pending else "unavailable",
                    "summary": (
                        f"state={entry['state']} path={entry['path']} bytes={entry['bytes']} "
                        f"private_modes={private_modes}; "
                        + (
                            "will be generated on first up"
                            if pending
                            else (
                                "credential set is ready"
                                if ready
                                else "restore missing credentials from backup"
                                if entry["state"] == "absent"
                                else "credential set is invalid"
                            )
                        )
                    ),
                }
            )
        level = self._health_level(checks)
        return {
            "project": self.config.metadata.name,
            "status": level,
            "exit_code": {"healthy": 0, "degraded": 1, "unavailable": 2}[level],
            "checks": checks,
        }
