#!/usr/bin/env python3
"""MCP server for Jira story checking/updating with strong safeguards.

This server exposes MCP tools over stdio. It is designed to:
- Inspect current work from git + recent project notes
- Prefill Jira story details and update comments safely
- Apply Jira updates with explicit dry-run support
- Optionally refine suggestions using local AI (Ollama)

Environment variables:
- JIRA_BASE_URL           e.g. https://your-domain.atlassian.net
- JIRA_EMAIL              Jira account email (for basic auth)
- JIRA_API_TOKEN          Jira API token
- JIRA_PROJECT_KEY        optional default project key (e.g. PROJ)
- JIRA_VERIFY_SSL         optional, default true
- LOCAL_AI_ENABLED        true/false — use local Ollama for refinement
- LOCAL_AI_MODEL          e.g. llama3.2:1b

Run:
  python mcp_jira_server.py
"""

from __future__ import annotations

import base64
import json
import os
import re
import subprocess
import sys
import textwrap
import traceback
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import httpx
from dotenv import load_dotenv

load_dotenv(Path(__file__).with_name(".env"))

PROTOCOL_VERSION = "2024-11-05"
SERVER_NAME = "jira-work-assist-mcp"
SERVER_VERSION = "0.1.0"


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _normalize_workspace_path(path: str | None) -> Path:
    if not path:
        return Path.cwd()
    return Path(path).resolve()


def _run_git(workspace: Path, args: list[str], timeout: int = 10) -> str:
    try:
        result = subprocess.run(
            ["git", *args],
            cwd=str(workspace),
            capture_output=True,
            text=True,
            timeout=timeout,
            check=False,
        )
    except Exception as exc:
        return f"[git-error] {exc}"
    if result.returncode != 0:
        return (result.stderr or result.stdout or "").strip() or f"git exited {result.returncode}"
    return (result.stdout or "").strip()


def _read_text_file(path: Path, max_chars: int = 5000) -> str:
    try:
        data = path.read_text(encoding="utf-8", errors="replace")
    except Exception as exc:
        return f"[read-error] {exc}"
    return data[:max_chars].strip()


def _scan_recent_files(workspace: Path, max_files: int = 20) -> list[str]:
    excluded_dirs = {".git", ".venv", "venv", "node_modules", "__pycache__", "dist", "build", "logs"}
    allowed_suffixes = {".py", ".md", ".txt", ".json", ".yaml", ".yml", ".js", ".ts", ".tsx", ".html", ".css"}

    candidates: list[tuple[float, str]] = []
    for root, dirs, files in os.walk(workspace):
        dirs[:] = [d for d in dirs if d not in excluded_dirs]
        for name in files:
            p = Path(root) / name
            if p.suffix.lower() not in allowed_suffixes:
                continue
            try:
                mtime = p.stat().st_mtime
                rel = p.relative_to(workspace).as_posix()
            except Exception:
                continue
            candidates.append((mtime, rel))

    candidates.sort(key=lambda x: x[0], reverse=True)
    return [rel for _, rel in candidates[:max(1, min(100, max_files))]]


def _is_git_workspace(workspace: Path) -> bool:
    return _run_git(workspace, ["rev-parse", "--is-inside-work-tree"]).strip().lower() == "true"


def _extract_recent_context(workspace: Path, include_diff: bool, max_changed_files: int) -> dict[str, Any]:
    git_available = _is_git_workspace(workspace)
    branch = ""
    status = ""
    changed_files: list[str] = []
    diff_preview = ""

    if git_available:
        branch = _run_git(workspace, ["rev-parse", "--abbrev-ref", "HEAD"])
        status = _run_git(workspace, ["status", "--porcelain"])
        changed = _run_git(workspace, ["diff", "--name-only"])
        changed_files = [line.strip() for line in changed.splitlines() if line.strip()][:max_changed_files]

        if include_diff and changed_files:
            diff_preview = _run_git(workspace, ["diff", "--", *changed_files], timeout=15)
            if len(diff_preview) > 12000:
                diff_preview = diff_preview[:12000] + "\n...[truncated]"
    else:
        status = "git repo not detected; using workspace file activity fallback"

    recent_files = _scan_recent_files(workspace, max_files=max_changed_files)

    candidate_notes = ["NEXT_SESSION_PROMPT.md", "HANDOFF.md", "README.md"]
    notes: dict[str, str] = {}
    for rel in candidate_notes:
        p = workspace / rel
        if p.exists() and p.is_file():
            notes[rel] = _read_text_file(p, max_chars=4000)

    return {
        "workspace": str(workspace),
        "captured_at": _utc_now(),
        "analysis_mode": "git" if git_available else "workspace_fallback",
        "branch": branch,
        "status": status,
        "changed_files": changed_files,
        "recent_files": recent_files,
        "diff_preview": diff_preview,
        "notes": notes,
    }


def _bullets_from_changed_files(changed_files: list[str]) -> list[str]:
    bullets: list[str] = []
    for file_path in changed_files:
        lower = file_path.lower()
        if lower.endswith(".py"):
            bullets.append(f"Updated Python logic in {file_path}")
        elif lower.endswith(".md"):
            bullets.append(f"Updated documentation in {file_path}")
        elif lower.endswith(".json"):
            bullets.append(f"Adjusted JSON config/manifest in {file_path}")
        else:
            bullets.append(f"Touched {file_path}")
    return bullets[:12]


def _compose_prefill(topic: str, context: dict[str, Any]) -> dict[str, Any]:
    changed_files = context.get("changed_files", [])
    recent_files = context.get("recent_files", [])
    source_files = changed_files or recent_files
    work_items = _bullets_from_changed_files(source_files)

    title = topic.strip() if topic.strip() else (
        f"Improve {Path(source_files[0]).stem.replace('_', ' ')} workflow" if source_files else
        "Update implementation based on latest progress"
    )

    desc_lines = [
        "Background:",
        "This update is based on recent local work and session notes.",
        "",
        "What changed:",
    ]
    desc_lines.extend([f"- {item}" for item in work_items] or ["- No local code changes detected."])
    desc_lines.extend([
        "",
        "Why:",
        "- Align implementation with current delivery goals.",
        "- Improve reliability and reduce manual effort.",
        "",
        "Validation:",
        "- Local tests/checks executed where relevant.",
        "- Manual verification done for updated flows.",
    ])

    acceptance = [
        "Given the latest changes, when the workflow is executed, then it completes without regressions.",
        "Given required inputs are missing/invalid, when action is attempted, then a clear actionable error is returned.",
    ]

    return {
        "summary": title[:120],
        "description": "\n".join(desc_lines),
        "acceptance_criteria": acceptance,
        "suggested_comment": "\n".join([
            "Work update from local context:",
            *[f"- {w}" for w in work_items],
            "",
            "Next: finalize tests and update ticket status accordingly.",
        ]),
    }


def _local_ai_refine(issue: dict, context: dict, prefill: dict, suggested_comment: str, chat_notes: str, model: str) -> dict:
    """Optionally refine suggestions using local Ollama instance."""
    changed_files = context.get("changed_files", []) or []
    recent_files = context.get("recent_files", []) or []
    active_files = (changed_files or recent_files)[:15]

    prompt = (
        "You are a Jira update writer.\n"
        "Create a practical, specific update based on project context.\n"
        "Return ONLY valid JSON with keys: summary, description, comment.\n"
        f"Issue: {issue.get('key','')} - {issue.get('summary','')}\n"
        f"Status: {issue.get('status','')}\n"
        f"Active files: {active_files}\n"
        f"Current summary: {prefill.get('summary','')}\n"
    )

    try:
        timeout_sec = float(os.getenv("LOCAL_AI_TIMEOUT_SEC", "180"))
        with httpx.Client(timeout=timeout_sec) as client:
            resp = client.post(
                "http://127.0.0.1:11434/api/generate",
                json={"model": model, "prompt": prompt, "stream": False, "format": "json", "options": {"temperature": 0.2}},
            )
            resp.raise_for_status()
            data = resp.json()
        response_text = (data.get("response") or "").strip()
        parsed = json.loads(response_text) if response_text else None
        if parsed and all(k in parsed for k in ("summary", "description", "comment")):
            return {"used": True, "model": model, **{k: str(parsed[k]) for k in ("summary", "description", "comment")}}
    except Exception as exc:
        return {"used": False, "error": str(exc)}
    return {"used": False, "error": "Could not parse AI response"}


# ── Jira Client ──────────────────────────────────────────────────────────────


@dataclass
class JiraConfig:
    base_url: str
    email: str
    api_token: str
    project_key: str
    verify_ssl: bool


class JiraClient:
    def __init__(self, config: JiraConfig):
        self.config = config
        token = base64.b64encode(f"{config.email}:{config.api_token}".encode("utf-8")).decode("ascii")
        self.headers = {
            "Authorization": f"Basic {token}",
            "Accept": "application/json",
            "Content-Type": "application/json",
        }

    @staticmethod
    def from_env(project_key_override: str | None = None) -> "JiraClient":
        base_url = os.getenv("JIRA_BASE_URL", "").strip().rstrip("/")
        email = os.getenv("JIRA_EMAIL", "").strip()
        api_token = os.getenv("JIRA_API_TOKEN", "").strip()
        project_key = (project_key_override or os.getenv("JIRA_PROJECT_KEY", "")).strip()
        verify_ssl = os.getenv("JIRA_VERIFY_SSL", "true").strip().lower() not in {"0", "false", "no"}

        missing = [n for n, v in [("JIRA_BASE_URL", base_url), ("JIRA_EMAIL", email), ("JIRA_API_TOKEN", api_token)] if not v]
        if missing:
            raise ValueError("Missing Jira env vars: " + ", ".join(missing))

        return JiraClient(JiraConfig(base_url=base_url, email=email, api_token=api_token, project_key=project_key, verify_ssl=verify_ssl))

    def _request(self, method: str, path: str, payload: dict | None = None) -> dict:
        url = f"{self.config.base_url}{path}"
        for attempt in range(1, 4):
            try:
                with httpx.Client(timeout=30, verify=self.config.verify_ssl) as client:
                    resp = client.request(method, url, headers=self.headers, json=payload)
            except Exception as exc:
                if attempt == 3:
                    raise RuntimeError(f"Jira request failed: {exc}")
                continue
            if resp.status_code in (429, 500, 502, 503, 504) and attempt < 3:
                continue
            if resp.status_code >= 400:
                raise RuntimeError(f"Jira API error {resp.status_code}: {resp.text[:500]}")
            return resp.json() if resp.text else {}
        raise RuntimeError("Jira request exhausted retries")

    def my_stories(self, max_results: int = 20, jql_extra: str = "", project_key_override: str = "") -> dict:
        base = "assignee = currentUser() AND statusCategory != Done"
        effective_project = project_key_override.strip() or self.config.project_key
        if effective_project:
            base = f"project = {effective_project} AND {base}"
        if jql_extra.strip():
            base = f"{base} AND ({jql_extra.strip()})"

        payload = {"jql": base, "maxResults": max(1, min(100, max_results)), "fields": ["summary", "status", "priority", "issuetype", "updated"]}
        data = self._request("POST", "/rest/api/3/search/jql", payload)
        issues = []
        for item in data.get("issues", []):
            f = item.get("fields", {})
            issues.append({
                "key": item.get("key"),
                "summary": f.get("summary", ""),
                "status": (f.get("status") or {}).get("name", ""),
                "priority": (f.get("priority") or {}).get("name", ""),
            })
        return {"count": len(issues), "issues": issues, "jql": base}

    def get_issue(self, issue_key: str, include_comments: bool = True, max_comments: int = 20) -> dict:
        issue_key = issue_key.strip().upper()
        if not re.match(r"^[A-Z][A-Z0-9]+-\d+$", issue_key):
            raise ValueError("Invalid issue key format. Expected like PROJ-123")
        fields = "summary,description,status,priority,issuetype,updated"
        if include_comments:
            fields += ",comment"
        data = self._request("GET", f"/rest/api/2/issue/{issue_key}?fields={fields}")
        f = data.get("fields", {})

        comments: list[dict] = []
        if include_comments:
            raw = (f.get("comment") or {}).get("comments") or []
            for c in raw[-max_comments:]:
                comments.append({
                    "author": ((c.get("author") or {}).get("displayName") or ""),
                    "created": (c.get("created") or ""),
                    "body": self._jira_text(c.get("body")),
                })

        return {
            "key": data.get("key", issue_key),
            "summary": f.get("summary", ""),
            "status": (f.get("status") or {}).get("name", ""),
            "priority": (f.get("priority") or {}).get("name", ""),
            "comments": comments,
        }

    @staticmethod
    def _jira_text(body: Any) -> str:
        if body is None:
            return ""
        if isinstance(body, str):
            return body
        if isinstance(body, dict):
            parts = [JiraClient._jira_text(body.get(k)) for k in ("text", "content") if k in body]
            return " ".join(p for p in parts if p)
        if isinstance(body, list):
            return " ".join(JiraClient._jira_text(x) for x in body)
        return str(body)

    def apply_update(self, issue_key: str, summary: str = "", description: str = "", comment: str = "", transition_name: str = "", dry_run: bool = True) -> dict:
        """Apply updates to a Jira issue. Dry-run by default for safety."""
        issue_key = issue_key.strip().upper()
        actions: list[dict] = []

        update_fields: dict = {}
        if summary.strip():
            update_fields["summary"] = summary.strip()[:255]
        if description.strip():
            update_fields["description"] = description
        if update_fields:
            actions.append({"type": "update_fields", "payload": {"fields": update_fields}})
        if comment.strip():
            actions.append({"type": "add_comment", "payload": {"body": comment}})
        if transition_name.strip():
            transitions = self._request("GET", f"/rest/api/2/issue/{issue_key}/transitions")
            tid = next((t["id"] for t in transitions.get("transitions", []) if t.get("name", "").lower() == transition_name.lower()), None)
            if not tid:
                available = [t.get("name") for t in transitions.get("transitions", [])]
                raise ValueError(f"Transition '{transition_name}' not found. Available: {available}")
            actions.append({"type": "transition", "payload": {"transition": {"id": tid}}})

        if dry_run:
            return {"dry_run": True, "issue_key": issue_key, "actions": actions, "message": "No Jira write API was called."}

        for action in actions:
            if action["type"] == "update_fields":
                self._request("PUT", f"/rest/api/2/issue/{issue_key}", action["payload"])
            elif action["type"] == "add_comment":
                self._request("POST", f"/rest/api/2/issue/{issue_key}/comment", action["payload"])
            elif action["type"] == "transition":
                self._request("POST", f"/rest/api/2/issue/{issue_key}/transitions", action["payload"])

        return {"dry_run": False, "issue_key": issue_key, "actions_executed": [a["type"] for a in actions]}


# ── MCP Tool Definitions ─────────────────────────────────────────────────────

TOOLS = [
    {
        "name": "analyze_recent_context",
        "description": "Analyze current local work using git changes and recent project files.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "workspace_path": {"type": "string"},
                "include_diff": {"type": "boolean", "default": True},
                "max_changed_files": {"type": "integer", "default": 20},
            },
        },
    },
    {
        "name": "jira_my_stories",
        "description": "List my active Jira stories/tasks.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "max_results": {"type": "integer", "default": 20},
                "jql_extra": {"type": "string", "default": ""},
                "project_key": {"type": "string", "default": ""},
            },
        },
    },
    {
        "name": "jira_get_story",
        "description": "Fetch a Jira story/task details by issue key.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "issue_key": {"type": "string"},
                "include_comments": {"type": "boolean", "default": True},
                "max_comments": {"type": "integer", "default": 20},
            },
            "required": ["issue_key"],
        },
    },
    {
        "name": "jira_prefill_from_recent_work",
        "description": "Generate prefilled story details from recent git/workspace activity.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "topic": {"type": "string", "default": ""},
                "workspace_path": {"type": "string"},
                "include_diff": {"type": "boolean", "default": False},
            },
        },
    },
    {
        "name": "jira_apply_update",
        "description": "Update Jira issue fields/comment/transition. Defaults to dry-run for safety.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "issue_key": {"type": "string"},
                "summary": {"type": "string", "default": ""},
                "description": {"type": "string", "default": ""},
                "comment": {"type": "string", "default": ""},
                "transition_name": {"type": "string", "default": ""},
                "dry_run": {"type": "boolean", "default": True},
            },
            "required": ["issue_key"],
        },
    },
]


# ── MCP Server (stdio JSON-RPC) ─────────────────────────────────────────────

class McpServer:
    def __init__(self) -> None:
        self.initialized = False

    def _ok(self, req_id: Any, result: dict) -> dict:
        return {"jsonrpc": "2.0", "id": req_id, "result": result}

    def _err(self, req_id: Any, code: int, message: str) -> dict:
        return {"jsonrpc": "2.0", "id": req_id, "error": {"code": code, "message": message}}

    def _tool_result(self, payload: dict, is_error: bool = False) -> dict:
        return {"content": [{"type": "text", "text": json.dumps(payload, indent=2)}], "isError": is_error}

    def _handle_tool_call(self, name: str, arguments: dict) -> dict:
        if name == "analyze_recent_context":
            workspace = _normalize_workspace_path(arguments.get("workspace_path"))
            context = _extract_recent_context(workspace, bool(arguments.get("include_diff", True)), int(arguments.get("max_changed_files", 20)))
            return self._tool_result(context)

        elif name == "jira_my_stories":
            client = JiraClient.from_env(arguments.get("project_key"))
            result = client.my_stories(max_results=int(arguments.get("max_results", 20)), jql_extra=arguments.get("jql_extra", ""))
            return self._tool_result(result)

        elif name == "jira_get_story":
            client = JiraClient.from_env()
            result = client.get_issue(arguments["issue_key"], bool(arguments.get("include_comments", True)), int(arguments.get("max_comments", 20)))
            return self._tool_result(result)

        elif name == "jira_prefill_from_recent_work":
            workspace = _normalize_workspace_path(arguments.get("workspace_path"))
            context = _extract_recent_context(workspace, bool(arguments.get("include_diff", False)), 20)
            prefill = _compose_prefill(arguments.get("topic", ""), context)
            return self._tool_result(prefill)

        elif name == "jira_apply_update":
            client = JiraClient.from_env()
            result = client.apply_update(
                issue_key=arguments["issue_key"],
                summary=arguments.get("summary", ""),
                description=arguments.get("description", ""),
                comment=arguments.get("comment", ""),
                transition_name=arguments.get("transition_name", ""),
                dry_run=bool(arguments.get("dry_run", True)),
            )
            return self._tool_result(result)

        return self._tool_result({"error": f"Unknown tool: {name}"}, is_error=True)

    def handle_message(self, msg: dict) -> dict | None:
        req_id = msg.get("id")
        method = msg.get("method", "")

        if method == "initialize":
            self.initialized = True
            return self._ok(req_id, {
                "protocolVersion": PROTOCOL_VERSION,
                "capabilities": {"tools": {"listChanged": False}},
                "serverInfo": {"name": SERVER_NAME, "version": SERVER_VERSION},
            })
        elif method == "notifications/initialized":
            return None
        elif method == "tools/list":
            return self._ok(req_id, {"tools": TOOLS})
        elif method == "tools/call":
            params = msg.get("params", {})
            name = params.get("name", "")
            arguments = params.get("arguments", {})
            try:
                result = self._handle_tool_call(name, arguments)
                return self._ok(req_id, result)
            except Exception as exc:
                return self._ok(req_id, self._tool_result({"error": str(exc)}, is_error=True))
        else:
            return self._err(req_id, -32601, f"Method not found: {method}")

    def run(self) -> None:
        """Main loop: read JSON-RPC messages from stdin, write responses to stdout."""
        server = self
        for line in sys.stdin:
            line = line.strip()
            if not line:
                continue
            try:
                msg = json.loads(line)
            except json.JSONDecodeError:
                continue
            response = server.handle_message(msg)
            if response is not None:
                sys.stdout.write(json.dumps(response) + "\n")
                sys.stdout.flush()


if __name__ == "__main__":
    McpServer().run()
