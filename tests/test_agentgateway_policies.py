"""Tests for AgentGateway per-agent JWT CEL policies across Compose, Helm, and standalone configs."""

from __future__ import annotations

import pathlib
import re
from typing import Any

import pytest
import yaml

REPO_ROOT = pathlib.Path(__file__).resolve().parents[1]
COMPOSE_CFG = REPO_ROOT / "deploy" / "compose" / "agentgateway.local.yaml"
STANDALONE_CFG = REPO_ROOT / "deploy" / "agentgateway" / "config.yaml"
HELM_TMPL = REPO_ROOT / "deploy" / "helm" / "glassreef-stack" / "templates" / "agentgateway.yaml"


# ---------------------------------------------------------------------------
# Minimal, strict recursive-descent CEL evaluator for AgentGateway rules
# Supports: ||, &&, !, ==, !=, in [...], has(a.b), a.b.startsWith("..."), (...)
# ---------------------------------------------------------------------------
_TOKEN_RE = re.compile(
    r"""
    \s*(?:
        (?P<STR>"(?:\\.|[^"\\])*") |
        (?P<OP>&&|\|\||==|!=) |
        (?P<PUNCT>[()\[\],.!]) |
        (?P<IDENT>[A-Za-z_][A-Za-z0-9_]*)
    )
    """,
    re.VERBOSE,
)


def _tokenize_cel(expr: str) -> list[tuple[str, str]]:
    tokens: list[tuple[str, str]] = []
    pos = 0
    while pos < len(expr):
        m = _TOKEN_RE.match(expr, pos)
        if not m:
            raise ValueError(f"Unexpected CEL syntax at offset {pos}: {expr[pos:]!r}")
        pos = m.end()
        kind = m.lastgroup
        assert kind is not None
        tokens.append((kind, m.group(kind)))
    return tokens


class _CelParser:
    def __init__(self, expr: str, env: dict[str, Any]) -> None:
        self.tokens = _tokenize_cel(expr)
        self.pos = 0
        self.env = env

    def _peek(self) -> tuple[str, str] | None:
        return self.tokens[self.pos] if self.pos < len(self.tokens) else None

    def _consume(self, expected_val: str | None = None) -> tuple[str, str]:
        tok = self._peek()
        if tok is None:
            raise ValueError("Unexpected end of CEL expression")
        if expected_val is not None and tok[1] != expected_val:
            raise ValueError(f"Expected {expected_val!r}, got {tok!r}")
        self.pos += 1
        return tok

    def parse(self) -> Any:
        val = self._parse_or()
        if self._peek() is not None:
            raise ValueError(f"Trailing CEL tokens: {self.tokens[self.pos:]!r}")
        return val

    def _parse_or(self) -> Any:
        left = self._parse_and()
        while self._peek() == ("OP", "||"):
            self._consume("||")
            right = self._parse_and()
            left = bool(left) or bool(right)
        return left

    def _parse_and(self) -> Any:
        left = self._parse_not()
        while self._peek() == ("OP", "&&"):
            self._consume("&&")
            right = self._parse_not()
            left = bool(left) and bool(right)
        return left

    def _parse_not(self) -> Any:
        if self._peek() == ("PUNCT", "!"):
            self._consume("!")
            return not bool(self._parse_not())
        return self._parse_cmp()

    def _parse_cmp(self) -> Any:
        left = self._parse_primary()
        tok = self._peek()
        if tok in (("OP", "=="), ("OP", "!=")):
            _, op = self._consume()
            right = self._parse_primary()
            return (left == right) if op == "==" else (left != right)
        if tok == ("IDENT", "in"):
            self._consume("in")
            right = self._parse_primary()
            return left in right if right is not None else False
        return left

    def _resolve_path(self, parts: list[str]) -> tuple[bool, Any]:
        cur: Any = self.env
        for p in parts:
            if isinstance(cur, dict) and p in cur:
                cur = cur[p]
            else:
                return False, None
        return True, cur

    def _parse_primary(self) -> Any:
        tok = self._peek()
        if tok is None:
            raise ValueError("Unexpected EOF in CEL primary")

        if tok == ("PUNCT", "("):
            self._consume("(")
            val = self._parse_or()
            self._consume(")")
            return val

        if tok == ("PUNCT", "["):
            self._consume("[")
            items: list[Any] = []
            while self._peek() != ("PUNCT", "]"):
                items.append(self._parse_or())
                if self._peek() == ("PUNCT", ","):
                    self._consume(",")
            self._consume("]")
            return items

        if tok[0] == "STR":
            _, raw = self._consume()
            return raw[1:-1]

        if tok == ("IDENT", "has"):
            self._consume("has")
            self._consume("(")
            parts = [self._consume()[1]]
            while self._peek() == ("PUNCT", "."):
                self._consume(".")
                parts.append(self._consume()[1])
            self._consume(")")
            exists, _ = self._resolve_path(parts)
            return exists

        if tok[0] == "IDENT":
            parts = [self._consume()[1]]
            while self._peek() == ("PUNCT", "."):
                self._consume(".")
                parts.append(self._consume()[1])
            if self._peek() == ("PUNCT", "("):
                # Method call, e.g. mcp.tool.name.startsWith("list_")
                method = parts.pop()
                self._consume("(")
                args: list[Any] = []
                while self._peek() != ("PUNCT", ")"):
                    args.append(self._parse_or())
                    if self._peek() == ("PUNCT", ","):
                        self._consume(",")
                self._consume(")")
                exists, target = self._resolve_path(parts)
                if not exists or target is None:
                    return False
                if method == "startsWith":
                    return isinstance(target, str) and target.startswith(args[0])
                raise ValueError(f"Unsupported CEL method: {method}")
            exists, val = self._resolve_path(parts)
            return val if exists else None

        raise ValueError(f"Unexpected CEL token: {tok!r}")


def _eval_cel(rule: str, env: dict[str, Any]) -> bool:
    return bool(_CelParser(rule, env).parse())


def _eval_allow_rules(rules: list[str], env: dict[str, Any]) -> bool:
    """AgentGateway allowlist semantics: allowed iff at least one rule matches."""
    return any(_eval_cel(r, env) for r in rules)


def _extract_routes(cfg: dict[str, Any], port: int = 8080) -> dict[str, dict[str, Any]]:
    routes: dict[str, dict[str, Any]] = {}
    for bind in cfg.get("binds", []):
        if bind.get("port") != port:
            continue
        for listener in bind.get("listeners", []):
            for route in listener.get("routes", []):
                routes[route["name"]] = route
    return routes


def _load_helm_agentgateway_config() -> dict[str, Any]:
    """Extract the embedded AgentGateway YAML from the Helm ConfigMap template."""
    raw = HELM_TMPL.read_text(encoding="utf-8")
    # Strip the Helm outer if/endif and replace {{ ... }} template expressions with placeholders
    lines = raw.splitlines()
    # Find the ConfigMap config.yaml block up to the first '---'
    start = next(i for i, line in enumerate(lines) if line.strip() == "config.yaml: |") + 1
    end = next(i for i in range(start, len(lines)) if line_is_sep(lines[i]))
    block = "\n".join(line[4:] if line.startswith("    ") else line for line in lines[start:end])
    sanitized = re.sub(r"\{\{[^}]+\}\}", "http://placeholder", block)
    return yaml.safe_load(sanitized)


def line_is_sep(line: str) -> bool:
    return line.strip() == "---"


# ---------------------------------------------------------------------------
# Parity tests across Compose, Helm, and standalone AgentGateway configs
# ---------------------------------------------------------------------------
def test_agentgateway_policy_parity_across_all_deploy_targets():
    compose_routes = _extract_routes(yaml.safe_load(COMPOSE_CFG.read_text(encoding="utf-8")))
    standalone_routes = _extract_routes(yaml.safe_load(STANDALONE_CFG.read_text(encoding="utf-8")))
    helm_routes = _extract_routes(_load_helm_agentgateway_config())

    for route_name in ("reef-federation", "reef-a2a-mesh", "reef-llm-gemini"):
        c_rules = compose_routes[route_name]["policies"]["authorization"]["rules"]
        s_rules = standalone_routes[route_name]["policies"]["authorization"]["rules"]
        h_rules = helm_routes[route_name]["policies"]["authorization"]["rules"]
        assert c_rules == s_rules, f"Compose vs standalone drift on {route_name}"
        assert c_rules == h_rules, f"Compose vs Helm drift on {route_name}"

    c_mcp = compose_routes["reef-unified-mcp"]["policies"]["mcpAuthorization"]["rules"]
    s_mcp = standalone_routes["reef-unified-mcp"]["policies"]["mcpAuthorization"]["rules"]
    h_mcp = helm_routes["reef-unified-mcp"]["policies"]["mcpAuthorization"]["rules"]
    assert c_mcp == s_mcp, "Compose vs standalone drift on mcpAuthorization"
    assert c_mcp == h_mcp, "Compose vs Helm drift on mcpAuthorization"

    # Outbound dynamic Remote MCP egress proxy (port 8086) parity across Compose, Helm, and standalone
    c_egress = _extract_routes(yaml.safe_load(COMPOSE_CFG.read_text(encoding="utf-8")), port=8086)["reef-outbound-remote-mcp"]
    s_egress = _extract_routes(yaml.safe_load(STANDALONE_CFG.read_text(encoding="utf-8")), port=8086)["reef-outbound-remote-mcp"]
    h_egress = _extract_routes(_load_helm_agentgateway_config(), port=8086)["reef-outbound-remote-mcp"]
    assert c_egress == s_egress, "Compose vs standalone drift on port 8086 outbound MCP egress"
    assert c_egress == h_egress, "Compose vs Helm drift on port 8086 outbound MCP egress"
    assert c_egress["backends"] == [{"dynamic": {}, "policies": {"backendTLS": {}}}]
    assert set(c_egress["policies"]["requestHeaderModifier"]["remove"]) == {
        "x-glassreef-egress-target",
        "x-glassreef-tenant-id",
        "x-glassreef-mcp-server",
    }


# ---------------------------------------------------------------------------
# Principal fixtures
# ---------------------------------------------------------------------------
HUMAN_ADMIN = {
    "sub": "user-admin-1",
    "tenant_id": "reef-default",
    "realm_access": {"roles": ["owner", "admin", "reef-admin"]},
}
HUMAN_MEMBER = {
    "sub": "user-member-1",
    "tenant_id": "reef-default",
    "realm_access": {"roles": ["member"]},
}
AGENT_COS_MISCONFIGURED_ADMIN = {
    "sub": "service-account-agent-chief-of-staff",
    "azp": "agent-chief-of-staff",
    "actor_type": "agent",
    "agent_profile": "chief_of_staff",
    "tenant_id": "reef-default",
    # Even if Keycloak accidentally assigns admin roles to an agent service account,
    # AgentGateway CEL rules must deterministically deny human-admin-only access.
    "realm_access": {"roles": ["owner", "admin", "reef-admin", "uma_authorization", "agent"]},
}
AGENT_ARCHITECT = {
    "sub": "service-account-agent-architect",
    "azp": "agent-architect",
    "actor_type": "agent",
    "agent_profile": "architect",
    "tenant_id": "reef-default",
    "realm_access": {"roles": ["agent"]},
}
AGENT_RESEARCH = {
    "sub": "service-account-agent-research",
    "azp": "agent-research",
    "actor_type": "agent",
    "agent_profile": "research",
    "tenant_id": "reef-default",
    "realm_access": {"roles": ["agent"]},
}
AGENT_UNKNOWN = {
    "sub": "service-account-agent-rogue",
    "azp": "agent-rogue",
    "actor_type": "agent",
    "agent_profile": "rogue",
    "tenant_id": "reef-default",
    "realm_access": {"roles": ["agent"]},
}
AGENT_MISSING_PROFILE = {
    "sub": "service-account-agent-unnamed",
    "actor_type": "agent",
    "tenant_id": "reef-default",
}
NO_TENANT = {
    "sub": "user-no-tenant",
    "realm_access": {"roles": ["owner"]},
}


@pytest.mark.parametrize(
    ("route_name", "jwt_claims", "expected"),
    [
        # Federation management: strictly human-only
        ("reef-federation", HUMAN_ADMIN, True),
        ("reef-federation", HUMAN_MEMBER, True),
        ("reef-federation", AGENT_COS_MISCONFIGURED_ADMIN, False),
        ("reef-federation", AGENT_ARCHITECT, False),
        ("reef-federation", AGENT_RESEARCH, False),
        ("reef-federation", AGENT_UNKNOWN, False),
        ("reef-federation", NO_TENANT, False),
        # A2A mesh: humans + chief_of_staff & architect only (research & unknown denied)
        ("reef-a2a-mesh", HUMAN_ADMIN, True),
        ("reef-a2a-mesh", HUMAN_MEMBER, True),
        ("reef-a2a-mesh", AGENT_COS_MISCONFIGURED_ADMIN, True),
        ("reef-a2a-mesh", AGENT_ARCHITECT, True),
        ("reef-a2a-mesh", AGENT_RESEARCH, False),
        ("reef-a2a-mesh", AGENT_UNKNOWN, False),
        ("reef-a2a-mesh", AGENT_MISSING_PROFILE, False),
        ("reef-a2a-mesh", NO_TENANT, False),
        # LLM proxy (/v1): humans + registered agent profiles only
        ("reef-llm-gemini", HUMAN_ADMIN, True),
        ("reef-llm-gemini", AGENT_COS_MISCONFIGURED_ADMIN, True),
        ("reef-llm-gemini", AGENT_ARCHITECT, True),
        ("reef-llm-gemini", AGENT_RESEARCH, True),
        ("reef-llm-gemini", AGENT_UNKNOWN, False),
        ("reef-llm-gemini", AGENT_MISSING_PROFILE, False),
        ("reef-llm-gemini", NO_TENANT, False),
    ],
)
def test_http_and_a2a_per_agent_cel_authorization(route_name: str, jwt_claims: dict[str, Any], expected: bool):
    routes = _extract_routes(yaml.safe_load(COMPOSE_CFG.read_text(encoding="utf-8")))
    rules = routes[route_name]["policies"]["authorization"]["rules"]
    assert _eval_allow_rules(rules, {"jwt": jwt_claims}) is expected


@pytest.mark.parametrize(
    ("jwt_claims", "target", "tool_name", "expected"),
    [
        # Human admin: full access including cron/profiles mutations and sandbox exec
        (HUMAN_ADMIN, "kanban", "submit_qa_verdict", True),
        (HUMAN_ADMIN, "ops", "run_ephemeral_sandbox_job", True),
        (HUMAN_ADMIN, "cron", "create_cron_job", True),
        (HUMAN_ADMIN, "profiles", "update_profile", True),
        # Human member: operational + read-only cron/profiles, denied admin mutations
        (HUMAN_MEMBER, "kanban", "move_card", True),
        (HUMAN_MEMBER, "cron", "list_cron_routines", True),
        (HUMAN_MEMBER, "cron", "create_cron_job", False),
        (HUMAN_MEMBER, "profiles", "list_profiles_mcp", True),
        (HUMAN_MEMBER, "profiles", "update_profile", False),
        # Chief of Staff agent (even with misconfigured admin roles):
        # Allowed orchestrator tools
        (AGENT_COS_MISCONFIGURED_ADMIN, "kanban", "list_cards", True),
        (AGENT_COS_MISCONFIGURED_ADMIN, "kanban", "create_card", True),
        (AGENT_COS_MISCONFIGURED_ADMIN, "kanban", "move_card", True),
        (AGENT_COS_MISCONFIGURED_ADMIN, "kanban", "comment_card", True),
        (AGENT_COS_MISCONFIGURED_ADMIN, "ops", "request_human_approval", True),
        (AGENT_COS_MISCONFIGURED_ADMIN, "ops", "send_team_update", True),
        (AGENT_COS_MISCONFIGURED_ADMIN, "ops", "memory_save", True),
        (AGENT_COS_MISCONFIGURED_ADMIN, "skills", "load_skill_runbook", True),
        (AGENT_COS_MISCONFIGURED_ADMIN, "cron", "list_cron_routines", True),
        (AGENT_COS_MISCONFIGURED_ADMIN, "profiles", "list_profiles_mcp", True),
        # Denied: QA/build lane tools, sandbox exec, and human-admin cron/profile mutations
        (AGENT_COS_MISCONFIGURED_ADMIN, "kanban", "submit_evidence", False),
        (AGENT_COS_MISCONFIGURED_ADMIN, "kanban", "submit_qa_verdict", False),
        (AGENT_COS_MISCONFIGURED_ADMIN, "ops", "run_ephemeral_sandbox_job", False),
        (AGENT_COS_MISCONFIGURED_ADMIN, "ops", "verify_card_in_sandbox", False),
        (AGENT_COS_MISCONFIGURED_ADMIN, "cron", "create_cron_job", False),
        (AGENT_COS_MISCONFIGURED_ADMIN, "profiles", "update_profile", False),
        # System Architect agent: spec-only lane
        (AGENT_ARCHITECT, "kanban", "list_cards", True),
        (AGENT_ARCHITECT, "kanban", "create_card", True),
        (AGENT_ARCHITECT, "kanban", "comment_card", True),
        (AGENT_ARCHITECT, "ops", "request_human_approval", True),
        (AGENT_ARCHITECT, "ops", "memory_search", True),
        (AGENT_ARCHITECT, "skills", "list_skills_registry", True),
        (AGENT_ARCHITECT, "kanban", "move_card", False),
        (AGENT_ARCHITECT, "kanban", "submit_evidence", False),
        (AGENT_ARCHITECT, "kanban", "submit_qa_verdict", False),
        (AGENT_ARCHITECT, "ops", "send_team_update", False),
        (AGENT_ARCHITECT, "ops", "run_ephemeral_sandbox_job", False),
        (AGENT_ARCHITECT, "cron", "create_cron_job", False),
        # R&D Scout (research) agent: proposal-only lane
        (AGENT_RESEARCH, "kanban", "list_cards", True),
        (AGENT_RESEARCH, "kanban", "create_card", True),
        (AGENT_RESEARCH, "kanban", "comment_card", True),
        (AGENT_RESEARCH, "ops", "memory_search", True),
        (AGENT_RESEARCH, "ops", "memory_save", True),
        (AGENT_RESEARCH, "skills", "load_skill_runbook", True),
        (AGENT_RESEARCH, "cron", "list_cron_routines", True),
        (AGENT_RESEARCH, "kanban", "move_card", False),
        (AGENT_RESEARCH, "kanban", "submit_evidence", False),
        (AGENT_RESEARCH, "kanban", "submit_qa_verdict", False),
        (AGENT_RESEARCH, "ops", "request_human_approval", False),
        (AGENT_RESEARCH, "ops", "send_team_update", False),
        (AGENT_RESEARCH, "ops", "run_ephemeral_sandbox_job", False),
        (AGENT_RESEARCH, "ops", "verify_card_in_sandbox", False),
        # Unknown / unnamed agent & missing tenant: fail-closed everywhere
        (AGENT_UNKNOWN, "kanban", "list_cards", False),
        (AGENT_UNKNOWN, "skills", "list_skills_registry", False),
        (AGENT_MISSING_PROFILE, "kanban", "list_cards", False),
        (NO_TENANT, "kanban", "list_cards", False),
    ],
)
def test_mcp_per_agent_cel_authorization(
    jwt_claims: dict[str, Any], target: str, tool_name: str, expected: bool
):
    routes = _extract_routes(yaml.safe_load(COMPOSE_CFG.read_text(encoding="utf-8")))
    rules = routes["reef-unified-mcp"]["policies"]["mcpAuthorization"]["rules"]
    env = {"jwt": jwt_claims, "mcp": {"tool": {"target": target, "name": tool_name}}}
    assert _eval_allow_rules(rules, env) is expected
