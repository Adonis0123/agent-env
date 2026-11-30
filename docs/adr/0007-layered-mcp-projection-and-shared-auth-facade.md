---
status: proposed
supersedes: ADR-0004 (upon approval)
---

# Layered MCP projection and selective Shared Auth Facade instead of an all-in-one gateway

Crossing ten declared MCP servers across eight hosts and twenty-plus multi-account instances triggered [ADR-0004](0004-translate-formats-not-gateway.md)'s revisit threshold, while format-only external tools (`add-mcp`) still omit hosts and risk overwriting host-specific extensions or local disables. We still reject an all-in-one MCP gateway (1mcp, MetaMCP, ToolHive), because desktop-only tools, catalog-locked OAuth servers (such as Figma), and context-heavy tool lists would all share one failure domain. Instead, we split MCP sharing along two independent axes: declarative **MCP Projection** owned by `agent-env` (with per-family multi-account alignment owned by `sideby`, and read-only observation kept in `skills-manager`), and authentication handled strictly by **Auth Class** inside a hard **Credential Boundary**—unauthenticated and stateless servers project directly, static secrets stay as variable references resolved from one local source at runtime, catalog-locked OAuth stays native per supported host, and only approved delegated OAuth servers (piloting one production service first) may share a single local **Shared Auth Facade** alongside existing exclusive-process local facades.

## Considered Options

- **Keep ADR-0004 unchanged (external format translators + native OAuth everywhere)**: leaves Antigravity and WorkBuddy unmanaged, fails to preserve host extensions (`pi.exposure`, `codex.startup_timeout_sec`) or local disables, and forces repeated OAuth logins across hosts and multi-account instances even for open/internal OAuth servers.
- **All-in-one local MCP gateway (`1mcp`, `MetaMCP`, `ToolHive`, `mcp-hub`)**: creates a single point of failure for all hosts, cannot legally proxy catalog-locked OAuth servers like Figma, and risks tool-schema context bloat or conflicts with host-native tool search.
- **Move MCP write ownership into `skills-manager`**: violates `hosts.json` v1 read-only observation semantics and splits manifest authority from `agent-env`.

## Consequences

- `agent-env` becomes the sole writer for host-level managed MCP fields across all targets via an idempotent field-level merger that never deletes unmanaged entries, preserves host extensions and local disables, and requires explicit opt-in before switching Grok from runtime compat imports (`[compat.claude].mcps = false`, `[compat.cursor].mcps = false`) to direct projection.
- `sideby` aligns multi-account MCP configs per family using the verified primary host projection as source (entry-level merge for Claude CLI/Desktop physical configs, Grok `noSymlink` files, and confirmed Codex subscription physical files; preserving existing Codex/Cursor symlinks and API-account independence; excluding Antigravity's shared config) and never reads or copies OAuth tokens.
- `~/.agents/mcp/servers.json` evolves additively within `schemaVersion: 1` (optional `authClass`, per-target `delivery`, declarative managed intent) so read-only consumers keep working without lockstep upgrades.
- Target architecture snapshot for agents: `docs/architecture/2026-11-30-mcp-multi-host-sharing.md` (in the hub repo); full grill record: `docs/grill/2026-11-30-mcp-multi-host-sharing.md`.
