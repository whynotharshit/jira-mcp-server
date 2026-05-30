# Jira Work Assist — MCP Server

> **AI-powered Jira story management** via Model Context Protocol | Dry-run safety | Local AI refinement (Ollama) | Zero manual copy-paste

An MCP (Model Context Protocol) server that bridges your local development context (git changes, project files) with Jira — letting AI coding assistants read your work and write structured Jira updates automatically.

---

## 🎯 Problem Statement

**The daily standup problem:**
- Developers spend 10-15 min/day manually writing Jira updates
- Story descriptions drift from actual implementation
- "What did I work on?" requires context-switching to recall
- Updates are vague ("worked on backend") instead of specific

**What this solves:**
- Automatically extracts context from git diff + workspace files
- Generates specific, structured Jira updates with file references
- Dry-run mode shows exactly what will be written before applying
- Optional local AI (Ollama) refines suggestions without sending code to cloud

---

## 🏗️ Architecture

```
┌────────────────────────────────────────────────────────────────────┐
│                     AI Coding Assistant                             │
│              (VS Code Copilot, Cursor, Cline, etc.)               │
└──────────────────────────┬─────────────────────────────────────────┘
                           │ MCP Protocol (stdio, JSON-RPC)
                           ▼
┌────────────────────────────────────────────────────────────────────┐
│                   jira-work-assist-mcp                              │
│                                                                    │
│  ┌──────────────────┐  ┌─────────────────┐  ┌──────────────────┐ │
│  │ Context Analyzer │  │  Jira Client    │  │ Local AI (opt)   │ │
│  │                  │  │                  │  │                  │ │
│  │ • git diff       │  │ • REST API v2/3 │  │ • Ollama         │ │
│  │ • git status     │  │ • Basic Auth    │  │ • llama3.2:1b    │ │
│  │ • recent files   │  │ • Retry logic   │  │ • JSON output    │ │
│  │ • project notes  │  │ • JQL search    │  │ • 180s timeout   │ │
│  └──────────────────┘  └─────────────────┘  └──────────────────┘ │
└────────────────────────────────────────────────────────────────────┘
                           │                          │
                           ▼                          ▼
                    Jira Cloud API              Local Ollama
                   (Atlassian REST)          (127.0.0.1:11434)
```

---

## 🛡️ Safety-First Design

This server handles **write operations to production Jira** — safety is paramount:

| Safeguard | Implementation |
|-----------|---------------|
| **Dry-run by default** | `jira_apply_update` defaults to `dry_run: true` — shows planned changes without writing |
| **Issue key validation** | Regex validates format (`PROJ-123`) before any API call |
| **Retry with backoff** | 3 attempts on transient errors (429, 5xx) — no data loss |
| **Bounded payloads** | Summaries capped at 255 chars, diffs truncated at 12KB |
| **No destructive ops** | Cannot delete issues or remove comments — only add/update |
| **SSL verification** | Enabled by default, configurable for corporate proxies |

---

## 🔧 MCP Tools Exposed

| Tool | Purpose | Reads/Writes |
|------|---------|-------------|
| `analyze_recent_context` | Scan git diff + workspace files for work context | Read-only (local) |
| `jira_my_stories` | List active stories assigned to you via JQL | Read-only (Jira) |
| `jira_get_story` | Get issue details + comments by key | Read-only (Jira) |
| `jira_prefill_from_recent_work` | Generate structured update from local context | Read-only (local) |
| `jira_apply_update` | Write summary/description/comment to Jira (**dry-run default**) | Write (Jira) |

---

## 📊 Impact

| Metric | Before | After |
|--------|--------|-------|
| Time spent on Jira updates | 10-15 min/day | 1-2 min (review & apply) |
| Update specificity | "Worked on backend" | "Updated rag_engine.py — added hybrid search fallback" |
| Story-code alignment | Manual tracking | Auto-linked from git diff |
| Context loss between sessions | High | Low — workspace notes auto-incorporated |

---

## 📁 File Structure

```
jira-mcp-server/
├── mcp_jira_server.py     # Complete MCP server (single file, no framework)
│                          # 
│                          # Sections:
│                          # - Git/workspace context extraction
│                          # - Story prefill composition (deterministic)
│                          # - Local AI refinement (optional Ollama)
│                          # - JiraClient: REST API with retry logic
│                          # - MCP stdio protocol handler
│                          # - Tool definitions (JSON Schema)
│
├── .env.example           # Required configuration (Jira URL, email, token)
├── .gitignore
├── requirements.txt       # Minimal: httpx + python-dotenv
└── README.md
```

### Why Single-File?

MCP servers benefit from being **self-contained**:
- Easy to vendor into any project
- No framework lock-in (raw JSON-RPC over stdio)
- Simple to debug — one stack trace, one file
- VS Code / Cursor just points to the Python file

---

## 🚀 Setup

### 1. Install

```bash
git clone https://github.com/whynotharshit/jira-mcp-server.git
cd jira-mcp-server
pip install -r requirements.txt
cp .env.example .env
# Edit .env with your Jira credentials
```

### 2. Get Jira API Token

1. Go to https://id.atlassian.com/manage-profile/security/api-tokens
2. Create token → copy it
3. Paste in `.env` as `JIRA_API_TOKEN`

### 3. Configure in VS Code (Copilot/Cursor)

```json
// .vscode/mcp.json
{
  "servers": {
    "jira-work-assist": {
      "command": "python",
      "args": ["path/to/mcp_jira_server.py"],
      "env": {}
    }
  }
}
```

### 4. Use It

Ask your AI assistant:
- "Check my Jira stories and update SD-142 with today's progress"
- "Prefill a story update from my recent git changes"
- "Show me what would be written to PROJ-89 (dry run)"

---

## 💡 Technical Decisions

### MCP Protocol (2024-11-05)
Chose the Model Context Protocol standard because it works across all major AI assistants (Copilot, Cursor, Claude Desktop, Cline) — write once, use everywhere.

### Deterministic + AI Hybrid
Default mode uses pure deterministic logic (git diff → bullet points). When Ollama is available, it refines suggestions with actual language understanding — but the system works perfectly without it.

### No Dependencies on AI SDKs
The Jira client is pure `httpx`. Local AI calls are raw HTTP to Ollama. No `langchain`, no `openai` SDK — just clean HTTP.

---

## 🔗 Related Projects

- [enterprise-rag-chatbot](https://github.com/whynotharshit/enterprise-rag-chatbot) — Production RAG system with hybrid search
- [power-platform-mcp](https://github.com/whynotharshit/power-platform-mcp) — MCP server for Power Automate + Copilot Studio

---

## 📄 License

MIT
