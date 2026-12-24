# Contributing to Kagura Memory Cloud

Thank you for your interest in contributing! This guide will help you get started.

## Development Setup

### Prerequisites

- Docker & Docker Compose
- Python 3.11+
- Node.js 24+
- Git

### Quick Start

```bash
# 1. Clone the repository
git clone https://github.com/kagura-ai/memory-cloud.git
cd memory-cloud

# 2. Copy environment config
cp .env.example .env.local

# 3. Start services
docker compose up -d

# 4. Run database migrations
cd backend && alembic upgrade head

# 5. Verify
curl http://localhost:8080/health  # Backend
open http://localhost:3000          # Frontend
```

### Manual Setup (without Docker)

See the [README](README.md) for platform-specific instructions (WSL, macOS, Linux).
Backend dependencies come from the tracked lock: `make install`, which runs
`cd backend && uv sync --locked --extra dev --extra llm_providers --extra lite`
(see [Dependencies and the lockfile](#dependencies-and-the-lockfile)).

### Dependencies and the lockfile

`backend/pyproject.toml` holds the version ranges — what the code supports.
`backend/uv.lock` holds what is tested and shipped: every CI job,
`backend/Dockerfile` and `setup.sh` install from it with `uv sync --locked`,
which fails when the lock is out of date, and the `lint` job runs
`uv lock --check` so a `pyproject.toml` edit without a lock update fails CI.

- `make install` installs the extras CI's `type-check` job installs, except
  `neural`. pyright stops analysing a module whose imports it cannot resolve,
  so the optional provider packages (`llm_providers`: anthropic, google-genai,
  ollama; `lite`: lancedb, pyarrow) are installed rather than marked optional
  in the pyright config: an ignored import would hide every finding in the
  module that makes it. `neural` is about 2.3 GB of torch/CUDA wheels and
  nothing pyright checks imports it. `backend/tests/ci/test_type_check_env.py`
  fails when either stops being true or the two sets drift apart.
  `make type-check` runs the pyright in `backend/.venv` against that venv's
  interpreter, whichever venv is active in your shell
  (`make type-check BACKEND_VENV=/abs/path/.venv` picks another one).
- `uv sync` is exact: a later sync with fewer extras (`--extra dev` alone)
  removes the provider packages again. Re-run `make install`; `setup.sh`
  installs the same set.
- Before regenerating the lock, compare `uv --version` with the exact setup-uv
  version in `.github/workflows/ci.yml`. Use that version for manual lock updates.
  To check a reported drift, run `uv lock` in `backend/` and inspect `git diff -- uv.lock`.
  An empty diff confirms the pinned tool accepts the committed resolution.
- After editing `pyproject.toml`: `cd backend && uv lock` (or `make lock`) and
  commit `uv.lock` with the change. `make lock-check` is the CI gate.
- Move one package inside its range: `uv lock --upgrade-package NAME`.
- Dependabot opens one weekly PR that moves `uv.lock` inside the ranges; the
  ranges are edited by hand, with the reason next to the bound (`#1705`).
- uv itself is pinned in lockstep: `astral-sh/setup-uv` in
  `.github/workflows/*.yml`, the `ghcr.io/astral-sh/uv` stage in
  `backend/Dockerfile` and `setup.sh`, with the same version as the lower bound
  in `[tool.uv] required-version` in `pyproject.toml`.
  `backend/tests/test_uv_version_lockstep.py` fails when they disagree; bump
  all of them together and regenerate the lock with the new uv. The bound is
  not `==` because Dependabot re-locks with its own, newer uv (`#2524`). That
  uv writes a higher lock `revision`, which the pinned uv still reads.
- Dependabot also opens one weekly PR for postgres minors and digests, across
  the compose files. It cannot update `services:` images in workflows, so push
  the same `postgres:…@sha256:…` to `.github/workflows/ci.yml` (three sites) and
  `.github/workflows/eval-nightly.yml` on that PR.
  `postgres_pin_consistency.bats` fails until every site agrees. Majors are not
  proposed: they are a dump/restore cutover
  (`docs/ops/postgres-18-migration-runbook.md`).
- Actions in `.github/workflows/` are pinned to a full commit SHA with the
  release as a trailing comment, e.g.
  `actions/checkout@11d5960a326750d5838078e36cf38b85af677262 # v4.4.0`, so a
  moved tag cannot change what CI runs. Add a new action the same way.
  Dependabot moves the SHAs and the comments together: minors and patches in
  one weekly PR, each major in a PR of its own (`#2535`).

## Code Style

### Backend (Python)

- **Naming**: `snake_case` (functions/variables), `PascalCase` (classes), `UPPER_SNAKE_CASE` (constants)
- **Type hints**: Required on all function signatures
- **Docstrings**: Google style on public functions
- **Logger**: Use `structlog` via `from utils.logger import get_logger` — never `print()`
- **Database**: Always use async SQLAlchemy (`AsyncSession`) — synchronous only for OAuth2 (Authlib)
- **SQL**: Never use f-strings for SQL queries — use SQLAlchemy ORM or `text()` with bind parameters

```bash
# Lint
cd backend && ruff check src/ tests/

# Format
cd backend && ruff format src/ tests/

# Type check (backend/.venv from `make install`)
make type-check
```

### Frontend (TypeScript)

- **Components**: `PascalCase` (`MemoryCard.tsx`)
- **Utilities**: `camelCase` (`formatDate.ts`)
- **Types**: `PascalCase` with descriptive names
- **Forbidden**: No `any` type, no `console.log`, no hardcoded API URLs

```bash
cd frontend && npm run build
```

## Testing

### Running Tests

```bash
# All tests
cd backend && pytest -v --maxfail=5

# Smoke tests (fast, no DB required)
make test-smoke

# E2E tests
make test-e2e

# URL validation (all routes)
make test-urls

# Integration tests (DB, migrations, attachments)
make test-integration

# Frontend tests
make test-frontend

# With coverage
cd backend && pytest --cov=src --cov-report=html
```

### Writing Tests

- Place test files in `backend/tests/{module}/test_{name}.py`
- Use `pytest-asyncio` for async tests
- Mock auth with `app.dependency_overrides[get_current_user]`
- Target coverage: 90%+

### Schema snapshots

Two tests pin the shape of the public surface, minus prose, against a
committed fixture so that a surface change shows up as a reviewed diff:

| Surface | Test | Fixture | Regenerate |
|---------|------|---------|------------|
| MCP tool definitions | `tests/mcp_server/test_tool_definition_budget.py` | `tests/mcp_server/fixtures/tool_schema_skeleton.json` | `UPDATE_TOOL_SKELETON=1 pytest tests/mcp_server/test_tool_definition_budget.py` |
| REST OpenAPI schema | `tests/api/test_openapi_schema_snapshot.py` | `tests/api/fixtures/openapi_schema_snapshot.json` | `UPDATE_OPENAPI_SNAPSHOT=1 pytest tests/api/test_openapi_schema_snapshot.py` |

Neither snapshot contains prose, so wording changes need no regeneration: the
MCP skeleton drops `description` strings (`title` and `annotations` are pinned
separately by `test_tool_annotations`), and the REST skeleton drops
`description`, `summary` and `title` strings, examples and `info.version`.
Each module's docstring lists exactly what it keeps. A new route, parameter,
field, status code or enum value does need a regeneration: run the command
from `backend/`, commit the fixture with the change, and review its diff like
code. When a FastAPI or pydantic upgrade moves the OpenAPI fixture everywhere
at once, judge the change by the failure message, which lists the schemas and
paths that differ, rather than by the raw fixture diff.

## Continuous Integration

CI runs via `.github/workflows/ci.yml` on pull requests against `main` and via manual `workflow_dispatch`. A tag push starts no CI run: a release tag is put on the squash commit of the release pull request, which CI checked just before.

A **draft** pull request runs no job. Open the pull request as a draft while you still push to it, and mark it ready for review when it is complete: that starts the run. A later push to a pull request that is ready starts a new run and cancels the older one. The skipped checks of a draft are not a pass: before merging, wait until the run started by "ready for review" is green, and do not re-run a run made while the pull request was a draft.

### Jobs

| Job | When it runs | Services |
|---|---|---|
| `lint` | All triggers | none |
| `backend-unit` | All triggers; for a pull request that changes only `frontend/`, `docs/` and Markdown files at the root, only the tests that read such files (`.github/scripts/pytest_text_tests.py`) | redis |
| `frontend` | All triggers | none |
| `frontend-a11y` | All triggers (`needs: [frontend]`) | none (hermetic `next dev`) |
| `detect-changes` | All triggers | none |
| `backend-integration` (four parallel jobs: `db`, `1`, `2`, `3`) | `detect-changes` match **or** `force-integration` label **or** `workflow_dispatch` | postgres + redis + qdrant |
| `frontend-a11y-authed` | `detect-changes` (frontend/backend paths) match **or** `force-integration` label **or** `workflow_dispatch` | postgres + redis |

`backend-integration` starts together with `backend-unit` and runs as four parallel jobs, each with its own service containers. The `db` job runs the backend-unit suite again against Postgres, because the DB-backed tests outside `tests/integration/` (everything that takes the `db_session` fixture) skip in `backend-unit` (#2297). Jobs `1` to `3` run the integration suite split by test file: `.github/scripts/pytest_shard.py` puts every test file in exactly one shard (to run one shard locally: `cd backend && python ../.github/scripts/pytest_shard.py --shard 1 --total 3 tests/integration/ tests/cli/ tests/smoke/test_all_routes.py | xargs pytest`). `frontend-a11y-authed` runs the authenticated color-contrast specs against a full stack (migrated DB + seeded admin + API). See `.github/workflows/ci.yml` for exact commands.

### Triggering integration tests on a PR

Integration tests run automatically when the PR changes paths matching the `detect-changes` filter (`backend/src/**`, `backend/alembic/versions/**`, `backend/tests/**`, `backend/pyproject.toml`, `backend/uv.lock`, or `.github/workflows/ci.yml`).

To force-run integration tests on a PR that doesn't touch those paths, add the `force-integration` label.

For local pre-PR verification, `make test-integration` runs the same suite against your Docker services and is the canonical pre-PR check for ORM/migration changes.

### Manual run

Use the GitHub **Actions** tab → **CI** → **Run workflow** (the `workflow_dispatch` trigger). `backend-integration` runs unconditionally in this mode.

### Required status checks (branch protection)

The **intended** required-check set for `main` (strict / branch-up-to-date) is: **`lint`**, **`backend-unit`**, **`frontend`**, and **`backend-integration`** — a PR must have these green to merge.

> Enforcement is applied via the `main` branch-protection ruleset (the companion operator step of #768). Until that ruleset is updated to require these checks, this section describes the target gate rather than a live one — confirm the ruleset state in the repo settings.

Intentionally **not** required:

- **`detect-changes`** — a conditional gate that does not meaningfully gate every PR (it only computes path filters).
- **`frontend-a11y` / `frontend-a11y-authed`** — advisory while the authenticated a11y lane stabilizes; promote later once it has a consistent green track record.

`backend-integration` was promoted to a required check only after its integration `skip` marks reached zero (#764–#767) and it produced consistent green runs (#768).

## Branch Strategy

```
main (default)
├── {issue-number}-feat/{description}   # New features
├── {issue-number}-fix/{description}    # Bug fixes
├── {issue-number}-refactor/{description}
├── {issue-number}-test/{description}
└── {issue-number}-docs/{description}
```

- Branch from `main`, merge back to `main` (squash merge)
- Branch lifespan: max 7 days
- Keep up to date: `git rebase origin/main`
- Releases: tag-based (`v1.0.0`, `v1.1.0`, ...)

## Commit Messages

Follow [Conventional Commits](https://www.conventionalcommits.org/):

```
<type>(<scope>): <subject> (#issue-number)

[optional body]
```

**Types**: `feat`, `fix`, `refactor`, `test`, `docs`, `chore`

**Scopes**: `api`, `mcp`, `auth`, `db`, `infra`, `frontend`, `docs`

**Examples**:
```
feat(mcp): add create_context tool (#309)
fix(api): apply scope filter to memory list count (#296)
test: add smoke/E2E/URL validation tests (#300)
```

## Pull Requests

1. Create a branch from `main`
2. Make your changes
3. Run quality checks: `make lint && make test-local`
4. Push and create a PR against `main`
5. Fill in the PR template

**PR title**: Keep under 70 characters, use Conventional Commits format.

## Database Migrations

Migrations are managed with Alembic:

```bash
# Create a new migration
make migrate-create name="add_new_column"

# Run pending migrations
make migrate

# Check current status
make migrate-status

# Rollback last migration
make migrate-down
```

**Important**: Review auto-generated migrations before applying — remove any legacy schema differences.

## Development with Claude Code

This project includes pre-configured Claude Code tooling in `.claude/`. See the [README — Getting Started with Claude Code](README.md#getting-started-with-claude-code) for setup instructions.

- **Slash commands**: `/test`, `/quality`, `/self-maint`, `/remember`, `/recall` (project-local). The issue→PR workflow runs through the [`kagura-plugins`](https://github.com/kagura-ai/kagura-plugins) marketplace — `/gh-issue-driven:start`, `/kagura-code-reviewer`, `/gh-issue-driven:ship`, `/gh-issue-driven:review`.
- **Hooks**: Auto-format (ruff/prettier), secret detection, SQL injection prevention, memory sync
- **Agents**: `code-reviewer`, `test-runner`
- **Rules**: Backend, frontend, and security coding standards (auto-loaded by file path)

## License

By contributing, you agree that your contributions will be licensed under the [Apache License 2.0](LICENSE).

## Development with Claude Code

This project is designed to be developed **with** Claude Code and Kagura Memory Cloud itself.

### Getting Started with Claude Code

1. [Install Claude Code](https://docs.anthropic.com/en/docs/claude-code)
2. Clone the repo and start services (see [README Quick Start](README.md#quick-start))
3. Create an API key in the Web UI (`http://localhost:3000`)
4. Create `.mcp.json` in the project root (see [MCP Client Setup](docs/mcp-clients.md))

   > `.mcp.json` is in `.gitignore` — never commit it (contains API keys)

5. Verify in Claude Code:
   ```
   > list_contexts()
   > create_context(name="my-project")
   ```
6. Pre-configured tooling loads automatically from `.claude/`:

### Slash Commands

Project-specific local commands (`.claude/commands/`):

| Command | Description |
|---------|-------------|
| `/setup` | Set up dev environment from scratch (detects WSL/macOS/Linux) |
| `/remember <text>` | Save patterns, decisions, or learnings to memory |
| `/recall <query>` | Search past knowledge for relevant patterns |
| `/guide` | Show Kagura Memory Cloud usage guide |
| `/test` | Run full test suite (backend pytest + frontend build) |
| `/quality` | Run all quality checks (ruff, pyright, frontend build) |
| `/self-maint` | Audit `.claude/` config against current codebase state |
| `/api-docs-audit` | Audit OpenAPI tags and endpoint documentation |

The issue→PR workflow lives in the [`kagura-plugins`](https://github.com/kagura-ai/kagura-plugins) marketplace: `/gh-issue-driven:start` (branch + gate1 + recall), `/kagura-code-reviewer` (memory-grounded review), `/gh-issue-driven:ship` (gate2 + PR), `/gh-issue-driven:review` (post-PR loop).

### Hooks (Automatic Safety Guards)

- **Auto-format**: Python (ruff) / TypeScript (prettier) on every file save
- **Secret detection**: Blocks commits containing hardcoded API keys or passwords
- **SQL injection prevention**: Blocks f-string SQL queries (enforces SQLAlchemy)
- **.env protection**: Prevents accidental modification of .env files
- **Migration protection**: Prevents modification of lock files
- **Memory sync**: Auto-syncs Claude Code memory files to Kagura Memory Cloud ([details](docs/mcp-clients.md#claude-code-recommended))

### Agents

- **code-reviewer**: Read-only code review against project standards (runs on Sonnet)
- **test-runner**: Test execution, failure diagnosis, and auto-fix (runs on Sonnet)

### Rules (Auto-loaded Context)

- `rules/backend.md`: FastAPI/Python patterns, async requirements, testing conventions
- `rules/frontend.md`: Next.js/TypeScript patterns, Tailwind, SWR conventions
- `rules/security.md`: Auth requirements, RBAC, SQL safety, CORS policy
