"""Privilege-separated lifecycle hook planner and transaction builder (zero GTK/GLib)."""

from __future__ import annotations

import base64
import re
import struct
import xml.etree.ElementTree as ET
from dataclasses import dataclass, field
from pathlib import Path, PurePosixPath
from typing import Any

from ..log import logger
from .models import (
    HooksSpec,
    InstalledPackage,
    OperationKind,
    Release,
)

ANDROID_RUNTIME_ACTIONS = {"rm_apk", "clear_apk_data"}
HOST_ROOT_ACTIONS = {"rm_overlay_rw", "rm_data", "cp_to_data"}


class _AbxDecodeError(Exception):
    pass


class _AbxXmlElement:
    def __init__(self, tag: str) -> None:
        self.tag = tag
        self.text = ""
        self.attrib: dict[str, str] = {}
        self.children: list[_AbxXmlElement] = []


class _AbxReader:
    """Minimal Android Binary XML (ABX) reader for parsing /data/system/packages.xml."""

    MAGIC = b"ABX\0"

    def __init__(self, filename: str | Path) -> None:
        self._filename = Path(filename)
        self._interned: list[str] = []

    def find_package_code_paths(self, target_names: set[str]) -> dict[str, str]:
        """Stream-scan ABX tokens for `<package name=... codePath=...>` without building a DOM."""
        if not target_names:
            return {}
        remaining = set(target_names)
        found: dict[str, str] = {}
        self._interned.clear()
        with self._filename.open("rb") as stream:
            if stream.read(4) != self.MAGIC:
                raise _AbxDecodeError("Invalid ABX magic")
            self._skip_header_extension(stream)
            in_package = False
            depth = 0
            cur_name: str | None = None
            cur_code_path: str | None = None

            def _flush_package() -> None:
                nonlocal cur_name, cur_code_path
                if cur_name and cur_name in remaining:
                    if cur_code_path:
                        found[cur_name] = cur_code_path
                    remaining.discard(cur_name)
                cur_name = None
                cur_code_path = None

            while True:
                raw = stream.read(1)
                if not raw:
                    break
                token = raw[0]
                xml_type = token & 0x0F
                data_type = token & 0xF0
                if xml_type == 0:  # START_DOCUMENT
                    continue
                if xml_type == 1:  # END_DOCUMENT
                    break
                if xml_type == 2:  # START_TAG
                    if in_package:
                        _flush_package()
                        if not remaining:
                            break
                        in_package = False
                    tag = self._read_interned(stream)
                    depth += 1
                    if tag == "package":
                        in_package = True
                        cur_name = None
                        cur_code_path = None
                elif xml_type == 3:  # END_TAG
                    if in_package:
                        _flush_package()
                        if not remaining:
                            break
                        in_package = False
                    self._read_interned(stream)
                    depth = max(0, depth - 1)
                elif xml_type == 4:  # TEXT
                    self._read_string_raw(stream)
                elif xml_type == 15:  # ATTRIBUTE
                    name = self._read_interned(stream)
                    val = self._read_value(stream, data_type)
                    if in_package:
                        if name == "name":
                            cur_name = val
                        elif name == "codePath":
                            cur_code_path = val
                else:
                    self._read_value(stream, data_type)
            if in_package:
                _flush_package()
        return found

    def to_xml_string(self) -> str:
        with self._filename.open("rb") as stream:
            if stream.read(4) != self.MAGIC:
                raise _AbxDecodeError("Invalid ABX magic")
            self._skip_header_extension(stream)
            root = self._read_tree(stream)
        return self._serialize(root, indent=0)

    def _skip_header_extension(self, stream: Any) -> None:
        while True:
            raw = stream.read(1)
            if not raw:
                raise _AbxDecodeError("Unexpected EOF in ABX header")
            token = raw[0]
            if (token & 0x0F) == 0:  # START_DOCUMENT
                stream.seek(-1, 1)
                return
            self._read_value(stream, token & 0xF0)

    def _read_tree(self, stream: Any) -> _AbxXmlElement:
        stack: list[_AbxXmlElement] = []
        root: _AbxXmlElement | None = None
        while True:
            raw = stream.read(1)
            if not raw:
                break
            token = raw[0]
            xml_type = token & 0x0F
            data_type = token & 0xF0
            if xml_type == 0:  # START_DOCUMENT
                continue
            if xml_type == 1:  # END_DOCUMENT
                break
            if xml_type == 2:  # START_TAG
                tag = self._read_interned(stream)
                elem = _AbxXmlElement(tag)
                if not stack:
                    root = elem
                else:
                    stack[-1].children.append(elem)
                stack.append(elem)
            elif xml_type == 3:  # END_TAG
                tag = self._read_interned(stream)
                if not stack or stack[-1].tag != tag:
                    raise _AbxDecodeError("Mismatched END_TAG")
                stack.pop()
            elif xml_type == 4:  # TEXT
                val = self._read_string_raw(stream)
                if val.strip() and stack:
                    stack[-1].text += val
            elif xml_type == 15:  # ATTRIBUTE
                name = self._read_interned(stream)
                val = self._read_value(stream, data_type)
                if stack:
                    stack[-1].attrib[name] = val
            else:
                self._read_value(stream, data_type)
        if root is None:
            raise _AbxDecodeError("No root element found")
        return root

    def _read_value(self, stream: Any, dtype: int) -> str:
        if dtype == (1 << 4):
            return "null"
        if dtype == (12 << 4):
            return "true"
        if dtype == (13 << 4):
            return "false"
        if dtype == (6 << 4):
            return str(struct.unpack(">I", stream.read(4))[0])
        if dtype == (7 << 4):
            return hex(struct.unpack(">I", stream.read(4))[0])
        if dtype == (8 << 4):
            return str(struct.unpack(">Q", stream.read(8))[0])
        if dtype == (9 << 4):
            return hex(struct.unpack(">Q", stream.read(8))[0])
        if dtype == (10 << 4):
            return str(struct.unpack(">f", stream.read(4))[0])
        if dtype == (11 << 4):
            return str(struct.unpack(">d", stream.read(8))[0])
        if dtype == (2 << 4):
            return self._read_string_raw(stream)
        if dtype == (3 << 4):
            return self._read_interned(stream)
        if dtype == (4 << 4):
            length = struct.unpack(">H", stream.read(2))[0]
            return stream.read(length).hex()
        if dtype == (5 << 4):
            length = struct.unpack(">H", stream.read(2))[0]
            return base64.b64encode(stream.read(length)).decode("ascii")
        raise _AbxDecodeError(f"Unknown ABX data type: {hex(dtype)}")

    def _read_string_raw(self, stream: Any) -> str:
        length = struct.unpack(">H", stream.read(2))[0]
        return stream.read(length).decode("utf-8", errors="replace")

    def _read_interned(self, stream: Any) -> str:
        ref = struct.unpack(">h", stream.read(2))[0]
        if ref == -1:
            value = self._read_string_raw(stream)
            self._interned.append(value)
            return value
        return self._interned[ref]

    def _serialize(self, elem: _AbxXmlElement, indent: int) -> str:
        lines: list[str] = []
        if indent == 0:
            lines.append("<?xml version='1.0' encoding='UTF-8' standalone='yes' ?>")
        ind = " " * indent
        attrs = " ".join(
            f'{k}="{v.replace("&", "&amp;").replace(chr(34), "&quot;").replace("<", "&lt;")}"'
            for k, v in elem.attrib.items()
        )
        open_tag = f"{ind}<{elem.tag}" + (f" {attrs}" if attrs else "")
        if not elem.children and not elem.text:
            lines.append(f"{open_tag}/>")
        else:
            if elem.text and not elem.children:
                lines.append(f"{open_tag}>{elem.text}</{elem.tag}>")
            else:
                lines.append(f"{open_tag}>{elem.text}" if elem.text else f"{open_tag}>")
                for child in elem.children:
                    lines.append(self._serialize(child, indent + 2))
                lines.append(f"{ind}</{elem.tag}>")
        return "\n".join(lines)


@dataclass
class ExecutionPlan:
    """Batched privilege-separated execution plan for a single install/upgrade/uninstall."""

    pre_runtime_steps: list[dict[str, Any]] = field(default_factory=list)
    host_steps: list[dict[str, Any]] = field(default_factory=list)
    post_runtime_steps: list[dict[str, Any]] = field(default_factory=list)
    props_changed: bool = False


def expand_hook_vars(value: str, variables: dict[str, str]) -> str:
    def replace(match: re.Match[str]) -> str:
        key = match.group(1) or match.group(2)
        return variables.get(key, match.group(0))

    return re.sub(r"\$\{(\w+)\}|\$(\w+)", replace, value)


def resolve_hook_steps(
    raw_steps: list[dict[str, Any]],
    variables: dict[str, str] | None = None,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Split a hook phase into (host_steps, runtime_steps) with validated arguments."""
    var_map = variables or {}
    host_steps: list[dict[str, Any]] = []
    runtime_steps: list[dict[str, Any]] = []

    for step in raw_steps:
        for action, args in step.items():
            if action == "rm_overlay_rw":
                paths = [expand_hook_vars(str(p), var_map) for p in args]
                if paths:
                    host_steps.append({"action": "rm_overlay_rw", "paths": paths})
            elif action == "rm_data":
                paths = [expand_hook_vars(str(p), var_map) for p in args]
                if paths:
                    host_steps.append({"action": "rm_data", "paths": paths})
            elif action == "cp_to_data":
                src = expand_hook_vars(str(args["src"]), var_map)
                dest = expand_hook_vars(str(args["dest"]), var_map)
                host_steps.append({"action": "cp_to_data", "src": src, "dest": dest})
            elif action == "rm_apk":
                apks = [expand_hook_vars(str(a), var_map) for a in args]
                if apks:
                    runtime_steps.append({"action": "rm_apk", "apks": apks})
            elif action == "clear_apk_data":
                apks = [expand_hook_vars(str(a), var_map) for a in args]
                if apks:
                    runtime_steps.append({"action": "clear_apk_data", "apks": apks})
            else:
                logger.warning("Ignoring unknown hook action: %s", action)

    return host_steps, runtime_steps


def resolve_installed_apk_data_paths(
    apks: list[str],
    waydroid_data_dir: Path,
) -> list[str]:
    """Inspect Android system/packages.xml (XML or ABX) to locate app/ directories for APK cleanup."""
    packages_xml = waydroid_data_dir / "system" / "packages.xml"
    if not packages_xml.is_file():
        return []

    try:
        remaining = set(apks)
        code_paths: dict[str, str] = {}
        with packages_xml.open("rb") as fh:
            header = fh.read(4)
        if header == b"ABX\0":
            code_paths = _AbxReader(packages_xml).find_package_code_paths(remaining)
        else:
            content = packages_xml.read_text(encoding="utf-8", errors="replace")
            tree = ET.fromstring(content)
            for package in tree.findall("package"):
                name = package.get("name")
                if name in remaining:
                    cp = package.get("codePath", "")
                    if cp:
                        code_paths[name] = cp
                    remaining.discard(name)
                    if not remaining:
                        break

        paths: list[str] = []
        app_root = PurePosixPath("/data/app")
        for code_path in code_paths.values():
            path = PurePosixPath(code_path)
            if path.is_relative_to(app_root) and path != app_root and ".." not in path.parts:
                if path.suffix == ".apk" and path.parent != app_root:
                    path = path.parent
                paths.append(str(path.relative_to("/data")))
        return paths
    except Exception as exc:
        logger.warning("Could not inspect %s for APK paths: %s", packages_xml, exc)
        return []


def install_seccomp_syscalls(
    target_release: Release,
    existing_installed: InstalledPackage | None,
    conflicting_installed: list[InstalledPackage],
) -> set[str]:
    syscalls = set(target_release.hooks.seccomp_allow)
    if existing_installed is not None:
        syscalls.update(existing_installed.hooks.seccomp_allow)
    for package in conflicting_installed:
        syscalls.update(package.hooks.seccomp_allow)
    return syscalls


def seccomp_update_step(syscalls: set[str], restore: tuple[str, ...]) -> dict[str, Any]:
    return {
        "action": "update_seccomp",
        "allow": sorted(syscalls.difference(restore)),
        "restore": sorted(syscalls.intersection(restore)),
    }


def build_install_execution_plan(
    operation_kind: OperationKind,
    target_release: Release,
    startdir: Path,
    archive_path: Path,
    existing_installed: InstalledPackage | None,
    conflicting_installed: list[InstalledPackage],
    *,
    restore_seccomp: tuple[str, ...] = (),
) -> ExecutionPlan:
    """Build a unified, minimal-pkexec ExecutionPlan for install / upgrade / variant switch."""
    plan = ExecutionPlan()
    variables = {
        "startdir": str(startdir),
        "pkgdir": str(startdir / "pkg"),
        "srcdir": str(startdir / "src"),
    }

    props_to_remove: set[str] = set()
    props_to_set: dict[str, str] = dict(target_release.hooks.props)

    for conflict_pkg in conflicting_installed:
        pre_host, pre_rt = resolve_hook_steps(conflict_pkg.hooks.pre_remove)
        post_host, post_rt = resolve_hook_steps(conflict_pkg.hooks.post_remove)

        plan.pre_runtime_steps.extend(pre_rt)
        plan.pre_runtime_steps.extend(post_rt)
        plan.host_steps.extend(pre_host)
        if conflict_pkg.installed_files:
            plan.host_steps.append(
                {"action": "rm_overlay_manifest", "files": list(conflict_pkg.installed_files)}
            )
        plan.host_steps.extend(post_host)
        props_to_remove.update(conflict_pkg.props)

    is_upgrade_flow = operation_kind != OperationKind.INSTALL and existing_installed is not None
    if is_upgrade_flow:
        pre_phase_raw = target_release.hooks.pre_upgrade
        post_phase_raw = target_release.hooks.post_upgrade
    else:
        pre_phase_raw = target_release.hooks.pre_install
        post_phase_raw = target_release.hooks.post_install

    pre_host, pre_rt = resolve_hook_steps(pre_phase_raw, variables)
    post_host, post_rt = resolve_hook_steps(post_phase_raw, variables)

    plan.pre_runtime_steps.extend(pre_rt)
    plan.host_steps.extend(pre_host)

    if is_upgrade_flow and existing_installed is not None:
        if existing_installed.installed_files:
            plan.host_steps.append(
                {
                    "action": "rm_overlay_manifest",
                    "files": list(existing_installed.installed_files),
                }
            )
        props_to_remove.update(existing_installed.props)

    plan.host_steps.append({"action": "extract_overlay", "archive": str(archive_path)})

    syscalls = install_seccomp_syscalls(target_release, existing_installed, conflicting_installed)
    if syscalls:
        plan.host_steps.append(seccomp_update_step(syscalls, restore_seccomp))

    effective_remove = sorted(props_to_remove - set(props_to_set.keys()))
    if effective_remove or props_to_set:
        plan.host_steps.append(
            {
                "action": "set_props",
                "set": props_to_set,
                "remove": effective_remove,
            }
        )
        plan.host_steps.append({"action": "upgrade_offline"})
        plan.props_changed = True

    plan.host_steps.extend(post_host)
    plan.post_runtime_steps.extend(post_rt)

    return plan


def build_uninstall_execution_plan(
    installed: InstalledPackage, *, restore_seccomp: tuple[str, ...] = ()
) -> ExecutionPlan:
    """Build a unified, minimal-pkexec ExecutionPlan for uninstalling an extension."""
    plan = ExecutionPlan()
    hooks: HooksSpec = installed.hooks

    pre_host, pre_rt = resolve_hook_steps(hooks.pre_remove)
    post_host, post_rt = resolve_hook_steps(hooks.post_remove)

    plan.pre_runtime_steps.extend(pre_rt)
    plan.host_steps.extend(pre_host)

    if installed.installed_files:
        plan.host_steps.append(
            {"action": "rm_overlay_manifest", "files": list(installed.installed_files)}
        )

    if hooks.seccomp_allow:
        plan.host_steps.append(seccomp_update_step(set(hooks.seccomp_allow), restore_seccomp))

    if installed.props:
        plan.host_steps.append(
            {
                "action": "set_props",
                "set": {},
                "remove": sorted(set(installed.props)),
            }
        )
        plan.host_steps.append({"action": "upgrade_offline"})
        plan.props_changed = True

    plan.host_steps.extend(post_host)
    plan.post_runtime_steps.extend(post_rt)
    return plan
