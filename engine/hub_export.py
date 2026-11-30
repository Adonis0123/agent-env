#!/usr/bin/env python3
"""Export vendor-neutral local hub contracts from manifest/habits.toml:
  - <out>/hosts.json        (schemaVersion 1 read-only host observation registry)
  - <out>/mcp/servers.json  (schemaVersion 1 canonical MCP server catalog; env var names only, never secrets)

Deterministic and byte-stable (no timestamps). Dry-run by default; pass write=True
to snapshot existing files and atomically publish both files under a persistent per-output
lock with byte-exact rollback on partial failure.
No user-specific paths live here; every path comes from the manifest.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import tempfile
from pathlib import Path
from urllib.parse import urlparse

try:
    import fcntl
except ImportError:  # pragma: no cover - non-POSIX fallback
    fcntl = None

import mcp as mcp_mod
import render as render_mod
from habits import limit_unit

SCHEMA_VERSION = 1
HOST_ID_ALIASES = {
    "agy": "antigravity",
    "claude-code": "claude",
}
MCP_FORMAT_BY_EXT = {
    ".json": "json",
    ".toml": "toml",
    ".yaml": "yaml",
    ".yml": "yaml",
}
MCP_FORMAT_BY_READER = {
    mcp_mod.read_json_servers: "json",
    mcp_mod.read_codex: "toml",
    mcp_mod.read_grok: "toml",
    mcp_mod.read_hermes: "yaml",
}
_ENV_NAME_RE = re.compile(r"\A[A-Za-z_][A-Za-z0-9_]*\Z")
_FACADE_LINK_RE = re.compile(r"\A[A-Za-z0-9][A-Za-z0-9._-]*\Z")
MCP_AUTH_CLASSES = ("unauthenticated", "static-secret", "host-native-oauth", "delegated-oauth")
MCP_DELIVERIES = ("native", "shared-facade")
_SECRET_FLAG_RE = re.compile(
    r"^--?(?:[a-z0-9-]*-)?(token|api[-_]?key|secret|password|passwd|auth|bearer|client[-_]?secret|access[-_]?key|private[-_]?key)(?:=(.*))?$",
    re.IGNORECASE,
)
_INLINE_SECRET_VALUE_RE = re.compile(
    r"(?:^Bearer\s+\S+|^(?:ghp|gho|ghu|ghs|ghr|github_pat|sk|xoxb|xoxp|figd|AIza)_[A-Za-z0-9_-]{6,}|^sk-[A-Za-z0-9_-]{10,})",
    re.IGNORECASE,
)
_ENV_ASSIGN_SECRET_RE = re.compile(
    r"^[A-Za-z_][A-Za-z0-9_]*(?:TOKEN|KEY|SECRET|PASS|AUTH)[A-Za-z0-9_]*=.+$",
    re.IGNORECASE,
)
_URL_EMBED_RE = re.compile(r"[A-Za-z][A-Za-z0-9+.-]*://\S+")


class HubExportError(Exception):
    """Validation or write failure during hub export; message includes a fix hint."""


def normalize_host_id(host: str) -> str:
    return HOST_ID_ALIASES.get(host, host)


def _tilde(path: str | Path) -> str:
    raw = str(path)
    if raw.startswith("~/") or raw == "~":
        return raw
    home = os.path.expanduser("~").rstrip(os.sep)
    if home and home != "~":
        for h in (home, os.path.realpath(home).rstrip(os.sep)):
            if raw == h or raw.startswith(h + os.sep):
                return "~" + raw[len(h):]
    return raw


def _unique(items: list[str]) -> list[str]:
    out: list[str] = []
    for item in items:
        if item and item not in out:
            out.append(item)
    return out


def _env_targets(manifest: dict, env: str) -> list[dict]:
    out = []
    for t in manifest.get("targets", []):
        if isinstance(t, dict) and (t.get("env") == env or str(t.get("id", "")).startswith(f"{env}/")):
            out.append(t)
    return out


def _target_rules_spec(target: dict) -> dict | None:
    hub = target.get("hub") if isinstance(target.get("hub"), dict) else {}
    paths: list[str] = []
    if isinstance(hub.get("rules_paths"), list):
        paths.extend(str(p) for p in hub["rules_paths"] if isinstance(p, str) and p.strip())
    else:
        for key in ("rules_output", "output"):
            val = target.get(key)
            if isinstance(val, str) and val.strip():
                paths.append(val.strip())
        if isinstance(target.get("also_output"), list):
            paths.extend(p.strip() for p in target["also_output"] if isinstance(p, str) and p.strip())
        for exp in target.get("expect", []) or []:
            if not isinstance(exp, dict) or exp.get("habit") != "rules":
                continue
            if exp.get("kind") in ("link", "contains") and isinstance(exp.get("path"), str) and exp["path"].strip():
                paths.append(exp["path"].strip())
    paths = _unique([_tilde(p) for p in paths])
    if not paths:
        return None
    spec: dict = {"paths": paths}
    limit_val = target.get("rule_limit_bytes")
    if isinstance(limit_val, int) and limit_val > 0:
        spec["limit"] = {"value": limit_val, "unit": limit_unit(target)}
    return spec


def _target_skills_spec(target: dict) -> dict | None:
    hub = target.get("hub") if isinstance(target.get("hub"), dict) else {}
    config_path = hub.get("skills_config") if isinstance(hub.get("skills_config"), str) else target.get("skills_config")
    roots: list[str] = []
    if isinstance(hub.get("skills_roots"), list):
        roots.extend(p.strip() for p in hub["skills_roots"] if isinstance(p, str) and p.strip())
    elif isinstance(target.get("company_skills_dir"), str) and target["company_skills_dir"].strip():
        roots.append(target["company_skills_dir"].strip())
    roots = _unique([_tilde(p) for p in roots])
    spec: dict = {}
    if isinstance(config_path, str) and config_path.strip():
        spec["configPath"] = _tilde(config_path.strip())
    if roots:
        spec["roots"] = roots
    return spec or None


def _target_mcp_spec(target: dict) -> dict | None:
    mcp_cfg = target.get("mcp_config")
    if not isinstance(mcp_cfg, str) or not mcp_cfg.strip():
        return None
    raw_host = target.get("host")
    fmt = None
    if isinstance(raw_host, str):
        reader = mcp_mod.READERS.get(raw_host.strip())
        if reader is not None:
            fmt = MCP_FORMAT_BY_READER.get(reader)
    if not fmt:
        ext = Path(mcp_cfg.strip()).suffix.lower()
        fmt = MCP_FORMAT_BY_EXT.get(ext)
    if not fmt:
        return None
    return {"path": _tilde(mcp_cfg.strip()), "format": fmt}


def _target_hooks_spec(target: dict) -> dict | None:
    hub = target.get("hub") if isinstance(target.get("hub"), dict) else {}
    if isinstance(hub.get("hooks_path"), str) and hub["hooks_path"].strip():
        return {"path": _tilde(hub["hooks_path"].strip())}
    for exp in target.get("expect", []) or []:
        if isinstance(exp, dict) and exp.get("habit") == "hooks" and isinstance(exp.get("path"), str) and exp["path"].strip():
            return {"path": _tilde(exp["path"].strip())}
    return None


def _resolve_display_path(raw: str) -> str:
    expanded = Path(os.path.expanduser(raw))
    try:
        resolved = expanded.resolve()
    except OSError:
        resolved = expanded
    return _tilde(resolved)


def _is_env_ref(value: str) -> bool:
    v = value.strip()
    return bool(re.fullmatch(r"\$\{?[A-Za-z_][A-Za-z0-9_]*\}?", v))


def _validate_url(name: str, raw_url: str, field_label: str = "url", require_http: bool = True) -> None:
    try:
        parsed = urlparse(raw_url.strip())
        _ = parsed.port
    except ValueError:
        raise HubExportError(
            f"[mcp.{name}] 的 {field_label} 格式无效（已隐藏原值）。修复：填写合法且不含凭据的 URL"
        ) from None
    if require_http and (parsed.scheme not in ("http", "https") or not parsed.hostname):
        raise HubExportError(
            f"[mcp.{name}] 的 {field_label} 格式无效（已隐藏原值）。修复：填写不含凭据的 http(s) URL"
        )
    if parsed.username is not None or parsed.password is not None:
        raise HubExportError(
            f"[mcp.{name}] 的 {field_label} 包含内联凭据（已隐藏原值）。修复：移除 URL 中的用户名/密码，改用 auth_env 或 env"
        )
    if parsed.query or parsed.fragment:
        raise HubExportError(
            f"[mcp.{name}] 的 {field_label} 包含查询参数或片段（已隐藏原值）。修复：移除 URL 中的 query/fragment，凭据改用 auth_env 或 env"
        )


def _validate_mcp_spec(name: str, spec: dict) -> None:
    if "envs" in spec:
        envs = spec["envs"]
        if not isinstance(envs, list) or not all(isinstance(e, str) and e.strip() for e in envs):
            raise HubExportError(
                f"[mcp.{name}] 的 envs 必须是非空字符串列表。修复：改成 envs = [\"mac\"] 这样的数组，或去掉 envs 字段"
            )

    transport = spec.get("transport")
    if transport not in mcp_mod.TRANSPORTS:
        raise HubExportError(
            f"[mcp.{name}] 的 transport 无效（必须是 {list(mcp_mod.TRANSPORTS)} 之一）。"
            f"修复：在清单 [mcp.{name}] 写明合法的 transport"
        )

    if transport == "stdio":
        cmd = spec.get("command")
        if not isinstance(cmd, str) or not cmd.strip():
            raise HubExportError(
                f"[mcp.{name}] 是 stdio 传输，缺少必需的 command。修复：在清单 [mcp.{name}] 补上非空 command"
            )
    elif transport == "http":
        url_val = spec.get("url")
        if not isinstance(url_val, str) or not url_val.strip():
            raise HubExportError(
                f"[mcp.{name}] 是 http 传输，缺少必需的 url。修复：在清单 [mcp.{name}] 补上不含凭据的 http(s) URL"
            )

    if "env" in spec:
        env_list = spec["env"]
        if not isinstance(env_list, list):
            raise HubExportError(
                f"[mcp.{name}] 的 env 必须是环境变量名列表。修复：只写变量名列表（如 env = [\"API_KEY\"]），不写值"
            )
        for item in env_list:
            if not isinstance(item, str) or not _ENV_NAME_RE.match(item):
                raise HubExportError(
                    f"[mcp.{name}] 的 env 包含非法条目或内联值（已隐藏原值）。"
                    f"修复：env 只写环境变量名（如 API_KEY），不要写 KEY=VALUE 或密钥"
                )

    if "auth_env" in spec:
        auth_env = spec["auth_env"]
        if transport != "http":
            raise HubExportError(
                f"[mcp.{name}] 是 {transport} 传输，不支持 auth_env。修复：改用 env = [\"变量名\"] 或检查 transport"
            )
        if not isinstance(auth_env, str) or not _ENV_NAME_RE.match(auth_env):
            raise HubExportError(
                f"[mcp.{name}] 的 auth_env 必须是单个环境变量名（已隐藏原值）。"
                f"修复：改成合法变量名（如 API_TOKEN），不要内联密钥值"
            )

    if "auth_class" in spec:
        ac = spec["auth_class"]
        if ac not in MCP_AUTH_CLASSES:
            raise HubExportError(
                f"[mcp.{name}] 的 auth_class 无效（必须是 {list(MCP_AUTH_CLASSES)} 之一）。"
                f"修复：检查清单 [mcp.{name}].auth_class"
            )
        if ac == "unauthenticated" and "auth_env" in spec:
            raise HubExportError(
                f"[mcp.{name}] 的 auth_class 为 unauthenticated 但声明了 auth_env。"
                f"修复：把 auth_class 改为 static-secret 或移除 auth_env"
            )

    if "delivery" in spec:
        dlv = spec["delivery"]
        if dlv not in MCP_DELIVERIES:
            raise HubExportError(
                f"[mcp.{name}] 的 delivery 无效（必须是 {list(MCP_DELIVERIES)} 之一）。"
                f"修复：检查清单 [mcp.{name}].delivery"
            )
        if dlv == "shared-facade":
            if spec.get("auth_class") != "delegated-oauth":
                raise HubExportError(
                    f"[mcp.{name}] 使用 shared-facade 交付，但 auth_class 不是 delegated-oauth。"
                    f"修复：仅 delegated-oauth 允许使用 shared-facade"
                )
            fl = spec.get("facade_link")
            if not isinstance(fl, str) or not _FACADE_LINK_RE.match(fl):
                raise HubExportError(
                    f"[mcp.{name}] 使用 shared-facade 交付，但缺少有效的 facade_link。"
                    f"修复：在 [mcp.{name}] 补上 facade_link"
                )

    if "facade_link" in spec:
        link = spec["facade_link"]
        if not isinstance(link, str) or not _FACADE_LINK_RE.match(link):
            raise HubExportError(
                f"[mcp.{name}] 的 facade_link 无效。修复：写仅含字母、数字、点、下划线、连字符的固定 CLI 名"
            )

    if "url" in spec:
        url = spec["url"]
        if not isinstance(url, str) or not url.strip():
            raise HubExportError(f"[mcp.{name}] 的 url 必须是非空字符串。修复：检查清单 [mcp.{name}].url")
        _validate_url(name, url, field_label="url", require_http=True)

    if "args" in spec:
        args = spec["args"]
        if not isinstance(args, list) or not all(isinstance(a, str) for a in args):
            raise HubExportError(f"[mcp.{name}] 的 args 必须是字符串列表。修复：检查清单 [mcp.{name}].args")
        i = 0
        while i < len(args):
            arg = args[i]
            if _INLINE_SECRET_VALUE_RE.search(arg) or _ENV_ASSIGN_SECRET_RE.match(arg):
                raise HubExportError(
                    f"[mcp.{name}] 的 args 包含疑似明文凭据（已隐藏原值）。修复：改通过环境变量名（env）传入"
                )
            for match in _URL_EMBED_RE.finditer(arg):
                _validate_url(name, match.group(0), field_label="args URL", require_http=False)
            hdr_eq = re.match(r"^(?:-H|--header)=(.*)$", arg, re.IGNORECASE)
            if hdr_eq:
                hdr = hdr_eq.group(1)
                if re.search(r"authorization|x-api-key|api-key|token|bearer", hdr, re.IGNORECASE) and not _is_env_ref(hdr):
                    raise HubExportError(
                        f"[mcp.{name}] 的 args 认证请求头包含疑似内联凭据（已隐藏原值）。修复：改用 auth_env 或 env"
                    )
                i += 1
                continue
            if arg.lower() in ("-h", "--header") and i + 1 < len(args):
                hdr = args[i + 1]
                if re.search(r"authorization|x-api-key|api-key|token|bearer", hdr, re.IGNORECASE) and not _is_env_ref(hdr):
                    raise HubExportError(
                        f"[mcp.{name}] 的 args 认证请求头包含疑似内联凭据（已隐藏原值）。修复：改用 auth_env 或 env"
                    )
                i += 2
                continue
            m = _SECRET_FLAG_RE.match(arg)
            if m:
                inline_val = m.group(2)
                if inline_val is not None:
                    if inline_val and not _is_env_ref(inline_val):
                        raise HubExportError(
                            f"[mcp.{name}] 的 args 参数包含疑似明文凭据（已隐藏原值）。修复：改用环境变量名（env）传入"
                        )
                elif i + 1 < len(args) and not args[i + 1].startswith("-"):
                    if not _is_env_ref(args[i + 1]):
                        raise HubExportError(
                            f"[mcp.{name}] 的 args 参数包含疑似明文凭据（已隐藏原值）。修复：改用环境变量名（env）传入"
                        )
                    i += 2
                    continue
            i += 1


def _derive_hub_root(sources: dict, out_root: Path | None) -> str:
    if out_root is not None:
        return _tilde(out_root)
    skills = sources.get("skills")
    if isinstance(skills, str) and skills.strip():
        return _tilde(Path(os.path.expanduser(skills.strip())).parent)
    return "~/.agents"


def build_hosts_registry(manifest: dict, env: str, out_root: Path | None = None) -> dict:
    """Build schemaVersion 1 hosts.json payload for `env`."""
    sources = manifest.get("sources") if isinstance(manifest.get("sources"), dict) else {}
    targets = _env_targets(manifest, env)

    shared_rules = None
    for t in targets:
        if isinstance(t.get("rules_output"), str) and t["rules_output"].strip():
            shared_rules = _tilde(t["rules_output"].strip())
            break
    if not shared_rules and isinstance(sources.get("rules"), str) and sources["rules"].strip():
        shared_rules = _tilde(sources["rules"].strip())

    rendered_from = None
    if isinstance(sources.get("rules_src"), str) and sources["rules_src"].strip():
        rendered_from = _resolve_display_path(sources["rules_src"].strip())

    hub_root = _derive_hub_root(sources, out_root)
    skills_dir = _tilde(sources["skills"].strip()) if isinstance(sources.get("skills"), str) and sources["skills"].strip() else f"{hub_root}/skills"
    hooks_src = _resolve_display_path(sources["hooks"].strip()) if isinstance(sources.get("hooks"), str) and sources["hooks"].strip() else None
    hub_meta: dict = {
        "root": hub_root,
        "skillsDir": skills_dir,
        "mcpCatalogPath": f"{hub_root}/mcp/servers.json",
    }
    if shared_rules:
        hub_meta["rulesPath"] = shared_rules
    if rendered_from:
        hub_meta["rulesSource"] = rendered_from
    if hooks_src:
        hub_meta["hooksSource"] = hooks_src

    hosts: dict[str, dict] = {}
    seen_targets: dict[str, str] = {}
    for target in targets:
        raw_host = target.get("host")
        if not isinstance(raw_host, str) or not raw_host.strip():
            continue
        host_id = normalize_host_id(raw_host.strip())
        target_id = str(target.get("id") or raw_host.strip())
        if host_id in seen_targets:
            raise HubExportError(
                f"环境「{env}」里落点「{seen_targets[host_id]}」与「{target_id}」归一化后同为宿主「{host_id}」。"
                f"修复：合并重复落点或修正 host 字段，避免导出时互相覆盖"
            )
        seen_targets[host_id] = target_id
        entry: dict = {}
        rules_spec = _target_rules_spec(target)
        if rules_spec is not None:
            entry["rules"] = rules_spec
        skills_spec = _target_skills_spec(target)
        if skills_spec is not None:
            entry["skills"] = skills_spec
        mcp_spec = _target_mcp_spec(target)
        if mcp_spec is not None:
            entry["mcp"] = mcp_spec
        hooks_spec = _target_hooks_spec(target)
        if hooks_spec is not None:
            entry["hooks"] = hooks_spec
        hosts[host_id] = entry

    payload: dict = {
        "schemaVersion": SCHEMA_VERSION,
        "environment": env,
    }
    if shared_rules:
        payload["sharedRulesPath"] = shared_rules
    if rendered_from:
        payload["renderedFrom"] = rendered_from
    payload["hub"] = hub_meta
    payload["hosts"] = dict(sorted(hosts.items()))
    return payload


def build_mcp_catalog(manifest: dict, env: str) -> dict:
    """Build schemaVersion 1 mcp/servers.json catalog for `env` (no secret values).

    Additive v1 fields (`authClass`, `delivery`, `facadeLink`, `targetDelivery`) are emitted
    only when declared in the manifest so existing v1 readers keep working unchanged.
    """
    mcp_table = manifest.get("mcp") if isinstance(manifest.get("mcp"), dict) else {}
    envs_table = manifest.get("environments") if isinstance(manifest.get("environments"), dict) else {}
    env_cfg = envs_table.get(env) if isinstance(envs_table.get(env), dict) else {}
    denied_vis = {
        str(v) for v in (env_cfg.get("deny_visibility") or [])
        if isinstance(v, str) and v
    }
    targets = _env_targets(manifest, env)

    targets_by_server: dict[str, list[str]] = {}
    delivery_by_server: dict[str, dict[str, str]] = {}
    for target in targets:
        raw_host = target.get("host")
        if not isinstance(raw_host, str) or not raw_host.strip():
            continue
        host_id = normalize_host_id(raw_host.strip())
        for name in target.get("mcp", []) or []:
            if isinstance(name, str) and name:
                targets_by_server.setdefault(name, []).append(host_id)
        md = target.get("mcp_delivery")
        if isinstance(md, dict):
            for name, dlv in md.items():
                if not isinstance(name, str) or not name:
                    continue
                if dlv not in MCP_DELIVERIES:
                    raise HubExportError(
                        f"落点「{target.get('id')}」的 mcp_delivery.{name} 无效（必须是 {list(MCP_DELIVERIES)} 之一）。"
                        f"修复：检查清单落点的 mcp_delivery"
                    )
                if dlv == "shared-facade":
                    s_spec = mcp_table.get(name) if isinstance(mcp_table.get(name), dict) else {}
                    if s_spec.get("auth_class") != "delegated-oauth":
                        raise HubExportError(
                            f"落点「{target.get('id')}」将「{name}」设为 shared-facade，但 auth_class 不是 delegated-oauth。"
                            f"修复：仅 delegated-oauth 允许使用 shared-facade"
                        )
                    fl = s_spec.get("facade_link")
                    if not isinstance(fl, str) or not _FACADE_LINK_RE.match(fl):
                        raise HubExportError(
                            f"落点「{target.get('id')}」将「{name}」设为 shared-facade，但缺少有效的 facade_link。"
                            f"修复：在 [mcp.{name}] 补上 facade_link"
                        )
                delivery_by_server.setdefault(name, {})[host_id] = dlv

    servers: dict[str, dict] = {}
    for name in sorted(mcp_table):
        spec = mcp_table[name]
        if not isinstance(spec, dict):
            raise HubExportError(f"[mcp.{name}] 必须是表。修复：检查清单 [mcp.{name}]")
        _validate_mcp_spec(name, spec)
        if not mcp_mod.allowed_in(manifest, name, env):
            continue
        vis = spec.get("visibility") if isinstance(spec.get("visibility"), str) else None
        if vis and vis in denied_vis:
            continue
        item: dict = {
            "transport": spec["transport"],
        }
        if isinstance(spec.get("command"), str) and spec["command"]:
            item["command"] = spec["command"]
        if isinstance(spec.get("args"), list):
            item["args"] = [str(a) for a in spec["args"]]
        if isinstance(spec.get("url"), str) and spec["url"]:
            item["url"] = spec["url"]
        env_names = spec.get("env") if isinstance(spec.get("env"), list) else []
        item["env"] = sorted(str(k) for k in env_names if isinstance(k, str) and k)
        if isinstance(spec.get("auth_env"), str) and spec["auth_env"]:
            item["authEnv"] = spec["auth_env"]
        if vis:
            item["visibility"] = vis
        if isinstance(spec.get("auth_class"), str) and spec["auth_class"]:
            item["authClass"] = spec["auth_class"]
        if isinstance(spec.get("delivery"), str) and spec["delivery"]:
            item["delivery"] = spec["delivery"]
        if isinstance(spec.get("facade_link"), str) and spec["facade_link"]:
            item["facadeLink"] = spec["facade_link"]
        td = delivery_by_server.get(name)
        if td:
            item["targetDelivery"] = dict(sorted(td.items()))
        item["targets"] = sorted(set(targets_by_server.get(name, [])))
        servers[name] = item

    return {
        "schemaVersion": SCHEMA_VERSION,
        "environment": env,
        "servers": servers,
    }


def _file_needs_write(path: Path, data: bytes) -> bool:
    if path.is_symlink():
        return True
    if path.is_file():
        try:
            if path.read_bytes() == data:
                return False
        except OSError:
            pass
    return True


def _write_temp_bytes(path: Path, data: bytes) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    mode = path.stat().st_mode & 0o777 if (path.exists() and not path.is_symlink()) else 0o644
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


def _out_key(out_root: Path) -> str:
    return hashlib.sha256(str(out_root).encode("utf-8")).hexdigest()[:10]


def _lock_path_for(out_root: Path) -> Path:
    lock_dir = render_mod.state_dir() / "locks"
    lock_dir.mkdir(parents=True, exist_ok=True)
    return lock_dir / f"hub-export-{_out_key(out_root)}.lock"


def _publish_files(planned: list[tuple[str, Path, bytes, int]], env: str, out_root: Path, write: bool) -> tuple[list[dict], list[str]]:
    for _, path, _, _ in planned:
        if path.is_symlink():
            raise HubExportError(
                f"输出路径 {_tilde(path)} 是符号链接，拒绝覆盖以免破坏链接目标。"
                f"修复：先确认并移除该符号链接，再运行 bin/agent-env hub export --write"
            )

    if not write:
        files = [
            {
                "kind": kind,
                "path": _tilde(path),
                "status": "would_write" if _file_needs_write(path, data) else "unchanged",
                "count": count,
            }
            for kind, path, data, count in planned
        ]
        return files, []

    out_root.mkdir(parents=True, exist_ok=True)
    lock_file = _lock_path_for(out_root)
    # Keep the lockfile inode persistent so concurrent callers always serialize on the same file.
    lock_fh = lock_file.open("a+", encoding="utf-8")
    try:
        if fcntl is not None:
            fcntl.flock(lock_fh.fileno(), fcntl.LOCK_EX)

        for _, path, _, _ in planned:
            if path.is_symlink():
                raise HubExportError(
                    f"输出路径 {_tilde(path)} 是符号链接，拒绝覆盖以免破坏链接目标。"
                    f"修复：先确认并移除该符号链接，再运行 bin/agent-env hub export --write"
                )

        changed = [(kind, path, data, count) for kind, path, data, count in planned if _file_needs_write(path, data)]
        if not changed:
            files = [
                {"kind": kind, "path": _tilde(path), "status": "unchanged", "count": count}
                for kind, path, _, count in planned
            ]
            return files, []

        snap_target = f"{env}/hub-{_out_key(out_root)}"
        existing = [path for _, path, _, _ in changed if path.is_file() and not path.is_symlink()]
        snapshots = render_mod.snapshot_files(existing, snap_target) if existing else []

        originals: dict[Path, bytes | None] = {}
        for _, path, _, _ in changed:
            originals[path] = path.read_bytes() if (path.is_file() and not path.is_symlink()) else None

        staged: list[tuple[Path, Path]] = []
        replaced: list[Path] = []
        try:
            for _, path, data, _ in changed:
                staged.append((_write_temp_bytes(path, data), path))
            for tmp, path in staged:
                os.replace(tmp, path)
                replaced.append(path)
        except OSError as exc:
            for tmp, _ in staged:
                tmp.unlink(missing_ok=True)
            rollback_failed: list[str] = []
            for path in reversed(replaced):
                orig = originals.get(path)
                try:
                    if orig is None:
                        path.unlink(missing_ok=True)
                    else:
                        rb_tmp = _write_temp_bytes(path, orig)
                        os.replace(rb_tmp, path)
                except OSError:
                    rollback_failed.append(_tilde(path))
            if rollback_failed:
                if snapshots:
                    fix = (
                        f"修复：先处理权限或磁盘问题，再运行 bin/agent-env rollback --target {snap_target}"
                        f"（快照：{', '.join(_tilde(p) for p in snapshots)}）"
                    )
                else:
                    fix = f"修复：先处理权限或磁盘问题，手动清理残留文件 {', '.join(rollback_failed)} 后重试"
                raise HubExportError(
                    f"写入中枢导出文件失败（{type(exc).__name__}: {exc}），且自动回滚 {', '.join(rollback_failed)} 失败。{fix}"
                ) from exc
            raise HubExportError(
                f"写入中枢导出文件失败（{type(exc).__name__}: {exc}），已恢复原有文件。"
                f"修复：检查输出目录权限后重试 bin/agent-env hub export --write"
            ) from exc

        changed_paths = {path for _, path, _, _ in changed}
        files = [
            {
                "kind": kind,
                "path": _tilde(path),
                "status": "written" if path in changed_paths else "unchanged",
                "count": count,
            }
            for kind, path, _, count in planned
        ]
        return files, [_tilde(p) for p in snapshots]
    finally:
        if fcntl is not None:
            try:
                fcntl.flock(lock_fh.fileno(), fcntl.LOCK_UN)
            except OSError:
                pass
        lock_fh.close()


def export_hub(manifest: dict, env: str, out_dir: Path, write: bool = False) -> dict:
    """Export hosts.json and mcp/servers.json under `out_dir` (dry-run unless write=True)."""
    out_root = Path(os.path.expanduser(str(out_dir))).resolve()
    hosts_payload = build_hosts_registry(manifest, env, out_root=out_root)
    mcp_payload = build_mcp_catalog(manifest, env)

    hosts_path = out_root / "hosts.json"
    mcp_path = out_root / "mcp" / "servers.json"

    hosts_bytes = (json.dumps(hosts_payload, ensure_ascii=False, indent=2) + "\n").encode("utf-8")
    mcp_bytes = (json.dumps(mcp_payload, ensure_ascii=False, indent=2) + "\n").encode("utf-8")

    planned = [
        ("hosts", hosts_path, hosts_bytes, len(hosts_payload["hosts"])),
        ("mcp", mcp_path, mcp_bytes, len(mcp_payload["servers"])),
    ]
    files, snapshots = _publish_files(planned, env, out_root, write)

    result: dict = {
        "schemaVersion": SCHEMA_VERSION,
        "environment": env,
        "write": write,
        "files": files,
    }
    if snapshots:
        result["snapshots"] = snapshots
    return result
