#!/usr/bin/env python3
"""Idempotent, field-level MCP Projection across all 8 host config formats.

Design invariants (ADR-0007 / docs/grill/2026-11-30-mcp-multi-host-sharing.md):
- Dry-run by default; pass write=True to acquire per-file lock, re-read, plan, snapshot,
  and atomically write. Shared writer state (`mcp-managed.json`) uses its own lock.
- Never writes plaintext secrets or touches OAuth credential files/stores.
- Never deletes unmanaged servers, host-specific extension fields, or local disables.
- Enforces `shared-facade` eligibility (`auth_class == "delegated-oauth"` + valid `facade_link`).
- Surgical TOML/YAML patching respects multiline strings, nested subtables, comments,
  and external fence blocks (such as skills-manager Gate blocks in Codex config.toml).
- Grok direct projection checks plugin overlap, active compat imports, case collisions,
  and project configs, and refuses to disable `[compat.*].mcps` if switching would drop
  a required server.
- No user-specific paths live here; every path comes from the manifest.
"""
from __future__ import annotations

import copy
import hashlib
import json
import os
import re
import tempfile
import tomllib
from pathlib import Path

try:
    import fcntl
except ImportError:  # pragma: no cover - non-POSIX fallback
    fcntl = None

import hub_export
import mcp as mcp_mod
import render as render_mod
from habits import find_target, normalize
from state import state_dir

JSON_HOSTS = ("claude-code", "cursor", "pi", "workbuddy", "agy")
TOML_HOSTS = ("codex", "grok")
YAML_HOSTS = ("hermes",)
SUPPORTED_HOSTS = JSON_HOSTS + TOML_HOSTS + YAML_HOSTS

_TOML_BARE_KEY_RE = re.compile(r"^[A-Za-z0-9_-]+$")
_TOML_HEADER_RE = re.compile(r"^\s*\[([^\[\]]+)\]\s*(?:#.*)?$")
_TOML_ARRAY_HEADER_RE = re.compile(r"^\s*\[\[([^\[\]]+)\]\]\s*(?:#.*)?$")
_TOML_KEY_LINE_RE = re.compile(r'^(\s*)("(?:[^"\\]|\\.)*"|\'[^\']*\'|[A-Za-z0-9_-]+)\s*=\s*(.*)$')
_AUTH_HEADER_KEY_RE = re.compile(
    r"(?:authorization|cookie|x-api-key|api[-_]?key|token|bearer|secret|auth|session|credential)",
    re.IGNORECASE,
)
_YAML_AMBIGUOUS_RE = re.compile(
    r"\A(?:"
    r"true|false|yes|no|on|off|y|n|null|~"
    r"|[+-]?(?:\.inf|\.nan)"
    r"|[+-]?(?:0x[0-9a-fA-F_]+|0o[0-7_]+|0b[01_]+|\d[\d_]*(?:\.[\d_]*)?(?:[eE][+-]?\d[\d_]*)?|\.\d[\d_]*(?:[eE][+-]?\d[\d_]*)?)"
    r"|\d{4}-\d{2}-\d{2}(?:[Tt ]\d{2}:\d{2}:\d{2}.*)?"
    r"|---|\.\.\."
    r")\Z",
    re.IGNORECASE,
)
_YAML_MCP_TOP_RE = re.compile(r"""^(?:"mcp_servers"|'mcp_servers'|mcp_servers)\s*:(?:\s*(.*))?$""")
_YAML_KEY_LINE_RE = re.compile(r"""^(\s*)("[^"]*"|'[^']*'|[A-Za-z0-9_.@-]+)\s*:(?:\s*(.*))?$""")


class McpSyncError(Exception):
    """Validation, safety, or write failure during MCP projection; includes a fix hint."""


def _tilde(path: str | Path) -> str:
    return hub_export._tilde(path)


def _managed_state_path(state_root: Path | None = None) -> Path:
    root = state_root if state_root is not None else state_dir()
    return root / "mcp-managed.json"


def _managed_state_lock_path(state_root: Path | None = None) -> Path:
    root = state_root if state_root is not None else state_dir()
    lock_dir = root / "locks"
    lock_dir.mkdir(parents=True, exist_ok=True)
    return lock_dir / "mcp-managed.lock"


def _state_binding_key(target_id: str, config_path: Path) -> str:
    try:
        resolved = str(config_path.resolve())
    except OSError:
        resolved = str(config_path)
    return f"{target_id}::{resolved}"


def load_managed_state(state_root: Path | None = None) -> dict:
    path = _managed_state_path(state_root)
    if not path.is_file():
        return {"schemaVersion": 2, "bindings": {}}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise McpSyncError(
            f"受管状态文件 {_tilde(path)} 无法读取或 JSON 已损坏（{exc}），已中止以免丢失其他落点记录。"
            f"修复：检查并修正或恢复该文件后重试"
        ) from exc
    if not isinstance(data, dict) or not isinstance(data.get("bindings"), dict):
        raise McpSyncError(
            f"受管状态文件 {_tilde(path)} 结构无效（缺少 bindings 对象），已中止以免覆盖状态。"
            f"修复：检查或恢复该文件后重试"
        )
    return data


def _update_managed_state(state_root: Path | None, binding_key: str, servers: set[str]) -> Path:
    """Serialized read-modify-write of mcp-managed.json so concurrent targets never clobber each other."""
    lock_path = _managed_state_lock_path(state_root)
    lock_fh = lock_path.open("a+", encoding="utf-8")
    try:
        if fcntl is not None:
            fcntl.flock(lock_fh.fileno(), fcntl.LOCK_EX)
        state = load_managed_state(state_root)
        state.setdefault("bindings", {})[binding_key] = {"servers": sorted(servers)}
        path = _managed_state_path(state_root)
        path.parent.mkdir(parents=True, exist_ok=True)
        data = (json.dumps(state, ensure_ascii=False, indent=2, sort_keys=True) + "\n").encode("utf-8")
        tmp = _write_temp_bytes(path, data, default_mode=0o600)
        os.replace(tmp, path)
        return path
    finally:
        if fcntl is not None:
            try:
                fcntl.flock(lock_fh.fileno(), fcntl.LOCK_UN)
            except OSError:
                pass
        lock_fh.close()


def _write_temp_bytes(path: Path, data: bytes, default_mode: int = 0o644) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    mode = path.stat().st_mode & 0o777 if (path.exists() and not path.is_symlink()) else default_mode
    fd, tmp_name = tempfile.mkstemp(prefix=f".{path.name}.tmp.", dir=str(path.parent))
    tmp = Path(tmp_name)
    try:
        with os.fdopen(fd, "wb") as fh:
            fh.write(data)
            fh.flush()
            os.fsync(fh.fileno())
        os.chmod(tmp, mode)
    except BaseException:
        tmp.unlink(missing_ok=True)
        raise
    return tmp


def _lock_path_for(target_path: Path, state_root: Path | None = None) -> Path:
    root = state_root if state_root is not None else state_dir()
    lock_dir = root / "locks"
    lock_dir.mkdir(parents=True, exist_ok=True)
    try:
        canonical = str(target_path.resolve())
    except OSError:
        canonical = str(target_path)
    digest = hashlib.sha256(canonical.encode("utf-8")).hexdigest()[:10]
    return lock_dir / f"mcp-sync-{digest}.lock"


def _effective_delivery(target: dict, name: str, spec: dict, target_id: str = "") -> str:
    if "mcp_delivery" in target:
        md = target["mcp_delivery"]
        if not isinstance(md, dict):
            raise McpSyncError(f"落点「{target_id}」的 mcp_delivery 必须是表。修复：改成 mcp_delivery = {{ server = \"native\" }}")
        if name in md:
            val = md[name]
            if not isinstance(val, str) or val not in hub_export.MCP_DELIVERIES:
                raise McpSyncError(
                    f"落点「{target_id}」的 mcp_delivery.{name}={val!r} 无效（必须是 {list(hub_export.MCP_DELIVERIES)} 之一）。"
                    f"修复：改成 native 或 shared-facade"
                )
            return val
    dlv = spec.get("delivery", "native")
    if not isinstance(dlv, str) or dlv not in hub_export.MCP_DELIVERIES:
        raise McpSyncError(f"[mcp.{name}].delivery={dlv!r} 无效（必须是 {list(hub_export.MCP_DELIVERIES)} 之一）")
    return dlv


def _validate_shared_facade_eligibility(name: str, spec: dict, target_id: str) -> None:
    if spec.get("auth_class") != "delegated-oauth":
        raise McpSyncError(
            f"落点「{target_id}」将「{name}」设为 shared-facade，但 [mcp.{name}].auth_class={spec.get('auth_class')!r} "
            f"不是 delegated-oauth。修复：仅 delegated-oauth 允许使用 shared-facade"
        )
    link = spec.get("facade_link")
    if not isinstance(link, str) or not hub_export._FACADE_LINK_RE.match(link):
        raise McpSyncError(
            f"落点「{target_id}」将「{name}」设为 shared-facade，但 [mcp.{name}] 缺少有效的 facade_link。"
            f"修复：补上合法的 facade_link"
        )


def _resolve_command(spec_command: str, existing_command: str | None) -> str:
    if isinstance(existing_command, str) and existing_command:
        if os.path.basename(existing_command) == os.path.basename(spec_command):
            return existing_command
    if "/" not in spec_command and "\\" not in spec_command:
        local_bin = Path.home() / ".local" / "bin" / spec_command
        if local_bin.is_file() and os.access(local_bin, os.X_OK):
            return str(local_bin)
    return spec_command


def _is_entry_disabled(name: str, raw: dict, disabled_list: set[str] | None = None) -> bool:
    if disabled_list and name in disabled_list:
        return True
    if raw.get("enabled") is False:
        return True
    if raw.get("disabled") is True:
        return True
    return False


def _has_auth_headers(headers) -> bool:
    if not isinstance(headers, dict):
        return False
    return any(isinstance(k, str) and _AUTH_HEADER_KEY_RE.search(k) for k in headers)


def _has_toml_auth(entry: dict) -> bool:
    if entry.get("http_headers_helper"):
        return True
    env_hdrs = entry.get("env_http_headers")
    if isinstance(env_hdrs, dict) and bool(env_hdrs):
        return True
    if _has_auth_headers(entry.get("http_headers")):
        return True
    if _has_auth_headers(entry.get("headers")):
        return True
    return False


# ── JSON host projection ──────────────────────────────────────────────────

def _build_json_managed_fields(host: str, spec: dict, existing: dict | None) -> tuple[dict | None, str | None]:
    transport = spec["transport"]
    if transport == "http":
        if spec.get("auth_env"):
            return None, "unsupported_auth_env"
        fields: dict = {}
        if host == "agy":
            fields["serverUrl"] = spec["url"]
        else:
            fields["url"] = spec["url"]
        if host in ("claude-code", "workbuddy"):
            fields["type"] = "http"
        return fields, None

    existing_cmd = existing.get("command") if isinstance(existing, dict) else None
    cmd = _resolve_command(spec["command"], existing_cmd)
    fields = {"command": cmd}
    args = [str(a) for a in (spec.get("args") or [])]
    if args or (isinstance(existing, dict) and "args" in existing):
        fields["args"] = args
    if host in ("claude-code", "workbuddy") and (not isinstance(existing, dict) or "type" in existing):
        fields["type"] = "stdio"

    env_names = [str(v) for v in (spec.get("env") or [])]
    if env_names:
        cur_env = copy.deepcopy(existing.get("env")) if isinstance(existing, dict) and isinstance(existing.get("env"), dict) else {}
        for var in env_names:
            if var not in cur_env:
                cur_env[var] = f"${{{var}}}"
        fields["env"] = cur_env
    return fields, None


def _plan_json_host(
    host: str,
    path: Path,
    desired: list[tuple[str, dict]],
    prev_managed: set[str],
    unmanaged_lower: set[str],
    enable_disabled: bool,
    prune_retired: bool,
) -> tuple[bytes | None, list[dict], list[dict], set[str]]:
    if path.is_file():
        try:
            raw_text = path.read_text(encoding="utf-8")
            doc = json.loads(raw_text)
        except (OSError, json.JSONDecodeError) as exc:
            raise McpSyncError(f"无法读取 {_tilde(path)}（{exc}）。修复：先修正 JSON 格式后再同步") from exc
        if not isinstance(doc, dict):
            raise McpSyncError(f"{_tilde(path)} 顶层不是 JSON 对象。修复：检查宿主配置文件格式")
    else:
        raw_text = ""
        doc = {}

    servers_orig = doc.get("mcpServers")
    if servers_orig is None:
        servers = {}
    elif isinstance(servers_orig, dict):
        servers = copy.deepcopy(servers_orig)
    else:
        raise McpSyncError(f"{_tilde(path)} 的 mcpServers 不是对象。修复：修正该字段后重试")

    actions: list[dict] = []
    conflicts: list[dict] = []
    next_managed: set[str] = set()
    desired_names = {n for n, _ in desired}
    lower_index = {k.lower(): k for k in servers}

    for name, spec in desired:
        lower = name.lower()
        if lower in lower_index and lower_index[lower] != name:
            conflicts.append({
                "server": name,
                "kind": "case_collision",
                "detail": f"宿主已有只差大小写的条目「{lower_index[lower]}」，跳过写入避免重复注册",
            })
            actions.append({"server": name, "action": "conflict", "detail": f"大小写冲突：{lower_index[lower]}"})
            if name in prev_managed and name in servers:
                next_managed.add(name)
            continue

        existing = servers.get(name) if isinstance(servers.get(name), dict) else None
        if existing is not None and _is_entry_disabled(name, existing):
            if not enable_disabled:
                conflicts.append({
                    "server": name,
                    "kind": "local_disabled",
                    "detail": f"宿主里「{name}」已手动停用，保留停用状态（加 --enable-disabled 才会重新启用）",
                })
                actions.append({"server": name, "action": "kept_disabled", "detail": "保留本地停用状态"})
                next_managed.add(name)
                continue

        fields, skip_reason = _build_json_managed_fields(host, spec, existing)
        if skip_reason is not None:
            actions.append({
                "server": name,
                "action": "skipped",
                "reason": skip_reason,
                "detail": f"{host} 无已验证的原生 auth_env 注入支持；请改用共享门面或保持未启用",
            })
            if name in prev_managed and existing is not None:
                next_managed.add(name)
            continue

        if existing is None:
            entry = dict(fields)
            if host == "agy":
                entry["disabled"] = False
            servers[name] = entry
            actions.append({"server": name, "action": "add", "detail": f"新增受管条目（{spec['transport']}）"})
            next_managed.add(name)
        else:
            # MCP-01: refuse silently carrying old auth headers onto a changed endpoint
            old_url = existing.get("url") or existing.get("serverUrl") or existing.get("httpUrl")
            new_url = spec.get("url") if spec["transport"] == "http" else None
            endpoint_changed = (spec["transport"] == "http" and old_url != new_url) or (
                spec["transport"] == "stdio" and bool(old_url)
            )
            if endpoint_changed and _has_auth_headers(existing.get("headers")):
                conflicts.append({
                    "server": name,
                    "kind": "auth_migration_required",
                    "detail": f"「{name}」连接目标已变化但旧条目含认证请求头，拒绝把旧凭据带到新端点；请手工清理旧 headers 后重跑",
                })
                actions.append({"server": name, "action": "conflict", "detail": "目标变更且存在旧认证 headers"})
                next_managed.add(name)
                continue

            merged = copy.deepcopy(existing)
            if spec["transport"] == "http":
                merged.pop("command", None)
                merged.pop("args", None)
                if host == "agy":
                    merged.pop("url", None)
                    merged.pop("httpUrl", None)
                else:
                    merged.pop("serverUrl", None)
                    merged.pop("httpUrl", None)
                if str(merged.get("transport") or "").lower() in ("stdio", "sse"):
                    merged.pop("transport", None)
                if host not in ("claude-code", "workbuddy") and str(merged.get("type") or "").lower() in ("stdio", "sse"):
                    merged.pop("type", None)
            else:
                merged.pop("url", None)
                merged.pop("serverUrl", None)
                merged.pop("httpUrl", None)
                if str(merged.get("transport") or "").lower() in ("http", "sse", "streamable-http", "streamablehttp"):
                    merged.pop("transport", None)
                if host not in ("claude-code", "workbuddy") and str(merged.get("type") or "").lower() in ("http", "sse", "streamable-http", "streamablehttp"):
                    merged.pop("type", None)
            for k, v in fields.items():
                merged[k] = v
            if enable_disabled:
                if "disabled" in merged:
                    merged["disabled"] = False
                if "enabled" in merged:
                    merged["enabled"] = True
            if merged != existing:
                servers[name] = merged
                actions.append({"server": name, "action": "update", "detail": "更新受管字段，保留宿主扩展字段"})
            else:
                actions.append({"server": name, "action": "unchanged", "detail": "已是最新"})
            next_managed.add(name)

    for old_name in sorted(prev_managed - desired_names):
        if old_name.lower() in unmanaged_lower:
            actions.append({"server": old_name, "action": "unmanaged_kept", "detail": "已转交本地 mcp_unmanaged，不清理"})
            continue
        if old_name in servers:
            if prune_retired:
                del servers[old_name]
                actions.append({"server": old_name, "action": "pruned", "detail": "按 --prune-retired 移除退管条目"})
            else:
                conflicts.append({
                    "server": old_name,
                    "kind": "retired_managed",
                    "detail": f"「{old_name}」曾受管现已不在清单落点中，默认保留（加 --prune-retired 才移除）",
                })
                actions.append({"server": old_name, "action": "retired_kept", "detail": "退管条目暂保留"})
                next_managed.add(old_name)

    new_doc = copy.deepcopy(doc)
    new_doc["mcpServers"] = servers
    if new_doc == doc and path.is_file():
        return None, actions, conflicts, next_managed
    rendered = (json.dumps(new_doc, ensure_ascii=False, indent=2) + "\n").encode("utf-8")
    if path.is_file() and rendered.decode("utf-8") == raw_text:
        return None, actions, conflicts, next_managed
    return rendered, actions, conflicts, next_managed


# ── Surgical TOML editor (Codex & Grok) ──────────────────────────────────

def _toml_key_segment(seg: str) -> str:
    return seg if _TOML_BARE_KEY_RE.match(seg) else json.dumps(seg)


def _toml_section_name(parts: tuple[str, ...]) -> str:
    return ".".join(_toml_key_segment(p) for p in parts)


def _parse_toml_key_token(raw_k: str) -> str:
    """Decode any valid TOML key token (bare, single-quoted, or double-quoted with escapes like \\u0076)."""
    tok = raw_k.strip()
    try:
        parsed = tomllib.loads(f"{tok} = 1")
        if len(parsed) == 1:
            return next(iter(parsed))
    except tomllib.TOMLDecodeError:
        pass
    if len(tok) >= 2 and tok[0] in ('"', "'") and tok[-1] == tok[0]:
        return tok[1:-1]
    return tok


def _parse_toml_header_parts(header: str) -> tuple[str, ...]:
    try:
        parsed = tomllib.loads(f"[{header}]\n")
        parts_out: list[str] = []
        cur_obj = parsed
        while isinstance(cur_obj, dict) and len(cur_obj) == 1:
            k, v = next(iter(cur_obj.items()))
            parts_out.append(k)
            cur_obj = v
        if parts_out:
            return tuple(parts_out)
    except tomllib.TOMLDecodeError:
        pass
    parts: list[str] = []
    cur = []
    quote = None
    escaped = False
    for ch in header.strip():
        if escaped:
            cur.append(ch)
            escaped = False
            continue
        if quote:
            if ch == "\\" and quote == '"':
                escaped = True
                continue
            if ch == quote:
                quote = None
            else:
                cur.append(ch)
            continue
        if ch in ('"', "'"):
            quote = ch
        elif ch == ".":
            parts.append("".join(cur).strip())
            cur = []
        else:
            cur.append(ch)
    parts.append("".join(cur).strip())
    return tuple(p for p in parts if p != "")


def _toml_value(val) -> str:
    if isinstance(val, bool):
        return "true" if val else "false"
    if isinstance(val, int):
        return str(val)
    if isinstance(val, str):
        return json.dumps(val, ensure_ascii=False)
    if isinstance(val, list):
        return "[" + ", ".join(_toml_value(x) for x in val) + "]"
    if isinstance(val, dict):
        inner = ", ".join(f"{_toml_key_segment(str(k))} = {_toml_value(v)}" for k, v in val.items())
        return "{ " + inner + " }" if inner else "{}"
    raise McpSyncError(f"不支持写入的 TOML 值类型：{type(val).__name__}")


def _scan_toml_multiline_state(line: str, state: str | None) -> str | None:
    """Track TOML triple-quoted multiline strings (''' or \"\"\") across lines so fake
    `[table]` headers inside multiline strings are never misread as section headers."""
    i = 0
    n = len(line)
    in_single = None
    while i < n:
        if state is not None:
            if state == '"""':
                if line[i] == "\\":
                    i += 2
                    continue
                if line.startswith('"""', i):
                    state = None
                    i += 3
                    continue
            else:
                if line.startswith("'''", i):
                    state = None
                    i += 3
                    continue
            i += 1
            continue

        if in_single is not None:
            if in_single == '"' and line[i] == "\\":
                i += 2
                continue
            if line[i] == in_single:
                in_single = None
            i += 1
            continue

        ch = line[i]
        if ch == "#":
            break
        if line.startswith('"""', i):
            state = '"""'
            i += 3
            continue
        if line.startswith("'''", i):
            state = "'''"
            i += 3
            continue
        if ch in ('"', "'"):
            in_single = ch
        i += 1
    return state


def _split_toml_sections(lines: list[str]) -> list[tuple[tuple[str, ...] | None, int, int, bool]]:
    """Return list of (header_parts_or_None, start_idx, end_idx, is_array_table),
    ignoring any `[...]` lines occurring inside multiline strings."""
    headers: list[tuple[int, tuple[str, ...], bool]] = []
    ml_state: str | None = None
    for i, ln in enumerate(lines):
        if ml_state is None:
            m_arr = _TOML_ARRAY_HEADER_RE.match(ln)
            if m_arr:
                headers.append((i, _parse_toml_header_parts(m_arr.group(1)), True))
                continue
            m = _TOML_HEADER_RE.match(ln)
            if m:
                headers.append((i, _parse_toml_header_parts(m.group(1)), False))
                continue
        ml_state = _scan_toml_multiline_state(ln, ml_state)
    if not headers:
        return [(None, 0, len(lines), False)]
    sections: list[tuple[tuple[str, ...] | None, int, int, bool]] = []
    if headers[0][0] > 0:
        sections.append((None, 0, headers[0][0], False))
    for idx, (start, parts, is_arr) in enumerate(headers):
        end = headers[idx + 1][0] if idx + 1 < len(headers) else len(lines)
        sections.append((parts, start, end, is_arr))
    return sections


def _key_span_end(lines: list[str], start: int, section_end: int) -> int:
    depth = 0
    ml_state: str | None = None
    i = start
    while i < section_end:
        line = lines[i]
        idx = 0
        n = len(line)
        in_single = None
        while idx < n:
            if ml_state is not None:
                if ml_state == '"""':
                    if line[idx] == "\\":
                        idx += 2
                        continue
                    if line.startswith('"""', idx):
                        ml_state = None
                        idx += 3
                        continue
                else:
                    if line.startswith("'''", idx):
                        ml_state = None
                        idx += 3
                        continue
                idx += 1
                continue
            if in_single is not None:
                if in_single == '"' and line[idx] == "\\":
                    idx += 2
                    continue
                if line[idx] == in_single:
                    in_single = None
                idx += 1
                continue
            ch = line[idx]
            if ch == "#":
                break
            if line.startswith('"""', idx):
                ml_state = '"""'
                idx += 3
                continue
            if line.startswith("'''", idx):
                ml_state = "'''"
                idx += 3
                continue
            if ch in ('"', "'"):
                in_single = ch
            elif ch in ("[", "{"):
                depth += 1
            elif ch in ("]", "}"):
                depth = max(0, depth - 1)
            idx += 1
        i += 1
        if depth == 0 and ml_state is None:
            break
    return i


def _find_toml_section(lines: list[str], section_parts: tuple[str, ...]) -> tuple[int, int] | None:
    for parts, start, end, is_arr in _split_toml_sections(lines):
        if not is_arr and parts == section_parts:
            return (start, end)
    return None


def _has_toml_subtables(lines: list[str], prefix: tuple[str, ...]) -> bool:
    for parts, _, _, is_arr in _split_toml_sections(lines):
        if not is_arr and parts and len(parts) > len(prefix) and parts[: len(prefix)] == prefix:
            return True
    return False


def _patch_toml_section(lines: list[str], section_parts: tuple[str, ...], updates: dict, removals: set[str] | None = None) -> list[str]:
    removals = removals or set()
    match = _find_toml_section(lines, section_parts)
    if match is None:
        out = list(lines)
        if out and out[-1].strip() != "":
            out.append("")
        out.append(f"[{_toml_section_name(section_parts)}]")
        for k, v in updates.items():
            out.append(f"{_toml_key_segment(k)} = {_toml_value(v)}")
        return out

    start, end = match
    body = lines[start + 1 : end]
    new_body: list[str] = []
    seen: set[str] = set()
    i = 0
    while i < len(body):
        ln = body[i]
        m = _TOML_KEY_LINE_RE.match(ln)
        if m:
            k = _parse_toml_key_token(m.group(2))
            span_end = _key_span_end(body, i, len(body))
            if k in removals:
                i = span_end
                continue
            if k in updates:
                new_body.append(f"{m.group(1)}{_toml_key_segment(k)} = {_toml_value(updates[k])}")
                seen.add(k)
                i = span_end
                continue
            new_body.extend(body[i:span_end])
            i = span_end
            continue
        new_body.append(ln)
        i += 1

    # F04: never insert MCP fields inside or after an external managed fence (e.g. `# BEGIN skm-managed-skill-gates`)
    fence_idx = next((idx for idx, ln in enumerate(new_body) if ln.lstrip().startswith("# BEGIN ")), len(new_body))
    insert_at = fence_idx
    while insert_at > 0 and new_body[insert_at - 1].strip() == "":
        insert_at -= 1
    additions = [f"{_toml_key_segment(k)} = {_toml_value(v)}" for k, v in updates.items() if k not in seen]
    new_body = new_body[:insert_at] + additions + new_body[insert_at:]
    return lines[: start + 1] + new_body + lines[end:]


def _delete_toml_section_tree(lines: list[str], section_parts: tuple[str, ...]) -> list[str]:
    """Delete `[section_parts]` AND any nested subtables `[section_parts.*]` (e.g. `http_headers`)."""
    out = list(lines)
    while True:
        target_span = None
        for parts, start, end, is_arr in _split_toml_sections(out):
            if not is_arr and parts and (parts == section_parts or (len(parts) > len(section_parts) and parts[: len(section_parts)] == section_parts)):
                target_span = (start, end)
                break
        if target_span is None:
            break
        start, end = target_span
        cut_start = start
        while cut_start > 0 and out[cut_start - 1].strip() == "":
            cut_start -= 1
        spacer = [""] if (cut_start > 0 and end < len(out)) else []
        out = out[:cut_start] + spacer + out[end:]
    return out


def _remove_from_top_level_toml_list(lines: list[str], key: str, names_to_remove: set[str]) -> list[str]:
    """Remove specific string items from a top-level TOML string array (e.g. Grok `disabled_mcp_servers`)."""
    if not names_to_remove:
        return lines
    sections = _split_toml_sections(lines)
    top = next((s for s in sections if s[0] is None), None)
    if top is None:
        return lines
    _, start, end, _ = top
    body = lines[start:end]
    i = 0
    while i < len(body):
        m = _TOML_KEY_LINE_RE.match(body[i])
        if m:
            k = _parse_toml_key_token(m.group(2))
            span_end = _key_span_end(body, i, len(body))
            if k == key:
                snippet = "\n".join(body[i:span_end])
                try:
                    parsed = tomllib.loads(snippet)
                except tomllib.TOMLDecodeError:
                    return lines
                cur = parsed.get(key)
                if isinstance(cur, list):
                    kept = [x for x in cur if x not in names_to_remove]
                    if kept != cur:
                        replacement = [f"{m.group(1)}{_toml_key_segment(key)} = {_toml_value(kept)}"]
                        return lines[: start + i] + replacement + lines[start + span_end :]
                return lines
            i = span_end
            continue
        i += 1
    return lines


def _active_grok_compat_entries(manifest: dict, target: dict, path: Path) -> dict[str, list[dict]]:
    """Return {compat_host: [entries]} for compat sources whose `[compat.<src>].mcps` is currently enabled."""
    flags = mcp_mod.read_grok_compat_mcps(path)
    out: dict[str, list[dict]] = {}
    for chost in ("claude-code", "cursor"):
        if flags.get(chost) is False:
            continue
        try:
            src_target = mcp_mod.compat_source(manifest, target, chost)
            imported, _ = mcp_mod.read_target(src_target)
        except mcp_mod.Unreadable:
            continue
        out[chost] = [e for e in imported if e.get("enabled")]
    return out


def _plan_toml_host(
    manifest: dict,
    target: dict,
    host: str,
    path: Path,
    desired: list[tuple[str, dict]],
    prev_managed: set[str],
    unmanaged_lower: set[str],
    enable_disabled: bool,
    prune_retired: bool,
    disable_grok_compat: bool,
    project_dir: Path | None = None,
) -> tuple[bytes | None, list[dict], list[dict], set[str]]:
    if path.is_file():
        raw_text = path.read_text(encoding="utf-8")
        try:
            data = tomllib.loads(raw_text)
        except tomllib.TOMLDecodeError as exc:
            raise McpSyncError(f"无法解析 {_tilde(path)}（{exc}）。修复：先修正 TOML 语法后再同步") from exc
    else:
        raw_text = ""
        data = {}

    table = data.get("mcp_servers") or {}
    if not isinstance(table, dict):
        raise McpSyncError(f"{_tilde(path)} 的 mcp_servers 不是表。修复：检查该配置节")
    disabled_top = set(data.get("disabled_mcp_servers") or []) if host == "grok" else set()
    grok_plugins = set()
    if host == "grok":
        plugins_tbl = data.get("plugins")
        if isinstance(plugins_tbl, dict) and isinstance(plugins_tbl.get("enabled"), list):
            grok_plugins = {str(p).lower() for p in plugins_tbl["enabled"] if isinstance(p, str)}

    base_lines = normalize(raw_text).split("\n") if raw_text else []
    if base_lines and base_lines[-1] == "":
        base_lines = base_lines[:-1]

    desired_names = {n for n, _ in desired}
    lower_index = {k.lower(): k for k in table}
    grok_compat_entries: dict[str, list[dict]] = (
        _active_grok_compat_entries(manifest, target, path) if host == "grok" else {}
    )
    compat_staying_active: set[str] = (
        set(grok_compat_entries.keys()) if (host == "grok" and not disable_grok_compat) else set()
    )

    lines: list[str] = list(base_lines)
    actions: list[dict] = []
    conflicts: list[dict] = []
    next_managed: set[str] = set()
    expected_after: dict[str, dict] = {}
    expected_removed: dict[str, set[str]] = {}
    pruned_names: set[str] = set()

    # MCP-02: fixed-point over `compat_staying_active` so if disabling a compat source is blocked
    # by one server (e.g. unsupported auth_env), case-variant servers from that same compat source
    # are re-evaluated against active compat imports and never duplicated.
    for _pass in range(4):
        lines = list(base_lines)
        actions = []
        conflicts = []
        next_managed = set()
        expected_after = {}
        expected_removed = {}
        pruned_names = set()
        re_enabled_names: set[str] = set()
        skipped_or_conflicted: set[str] = set()

        active_compat_lower: dict[str, tuple[str, str]] = {}
        for chost in compat_staying_active:
            for e in grok_compat_entries.get(chost, []):
                active_compat_lower.setdefault(e["name"].lower(), (e["name"], chost))

        if host == "grok" and project_dir is not None:
            home_real = Path.home().resolve()
            try:
                proj_real = project_dir.resolve()
            except OSError:
                proj_real = project_dir
            if proj_real != home_real:
                for rel in (".mcp.json", ".grok/config.toml"):
                    candidate = proj_real / rel
                    if candidate.is_file():
                        conflicts.append({
                            "server": "*",
                            "kind": "grok_project_config",
                            "detail": f"检测到项目级配置 {_tilde(candidate)}，可能与全局 Grok MCP 条目叠加或覆盖",
                        })

        for name, spec in desired:
            lower = name.lower()
            if host == "grok" and lower in grok_plugins and name not in table:
                conflicts.append({
                    "server": name,
                    "kind": "grok_plugin_overlap",
                    "detail": f"Grok 已启用同名插件「{name}」（见 [plugins].enabled），跳过写入 [mcp_servers.{name}] 避免重复注册",
                })
                actions.append({"server": name, "action": "skipped_plugin_overlap", "detail": "由 Grok 已启用插件提供"})
                continue

            if lower in lower_index and lower_index[lower] != name:
                conflicts.append({
                    "server": name,
                    "kind": "case_collision",
                    "detail": f"宿主已有只差大小写的条目「{lower_index[lower]}」，跳过写入避免重复注册",
                })
                actions.append({"server": name, "action": "conflict", "detail": f"大小写冲突：{lower_index[lower]}"})
                skipped_or_conflicted.add(name)
                continue

            # MCP-02: whenever a compat source stays active, avoid creating a case-variant duplicate
            if host == "grok" and lower in active_compat_lower:
                compat_name, compat_src = active_compat_lower[lower]
                if compat_name != name and name not in table:
                    conflicts.append({
                        "server": name,
                        "kind": "case_collision",
                        "detail": f"Grok 兼容导入（{compat_src}）已存在大小写不同的「{compat_name}」，跳过直投避免重复注册",
                    })
                    actions.append({"server": name, "action": "conflict", "detail": f"与 compat 导入大小写冲突：{compat_name}"})
                    skipped_or_conflicted.add(name)
                    continue

            existing = table.get(name) if isinstance(table.get(name), dict) else None

            # MCP-04: fail closed if entry exists via dotted key / inline table (no dedicated [mcp_servers.<name>] section)
            if existing is not None and _find_toml_section(lines, ("mcp_servers", name)) is None:
                conflicts.append({
                    "server": name,
                    "kind": "toml_non_table_entry",
                    "detail": f"「{name}」通过点分键或内联表定义，无法安全局部编辑；请先改成标准 [mcp_servers.{name}] 表后重试",
                })
                actions.append({"server": name, "action": "conflict", "detail": "非标准 TOML 表结构，保留原文件"})
                skipped_or_conflicted.add(name)
                next_managed.add(name)
                continue

            if existing is not None and _is_entry_disabled(name, existing, disabled_top):
                if not enable_disabled:
                    conflicts.append({
                        "server": name,
                        "kind": "local_disabled",
                        "detail": f"宿主里「{name}」已手动停用，保留停用状态（加 --enable-disabled 才会重新启用）",
                    })
                    actions.append({"server": name, "action": "kept_disabled", "detail": "保留本地停用状态"})
                    next_managed.add(name)
                    continue

            # MCP-10 / F07: name listed only in top-level `disabled_mcp_servers` (no `[mcp_servers.<name>]` yet)
            # Only add to `re_enabled_names` after confirming projection actually succeeds below.
            if existing is None and host == "grok" and name in disabled_top and not enable_disabled:
                conflicts.append({
                    "server": name,
                    "kind": "local_disabled",
                    "detail": f"宿主顶部 disabled_mcp_servers 已停用「{name}」，保留停用状态（加 --enable-disabled 才会重新启用）",
                })
                actions.append({"server": name, "action": "kept_disabled", "detail": "保留顶部停用列表状态"})
                next_managed.add(name)
                continue

            updates: dict = {}
            removals: set[str] = set()
            if spec["transport"] == "http":
                auth_env = spec.get("auth_env")
                if auth_env and host != "codex":
                    actions.append({
                        "server": name,
                        "action": "skipped",
                        "reason": "unsupported_auth_env",
                        "detail": f"{host} 无已验证的原生 auth_env 注入支持；请改用共享门面或保持未启用",
                    })
                    skipped_or_conflicted.add(name)
                    if name in prev_managed and existing is not None:
                        next_managed.add(name)
                    continue

                # MCP-01 / F02: when URL changes and old entry has any custom/env auth headers or helper, require migration
                if existing is not None:
                    old_url = existing.get("url")
                    if old_url != spec["url"] and _has_toml_auth(existing):
                        conflicts.append({
                            "server": name,
                            "kind": "auth_migration_required",
                            "detail": f"「{name}」URL 已变更但旧条目含自定义/认证请求头配置，拒绝把旧凭据带到新端点；请手工清理后重试",
                        })
                        actions.append({"server": name, "action": "conflict", "detail": "URL 变更且存在旧认证 headers"})
                        skipped_or_conflicted.add(name)
                        next_managed.add(name)
                        continue

                updates["url"] = spec["url"]
                if auth_env and host == "codex":
                    updates["bearer_token_env_var"] = auth_env
                else:
                    # MCP-01: never leave stale bearer_token_env_var when spec declares no auth_env
                    removals.add("bearer_token_env_var")
                removals |= {"command", "args"}
                if existing is not None and str(existing.get("type") or "").lower() in ("stdio", "sse"):
                    removals.add("type")
                if existing is not None and str(existing.get("transport") or "").lower() in ("stdio", "sse"):
                    removals.add("transport")
            else:
                existing_cmd = existing.get("command") if isinstance(existing, dict) else None
                if existing is not None and existing.get("url") and _has_toml_auth(existing):
                    conflicts.append({
                        "server": name,
                        "kind": "auth_migration_required",
                        "detail": f"「{name}」从 HTTP 转为 stdio 但旧条目含自定义/认证请求头配置，请手工清理后再转换",
                    })
                    actions.append({"server": name, "action": "conflict", "detail": "HTTP 转 stdio 且存在旧认证 headers"})
                    skipped_or_conflicted.add(name)
                    next_managed.add(name)
                    continue

                updates["command"] = _resolve_command(spec["command"], existing_cmd)
                args = [str(a) for a in (spec.get("args") or [])]
                if args or (isinstance(existing, dict) and "args" in existing):
                    updates["args"] = args
                env_names = [str(v) for v in (spec.get("env") or [])]
                if env_names:
                    if host == "codex":
                        # F08: preserve structured env_vars entries (`{ name = "OLD", source = "remote" }`) alongside strings
                        existing_ev = list(existing.get("env_vars") or []) if isinstance(existing, dict) else []
                        existing_ev_names = {
                            (item if isinstance(item, str) else item.get("name"))
                            for item in existing_ev
                            if isinstance(item, str) or (isinstance(item, dict) and isinstance(item.get("name"), str))
                        }
                        missing_ev = [v for v in sorted(set(env_names)) if v not in existing_ev_names]
                        updates["env_vars"] = existing_ev + missing_ev
                    else:
                        actions.append({
                            "server": name,
                            "action": "skipped",
                            "reason": "unsupported_toml_env_ref",
                            "detail": f"{host} TOML 不支持无明文 env 变量引用；请改用壳层继承或共享门面",
                        })
                        skipped_or_conflicted.add(name)
                        if name in prev_managed and existing is not None:
                            next_managed.add(name)
                        continue
                # MCP-01: remove HTTP transport/url/bearer fields including stale `type = "http"` / `transport = "http"`
                removals |= {"url", "bearer_token_env_var", "type", "transport"}

            if existing is None:
                if host == "grok":
                    updates["enabled"] = True
                    if name in disabled_top and enable_disabled:
                        re_enabled_names.add(name)
                lines = _patch_toml_section(lines, ("mcp_servers", name), updates)
                actions.append({"server": name, "action": "add", "detail": f"新增受管段 [mcp_servers.{name}]"})
                expected_after[name] = updates
                expected_removed[name] = set(removals)
                next_managed.add(name)
            else:
                was_top_disabled = host == "grok" and name in disabled_top
                if enable_disabled:
                    updates["enabled"] = True
                    if was_top_disabled:
                        re_enabled_names.add(name)
                needs_patch = any(existing.get(k) != v for k, v in updates.items()) or any(rk in existing for rk in removals)
                if needs_patch or was_top_disabled:
                    if needs_patch:
                        lines = _patch_toml_section(lines, ("mcp_servers", name), updates, removals=removals)
                    actions.append({"server": name, "action": "update", "detail": "更新受管字段，保留宿主扩展字段与注释"})
                    expected_after[name] = updates
                    expected_removed[name] = set(removals)
                else:
                    actions.append({"server": name, "action": "unchanged", "detail": "已是最新"})
                next_managed.add(name)

        # MCP-10: remove re-enabled names from Grok's top-level `disabled_mcp_servers`
        if host == "grok" and re_enabled_names:
            lines = _remove_from_top_level_toml_list(lines, "disabled_mcp_servers", re_enabled_names)

        for old_name in sorted(prev_managed - desired_names):
            if old_name.lower() in unmanaged_lower:
                actions.append({"server": old_name, "action": "unmanaged_kept", "detail": "已转交本地 mcp_unmanaged，不清理"})
                continue
            if old_name in table:
                if prune_retired:
                    if _find_toml_section(lines, ("mcp_servers", old_name)) is None:
                        conflicts.append({
                            "server": old_name,
                            "kind": "toml_non_table_entry",
                            "detail": f"退管条目「{old_name}」非标准表段，无法安全自动删除，已保留",
                        })
                        actions.append({"server": old_name, "action": "retired_kept", "detail": "非标准表段暂保留"})
                        next_managed.add(old_name)
                    else:
                        # MCP-04: delete section AND all nested subtables `[mcp_servers.<old_name>.*]`
                        lines = _delete_toml_section_tree(lines, ("mcp_servers", old_name))
                        pruned_names.add(old_name)
                        actions.append({"server": old_name, "action": "pruned", "detail": "按 --prune-retired 移除退管段及子表"})
                else:
                    conflicts.append({
                        "server": old_name,
                        "kind": "retired_managed",
                        "detail": f"「{old_name}」曾受管现已不在清单落点中，默认保留（加 --prune-retired 才移除）",
                    })
                    actions.append({"server": old_name, "action": "retired_kept", "detail": "退管条目暂保留"})
                    next_managed.add(old_name)

        if host == "grok" and disable_grok_compat:
            compat = data.get("compat") if isinstance(data.get("compat"), dict) else {}
            newly_staying: set[str] = set()
            compat_decisions: list[tuple[str, str, list[str], bool]] = []
            for chost, ckey in (("claude-code", "claude"), ("cursor", "cursor")):
                own_lower = {k.lower() for k in table} | {n.lower() for n in expected_after}
                blocked_managed = [
                    s for s in sorted(skipped_or_conflicted)
                    if any(e["name"].lower() == s.lower() for e in grok_compat_entries.get(chost, []))
                ]
                # F06: also protect explicit `mcp_unmanaged` entries that are only available via this compat source
                blocked_unmanaged = [
                    e["name"] for e in grok_compat_entries.get(chost, [])
                    if e["name"].lower() in unmanaged_lower and e["name"].lower() not in own_lower
                ]
                blocked_by = sorted(set(blocked_managed) | set(blocked_unmanaged))
                cur_tbl = compat.get(ckey) if isinstance(compat.get(ckey), dict) else {}
                non_table = cur_tbl.get("mcps") is not False and bool(cur_tbl) and _find_toml_section(lines, ("compat", ckey)) is None
                if (blocked_by or non_table) and chost in grok_compat_entries and chost not in compat_staying_active:
                    newly_staying.add(chost)
                compat_decisions.append((chost, ckey, blocked_by, non_table))
            if newly_staying:
                compat_staying_active |= newly_staying
                continue
            for chost, ckey, blocked_by, non_table in compat_decisions:
                if blocked_by:
                    conflicts.append({
                        "server": ",".join(blocked_by),
                        "kind": "compat_disable_blocked",
                        "detail": f"条目 {blocked_by} 当前依赖 {chost} compat 导入且无法直投，拒绝关闭 [compat.{ckey}].mcps 避免丢失注册",
                    })
                    continue
                cur_tbl = compat.get(ckey) if isinstance(compat.get(ckey), dict) else {}
                if cur_tbl.get("mcps") is not False:
                    if non_table:
                        conflicts.append({
                            "server": f"compat.{ckey}.mcps",
                            "kind": "toml_non_table_entry",
                            "detail": f"[compat.{ckey}] 以点分键定义，无法安全自动写入 mcps = false，请手工调整为表段",
                        })
                        continue
                    lines = _patch_toml_section(lines, ("compat", ckey), {"mcps": False})
                    actions.append({
                        "server": f"compat.{ckey}.mcps",
                        "action": "update",
                        "detail": f"原子写入 [compat.{ckey}].mcps = false（与直投条目同次落地）",
                    })
        break

    rendered_text = ("\n".join(lines) + "\n") if lines else ""
    if path.is_file() and rendered_text == normalize(raw_text):
        return None, actions, conflicts, next_managed

    try:
        parsed_after = tomllib.loads(rendered_text)
    except tomllib.TOMLDecodeError as exc:
        raise McpSyncError(f"生成的 TOML 未通过语法自检（{exc}），已中止写入以保护原文件") from exc

    # MCP-01 / MCP-04 post-edit structural verification
    after_servers = parsed_after.get("mcp_servers") or {}
    for name, exp_fields in expected_after.items():
        actual_entry = after_servers.get(name) if isinstance(after_servers, dict) else None
        if not isinstance(actual_entry, dict):
            raise McpSyncError(f"TOML 写入自检失败：缺少预期条目 [mcp_servers.{name}]")
        for k, v in exp_fields.items():
            if actual_entry.get(k) != v:
                raise McpSyncError(f"TOML 写入自检失败：[mcp_servers.{name}].{k} 未按预期更新")
        for rk in expected_removed.get(name, ()):
            if rk in actual_entry:
                raise McpSyncError(f"TOML 写入自检失败：[mcp_servers.{name}].{rk} 未按预期移除")
    for pname in pruned_names:
        if isinstance(after_servers, dict) and pname in after_servers:
            raise McpSyncError(f"TOML 写入自检失败：退管条目「{pname}」未完整移除")

    return rendered_text.encode("utf-8"), actions, conflicts, next_managed


# ── Surgical YAML editor (Hermes) ─────────────────────────────────────────

def _yaml_scalar(val: str) -> str:
    """Type-safe YAML 1.1/1.2 scalar serializer: always quotes booleans/null/numbers/special strings."""
    if (
        val == ""
        or val == "-"
        or val.startswith("- ")
        or _YAML_AMBIGUOUS_RE.match(val)
        or any(ch in val for ch in (":", "#", "{", "}", "[", "]", ",", "&", "*", "?", "|", ">", "'", '"', "%", "@", "`", "!", "\n", "\r", "\t"))
        or val.strip() != val
    ):
        return json.dumps(val, ensure_ascii=False)
    return val


def _strip_yaml_comment(raw: str) -> str:
    """Strip an unquoted trailing YAML `# comment` while leaving `#` inside single/double quotes intact."""
    s = raw.strip()
    quote: str | None = None
    i = 0
    while i < len(s):
        ch = s[i]
        if quote == '"':
            if ch == "\\":
                i += 2
                continue
            if ch == '"':
                quote = None
        elif quote == "'":
            if ch == "'":
                if i + 1 < len(s) and s[i + 1] == "'":
                    i += 2
                    continue
                quote = None
        else:
            if ch in ('"', "'"):
                quote = ch
            elif ch == "#" and (i == 0 or s[i - 1].isspace()):
                return s[:i].rstrip()
        i += 1
    return s


def _yaml_unquote(raw: str) -> str:
    s = _strip_yaml_comment(raw)
    if not s:
        return ""
    if len(s) >= 2 and s[0] == '"' and s[-1] == '"':
        try:
            val = json.loads(s)
            return val if isinstance(val, str) else s[1:-1]
        except json.JSONDecodeError:
            return s[1:-1]
    if len(s) >= 2 and s[0] == "'" and s[-1] == "'":
        return s[1:-1].replace("''", "'")
    return s


def _split_yaml_flow_items(inner: str) -> list[str]:
    items: list[str] = []
    cur: list[str] = []
    quote: str | None = None
    depth = 0
    i = 0
    while i < len(inner):
        ch = inner[i]
        if quote == '"':
            cur.append(ch)
            if ch == "\\" and i + 1 < len(inner):
                i += 1
                cur.append(inner[i])
            elif ch == '"':
                quote = None
        elif quote == "'":
            cur.append(ch)
            if ch == "'":
                if i + 1 < len(inner) and inner[i + 1] == "'":
                    i += 1
                    cur.append(inner[i])
                else:
                    quote = None
        else:
            if ch in ('"', "'"):
                quote = ch
                cur.append(ch)
            elif ch in ("[", "{"):
                depth += 1
                cur.append(ch)
            elif ch in ("]", "}"):
                depth = max(0, depth - 1)
                cur.append(ch)
            elif ch == "," and depth == 0:
                part = "".join(cur).strip()
                if part:
                    items.append(part)
                cur = []
            else:
                cur.append(ch)
        i += 1
    tail = "".join(cur).strip()
    if tail:
        items.append(tail)
    return items


def _parse_yaml_flow_list(val_raw: str) -> list[str]:
    s = _strip_yaml_comment(val_raw)
    try:
        loaded = json.loads(s)
        if isinstance(loaded, list):
            return [str(x) for x in loaded]
    except json.JSONDecodeError:
        pass
    inner = s[1:-1].strip() if s.startswith("[") and s.endswith("]") else ""
    if not inner:
        return []
    return [_yaml_unquote(item) for item in _split_yaml_flow_items(inner)]


def _parse_yaml_flow_map(val_raw: str) -> dict[str, str]:
    s = _strip_yaml_comment(val_raw)
    try:
        loaded = json.loads(s)
        if isinstance(loaded, dict):
            return {str(k): str(v) for k, v in loaded.items()}
    except json.JSONDecodeError:
        pass
    inner = s[1:-1].strip() if s.startswith("{") and s.endswith("}") else ""
    if not inner:
        return {}
    out: dict[str, str] = {}
    for item in _split_yaml_flow_items(inner):
        if ":" in item:
            k, v = item.split(":", 1)
            out[_yaml_unquote(k)] = _yaml_unquote(v)
    return out


def _parse_hermes_entry_fields(block_lines: list[str]) -> tuple[list[tuple[str, list[str]]], dict]:
    """Parse one 4-space-indented entry under `mcp_servers:` into ordered `(key, raw_lines)` blocks
    plus extracted typed fields (`url`, `command`, `args`, `env`, `enabled`, `disabled`, `headers`)."""
    fields_order: list[tuple[str, list[str]]] = []
    parsed: dict = {"args": None, "env": {}, "headers": {}}
    i = 0
    n = len(block_lines)
    while i < n:
        ln = block_lines[i]
        if not ln.strip() or ln.lstrip().startswith("#"):
            fields_order.append(("__raw__", [ln]))
            i += 1
            continue
        m = _YAML_KEY_LINE_RE.match(ln)
        if m and len(m.group(1)) == 4:
            key = _yaml_unquote(m.group(2))
            val_raw = _strip_yaml_comment(m.group(3) or "")
            j = i + 1
            while j < n:
                nxt = block_lines[j]
                if not nxt.strip():
                    j += 1
                    continue
                if nxt.startswith("    ") and not nxt.startswith("     ") and _YAML_KEY_LINE_RE.match(nxt):
                    break
                if not nxt.startswith("    "):
                    break
                j += 1
            raw_slice = block_lines[i:j]
            fields_order.append((key, raw_slice))
            if key in ("url", "command", "type", "transport", "enabled", "disabled"):
                parsed[key] = _yaml_unquote(val_raw)
            elif key == "args":
                if val_raw.startswith("[") and val_raw.endswith("]"):
                    parsed["args"] = _parse_yaml_flow_list(val_raw)
                else:
                    arr: list[str] = []
                    for sub in raw_slice[1:]:
                        sm = re.match(r"^\s*-\s+(.*)$", sub)
                        if sm:
                            arr.append(_yaml_unquote(sm.group(1)))
                    parsed["args"] = arr
            elif key in ("env", "headers"):
                if val_raw.startswith("{") and val_raw.endswith("}"):
                    d = _parse_yaml_flow_map(val_raw)
                else:
                    d = {}
                    for sub in raw_slice[1:]:
                        km = _YAML_KEY_LINE_RE.match(sub)
                        if km and len(km.group(1)) >= 6:
                            d[_yaml_unquote(km.group(2))] = _yaml_unquote(km.group(3) or "")
                parsed[key] = d
            i = j
            continue
        fields_order.append(("__raw__", [ln]))
        i += 1
    return fields_order, parsed


def _format_yaml_field(key: str, value) -> list[str]:
    if key in ("url", "command"):
        return [f"    {key}: {_yaml_scalar(str(value))}"]
    if key == "enabled":
        return [f"    enabled: {'true' if value else 'false'}"]
    if key == "args":
        args = [str(a) for a in value]
        if not args:
            return ["    args: []"]
        return ["    args:"] + [f"      - {_yaml_scalar(a)}" for a in args]
    if key == "env":
        if not value:
            return ["    env: {}"]
        return ["    env:"] + [f"      {_yaml_scalar(str(k))}: {_yaml_scalar(str(v))}" for k, v in value.items()]
    raise McpSyncError(f"不支持的 Hermes YAML 字段：{key}")


def _format_hermes_entry(name: str, spec: dict, existing_cmd: str | None) -> list[str]:
    out = [f"  {_yaml_scalar(name)}:"]
    if spec["transport"] == "http":
        out.extend(_format_yaml_field("url", spec["url"]))
    else:
        cmd = _resolve_command(spec["command"], existing_cmd)
        out.extend(_format_yaml_field("command", cmd))
        out.extend(_format_yaml_field("args", spec.get("args") or []))
        env_names = [str(v) for v in (spec.get("env") or [])]
        if env_names:
            out.extend(_format_yaml_field("env", {v: f"${{{v}}}" for v in env_names}))
    out.append("    enabled: true")
    return out


def _plan_hermes_host(
    path: Path,
    desired: list[tuple[str, dict]],
    prev_managed: set[str],
    unmanaged_lower: set[str],
    enable_disabled: bool,
    prune_retired: bool,
) -> tuple[bytes | None, list[dict], list[dict], set[str]]:
    if path.is_file():
        raw_text = path.read_text(encoding="utf-8")
        try:
            existing_entries, _ = mcp_mod.read_hermes(path)
        except mcp_mod.Unreadable as exc:
            raise McpSyncError(f"无法解析 {_tilde(path)}（{exc}）。修复：修正 Hermes YAML 缩进后重试") from exc
    else:
        raw_text = ""
        existing_entries = []

    by_name = {e["name"]: e for e in existing_entries}
    lower_index = {e["name"].lower(): e["name"] for e in existing_entries}
    lines = normalize(raw_text).split("\n") if raw_text else []
    if lines and lines[-1] == "":
        lines = lines[:-1]

    # MCP-06: detect bare OR quoted top-level `mcp_servers:` (including `{}` with trailing comments)
    ms_indices = [i for i, ln in enumerate(lines) if _YAML_MCP_TOP_RE.match(ln)]
    if len(ms_indices) > 1:
        raise McpSyncError(f"{_tilde(path)} 存在多个顶层 mcp_servers 键。修复：合并为一个后再同步")
    ms_idx = ms_indices[0] if ms_indices else None
    ms_end = len(lines)
    if ms_idx is not None:
        j = ms_idx + 1
        while j < len(lines):
            if lines[j].strip() and not lines[j].startswith((" ", "\t", "#")):
                break
            j += 1
        ms_end = j

    def find_entry_span(entry_name: str) -> tuple[int, int] | None:
        if ms_idx is None:
            return None
        for k in range(ms_idx + 1, ms_end):
            m = _YAML_KEY_LINE_RE.match(lines[k])
            if m and len(m.group(1)) == 2 and _yaml_unquote(m.group(2)) == entry_name:
                end = k + 1
                while end < ms_end:
                    if lines[end].strip() and not lines[end].startswith("    ") and not lines[end].lstrip().startswith("#"):
                        break
                    end += 1
                return (k, end)
        return None

    actions: list[dict] = []
    conflicts: list[dict] = []
    next_managed: set[str] = set()
    desired_names = {n for n, _ in desired}
    to_append: list[str] = []

    for name, spec in desired:
        lower = name.lower()
        if lower in lower_index and lower_index[lower] != name:
            conflicts.append({
                "server": name,
                "kind": "case_collision",
                "detail": f"宿主已有只差大小写的条目「{lower_index[lower]}」，跳过写入避免重复注册",
            })
            actions.append({"server": name, "action": "conflict", "detail": f"大小写冲突：{lower_index[lower]}"})
            if name in prev_managed and name in by_name:
                next_managed.add(name)
            continue

        if spec["transport"] == "http" and spec.get("auth_env"):
            actions.append({
                "server": name,
                "action": "skipped",
                "reason": "unsupported_auth_env",
                "detail": "hermes 无已验证的原生 auth_env 注入支持；请改用共享门面或保持未启用",
            })
            if name in prev_managed and name in by_name:
                next_managed.add(name)
            continue

        cur = by_name.get(name)
        if cur is not None:
            if not cur["enabled"] and not enable_disabled:
                conflicts.append({
                    "server": name,
                    "kind": "local_disabled",
                    "detail": f"宿主里「{name}」已手动停用，保留停用状态（加 --enable-disabled 才会重新启用）",
                })
                actions.append({"server": name, "action": "kept_disabled", "detail": "保留本地停用状态"})
                next_managed.add(name)
                continue

            span = find_entry_span(name)
            if span is None:
                raise McpSyncError(f"无法在 {_tilde(path)} 定位条目「{name}」的缩进块")
            entry_start, entry_end = span
            fields_order, parsed = _parse_hermes_entry_fields(lines[entry_start + 1 : entry_end])

            # MCP-01: refuse silently carrying auth headers across changed endpoint
            old_url = parsed.get("url")
            endpoint_changed = (spec["transport"] == "http" and old_url != spec["url"]) or (
                spec["transport"] == "stdio" and bool(old_url)
            )
            if endpoint_changed and _has_auth_headers(parsed.get("headers")):
                conflicts.append({
                    "server": name,
                    "kind": "auth_migration_required",
                    "detail": f"「{name}」端点已变更但旧 YAML 块含认证 headers，拒绝带到新端点；请手工清理后重跑",
                })
                actions.append({"server": name, "action": "conflict", "detail": "目标变更且存在旧认证 headers"})
                next_managed.add(name)
                continue

            # MCP-05 / MCP-11: compare full managed fields and preserve untouched env lines verbatim
            desired_fields: dict = {}
            remove_keys: set[str] = set()
            missing_env: list[str] = []
            if spec["transport"] == "http":
                desired_fields["url"] = spec["url"]
                remove_keys |= {"command", "args"}
                if str(parsed.get("type") or "").lower() in ("stdio", "sse"):
                    remove_keys.add("type")
                if str(parsed.get("transport") or "").lower() in ("stdio", "sse"):
                    remove_keys.add("transport")
            else:
                desired_fields["command"] = _resolve_command(spec["command"], parsed.get("command"))
                desired_fields["args"] = [str(a) for a in (spec.get("args") or [])]
                env_names = [str(v) for v in (spec.get("env") or [])]
                existing_env = parsed.get("env") or {}
                missing_env = [v for v in env_names if v not in existing_env]
                remove_keys |= {"url", "type", "transport"}
            if enable_disabled and not cur["enabled"]:
                desired_fields["enabled"] = True
                remove_keys.add("disabled")

            changed = False
            if spec["transport"] == "http":
                if parsed.get("url") != desired_fields["url"] or parsed.get("command") is not None or any(parsed.get(rk) is not None for rk in remove_keys):
                    changed = True
            else:
                if (
                    parsed.get("command") != desired_fields["command"]
                    or (parsed.get("args") or []) != desired_fields["args"]
                    or parsed.get("url") is not None
                    or any(parsed.get(rk) is not None for rk in remove_keys)
                ):
                    changed = True
                if missing_env:
                    changed = True
            if "enabled" in desired_fields:
                changed = True

            if not changed:
                actions.append({"server": name, "action": "unchanged", "detail": "已是最新"})
                next_managed.add(name)
                continue

            new_block = [lines[entry_start]]
            seen_keys: set[str] = set()
            env_seen = False
            for k, raw_slice in fields_order:
                if k == "__raw__":
                    new_block.extend(raw_slice)
                    continue
                if k in remove_keys:
                    continue
                if k == "env":
                    env_seen = True
                    if not missing_env:
                        # MCP-11: preserve untouched env lines, quotes, and inline comments verbatim
                        new_block.extend(raw_slice)
                    else:
                        head_m = _YAML_KEY_LINE_RE.match(raw_slice[0])
                        head_val = _strip_yaml_comment((head_m.group(3) or "") if head_m else "")
                        if head_val.startswith("{") and head_val.endswith("}"):
                            existing_map = _parse_yaml_flow_map(head_val)
                            merged_map = dict(existing_map)
                            for v in missing_env:
                                merged_map[v] = f"${{{v}}}"
                            new_block.extend(_format_yaml_field("env", merged_map))
                        else:
                            # F03: detect and match existing child indentation (e.g. 6 or 8 spaces)
                            child_indent = "      "
                            for sub in raw_slice[1:]:
                                km = _YAML_KEY_LINE_RE.match(sub)
                                if km and len(km.group(1)) >= 6:
                                    child_indent = km.group(1)
                                    break
                            trailing = 0
                            while trailing < len(raw_slice) and raw_slice[len(raw_slice) - 1 - trailing].strip() == "":
                                trailing += 1
                            cut = len(raw_slice) - trailing
                            new_block.extend(raw_slice[:cut])
                            for v in missing_env:
                                new_block.append(f"{child_indent}{_yaml_scalar(v)}: {_yaml_scalar(f'${{{v}}}')}")
                            new_block.extend(raw_slice[cut:])
                    continue
                if k in desired_fields:
                    new_block.extend(_format_yaml_field(k, desired_fields[k]))
                    seen_keys.add(k)
                else:
                    # Preserves headers, connect_timeout, timeout, and any other host extensions verbatim!
                    new_block.extend(raw_slice)
            for k, v in desired_fields.items():
                if k not in seen_keys:
                    new_block.extend(_format_yaml_field(k, v))
            if missing_env and not env_seen:
                new_block.extend(_format_yaml_field("env", {v: f"${{{v}}}" for v in missing_env}))

            lines = lines[:entry_start] + new_block + lines[entry_end:]
            ms_end = ms_end - (entry_end - entry_start) + len(new_block)
            actions.append({"server": name, "action": "update", "detail": "按字段更新受管 YAML 并保留所有宿主扩展"})
            next_managed.add(name)
        else:
            to_append.extend(_format_hermes_entry(name, spec, None))
            actions.append({"server": name, "action": "add", "detail": f"新增受管 YAML 条目「{name}」"})
            next_managed.add(name)

    for old_name in sorted(prev_managed - desired_names):
        if old_name.lower() in unmanaged_lower:
            actions.append({"server": old_name, "action": "unmanaged_kept", "detail": "已转交本地 mcp_unmanaged，不清理"})
            continue
        if old_name in by_name:
            if prune_retired:
                span = find_entry_span(old_name)
                if span is not None:
                    k, end = span
                    lines = lines[:k] + lines[end:]
                    ms_end -= (end - k)
                    actions.append({"server": old_name, "action": "pruned", "detail": "按 --prune-retired 移除退管 YAML 块"})
            else:
                conflicts.append({
                    "server": old_name,
                    "kind": "retired_managed",
                    "detail": f"「{old_name}」曾受管现已不在清单落点中，默认保留（加 --prune-retired 才移除）",
                })
                actions.append({"server": old_name, "action": "retired_kept", "detail": "退管条目暂保留"})
                next_managed.add(old_name)

    if to_append:
        if ms_idx is None:
            if lines and lines[-1].strip():
                lines.append("")
            lines.append("mcp_servers:")
            lines.extend(to_append)
        else:
            m_top = _YAML_MCP_TOP_RE.match(lines[ms_idx])
            rest = (m_top.group(1) or "").strip() if m_top else ""
            if rest.startswith("{}"):
                # Preserve any trailing comment after `{}` while converting to block mapping
                comment = rest[2:].strip()
                lines[ms_idx] = f"mcp_servers: {comment}".rstrip() if comment.startswith("#") else "mcp_servers:"
            insert_at = ms_end
            while insert_at > ms_idx + 1 and lines[insert_at - 1].strip() == "":
                insert_at -= 1
            lines = lines[:insert_at] + to_append + lines[insert_at:]

    rendered_text = ("\n".join(lines) + "\n") if lines else ""
    if path.is_file() and rendered_text == normalize(raw_text):
        return None, actions, conflicts, next_managed

    # MCP-06: verify single top-level mcp_servers key + read_hermes parse check
    final_lines = rendered_text.splitlines()
    if sum(1 for ln in final_lines if _YAML_MCP_TOP_RE.match(ln)) > 1:
        raise McpSyncError("生成的 Hermes YAML 包含重复的 mcp_servers 顶层键，已中止写入")
    with tempfile.NamedTemporaryFile("w", suffix=".yaml", encoding="utf-8", delete=False) as tf:
        tf.write(rendered_text)
        tf_path = Path(tf.name)
    try:
        mcp_mod.read_hermes(tf_path)
    except mcp_mod.Unreadable as exc:
        raise McpSyncError(f"生成的 Hermes YAML 未通过自检（{exc}），已中止写入") from exc
    finally:
        tf_path.unlink(missing_ok=True)
    try:
        import yaml  # type: ignore
    except ImportError:
        yaml = None
    if yaml is not None:
        try:
            yaml.safe_load(rendered_text)
        except Exception as exc:
            raise McpSyncError(f"生成的 Hermes YAML 未通过独立 YAML 解析校验（{exc}），已中止写入") from exc
    return rendered_text.encode("utf-8"), actions, conflicts, next_managed


# ── Orchestrator ──────────────────────────────────────────────────────────

def _ensure_local_env(manifest: dict, env: str) -> None:
    """F01: refuse local `~/` MCP reads/writes when `env` is a remote-exec environment."""
    envs_tbl = manifest.get("environments") if isinstance(manifest.get("environments"), dict) else {}
    env_cfg = envs_tbl.get(env) if isinstance(envs_tbl.get(env), dict) else {}
    if env_cfg.get("access") == "remote-exec" or isinstance(env_cfg.get("exec"), list):
        raise McpSyncError(
            f"环境「{env}」是 remote-exec 远程环境，不能在本机直接读写其 ~/ MCP 配置。"
            f"修复：请在该远程环境内执行，或改用本机环境 --env"
        )


def resolve_mcp_targets(manifest: dict, env: str, target_id: str | None = None) -> list[dict]:
    """Unified target resolution for compare / plan / sync: rejects cross-env --target and remote-exec envs."""
    _ensure_local_env(manifest, env)
    if target_id:
        t = find_target(manifest, target_id)
        if t.get("env") != env:
            raise McpSyncError(
                f"落点「{target_id}」属于环境 {t.get('env')}，与当前环境 {env} 不一致。"
                f"修复：去掉 --env 或改成 --env {t.get('env')}"
            )
        return [t]
    return [
        t for t in manifest.get("targets", [])
        if isinstance(t, dict) and t.get("env") == env and isinstance(t.get("mcp_config"), str)
    ]


def sync_target(
    manifest: dict,
    target: dict,
    write: bool = False,
    enable_disabled: bool = False,
    prune_retired: bool = False,
    disable_grok_compat: bool = False,
    state_root: Path | None = None,
    project_dir: Path | None = None,
) -> dict:
    """Plan or execute idempotent MCP projection for one target."""
    tid = str(target.get("id") or "")
    host = str(target.get("host") or "")
    env = str(target.get("env") or "")
    _ensure_local_env(manifest, env)
    path = mcp_mod.config_path(target)
    if path is None:
        return {"target": tid, "host": host, "status": "skipped", "reason": "no_mcp_config", "actions": [], "conflicts": []}
    if host not in SUPPORTED_HOSTS:
        raise McpSyncError(f"宿主「{host}」暂不支持 MCP 投影（已支持：{list(SUPPORTED_HOSTS)}）")
    if path.is_symlink():
        raise McpSyncError(
            f"目标配置 {_tilde(path)} 是符号链接，拒绝写入以免破坏链接目标。"
            f"修复：确认主配置为实体文件后重试"
        )

    specs = manifest.get("mcp") if isinstance(manifest.get("mcp"), dict) else {}
    envs_tbl = manifest.get("environments") if isinstance(manifest.get("environments"), dict) else {}
    env_cfg = envs_tbl.get(env) if isinstance(envs_tbl.get(env), dict) else {}
    denied_vis = {str(v) for v in (env_cfg.get("deny_visibility") or []) if isinstance(v, str)}
    unmanaged_lower = {str(n).lower() for n in (target.get("mcp_unmanaged") or []) if isinstance(n, str)}

    if "mcp_delivery" in target:
        md = target["mcp_delivery"]
        if not isinstance(md, dict):
            raise McpSyncError(f"落点「{tid}」的 mcp_delivery 必须是表")
        for sname, dlv in md.items():
            if not isinstance(dlv, str) or dlv not in hub_export.MCP_DELIVERIES:
                raise McpSyncError(
                    f"落点「{tid}」的 mcp_delivery.{sname}={dlv!r} 无效（必须是 {list(hub_export.MCP_DELIVERIES)} 之一）。"
                    f"修复：改成 native 或 shared-facade"
                )

    desired: list[tuple[str, dict]] = []
    pre_actions: list[dict] = []
    for name in target.get("mcp", []) or []:
        if name not in specs:
            raise McpSyncError(f"落点「{tid}」引用了未定义的 server「{name}」。修复：先在清单补全 [mcp.{name}]")
        spec = specs[name]
        try:
            hub_export._validate_mcp_spec(name, spec)
        except hub_export.HubExportError as exc:
            raise McpSyncError(str(exc)) from exc
        if not mcp_mod.allowed_in(manifest, name, env):
            pre_actions.append({"server": name, "action": "skipped", "reason": "env_disallowed", "detail": f"不允许在 {env} 注册"})
            continue
        vis = spec.get("visibility")
        if isinstance(vis, str) and vis in denied_vis:
            pre_actions.append({"server": name, "action": "skipped", "reason": "visibility_denied", "detail": f"可见性 {vis} 被 {env} 禁止"})
            continue
        delivery = _effective_delivery(target, name, spec, target_id=tid)
        if delivery == "shared-facade":
            # MCP-09: fail closed unless auth_class == delegated-oauth and facade_link is valid
            _validate_shared_facade_eligibility(name, spec, tid)
            pre_actions.append({
                "server": name,
                "action": "shared_facade",
                "facadeLink": spec["facade_link"],
                "detail": f"按 shared-facade（{spec['facade_link']}）交付，不写入宿主原生 MCP 配置",
            })
            continue
        desired.append((name, spec))

    raw_gc = target.get("mcp_grok_disable_compat", False)
    if not isinstance(raw_gc, bool):
        raise McpSyncError(
            f"落点「{tid}」的 mcp_grok_disable_compat={raw_gc!r} 必须是布尔值（true/false）。"
            f"修复：在清单里改成不带引号的 true 或 false"
        )
    if raw_gc and host != "grok":
        raise McpSyncError(f"落点「{tid}」的宿主是 {host}，不支持 mcp_grok_disable_compat")
    grok_compat_flag = bool(disable_grok_compat or raw_gc)
    binding_key = _state_binding_key(tid, path)

    def run_plan() -> tuple[bytes | None, list[dict], list[dict], set[str], set[str]]:
        state = load_managed_state(state_root)
        prev_entry = state.get("bindings", {}).get(binding_key, {})
        prev_managed = set(prev_entry.get("servers") or []) if isinstance(prev_entry, dict) else set()
        if host in JSON_HOSTS:
            payload, acts, confs, next_m = _plan_json_host(
                host, path, desired, prev_managed, unmanaged_lower, enable_disabled, prune_retired
            )
        elif host in TOML_HOSTS:
            payload, acts, confs, next_m = _plan_toml_host(
                manifest, target, host, path, desired, prev_managed, unmanaged_lower,
                enable_disabled, prune_retired, grok_compat_flag, project_dir=project_dir,
            )
        else:
            payload, acts, confs, next_m = _plan_hermes_host(
                path, desired, prev_managed, unmanaged_lower, enable_disabled, prune_retired
            )
        return payload, acts, confs, prev_managed, next_m

    snapshots: list[str] = []
    if not write:
        payload, actions, conflicts, _, _ = run_plan()
        status = "unchanged" if payload is None else "would_write"
    else:
        # MCP-03: lock target config BEFORE reading and planning so concurrent writers serialize cleanly
        lock_file = _lock_path_for(path, state_root=state_root)
        lock_fh = lock_file.open("a+", encoding="utf-8")
        try:
            if fcntl is not None:
                fcntl.flock(lock_fh.fileno(), fcntl.LOCK_EX)
            if path.is_symlink():
                raise McpSyncError(f"目标配置 {_tilde(path)} 变为符号链接，已中止写入")
            payload, actions, conflicts, prev_managed, next_managed = run_plan()
            if payload is None:
                status = "unchanged"
                if next_managed != prev_managed:
                    _update_managed_state(state_root, binding_key, next_managed)
            else:
                if path.is_file():
                    snaps = render_mod.snapshot_files([path], tid)
                    snapshots = [_tilde(p) for p in snaps]
                tmp = _write_temp_bytes(path, payload, default_mode=0o600 if host == "claude-code" else 0o644)
                os.replace(tmp, path)
                _update_managed_state(state_root, binding_key, next_managed)
                status = "written"
        finally:
            if fcntl is not None:
                try:
                    fcntl.flock(lock_fh.fileno(), fcntl.LOCK_UN)
                except OSError:
                    pass
            lock_fh.close()

    res = {
        "target": tid,
        "host": host,
        "path": _tilde(path),
        "status": status,
        "actions": pre_actions + actions,
        "conflicts": conflicts,
    }
    if snapshots:
        res["snapshots"] = snapshots
    return res


def sync_env(
    manifest: dict,
    env: str,
    target_id: str | None = None,
    write: bool = False,
    enable_disabled: bool = False,
    prune_retired: bool = False,
    disable_grok_compat: bool = False,
    state_root: Path | None = None,
    project_dir: Path | None = None,
) -> dict:
    targets = resolve_mcp_targets(manifest, env, target_id=target_id)
    results = [
        sync_target(
            manifest,
            t,
            write=write,
            enable_disabled=enable_disabled,
            prune_retired=prune_retired,
            disable_grok_compat=disable_grok_compat,
            state_root=state_root,
            project_dir=project_dir,
        )
        for t in targets
    ]
    return {
        "schemaVersion": 1,
        "environment": env,
        "write": write,
        "results": results,
    }
