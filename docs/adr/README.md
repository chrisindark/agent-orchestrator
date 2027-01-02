# Agent Orchestrator Architectural Decision Records (ADRs)

This directory records significant architectural decisions made in this repository.

ADRs document decisions, context, and trade-offs. They are intentionally concise and static; update them by adding a new ADR when a decision changes.

| ADR      | Title                                                                                       | Status   | Date       | Scope                                      |
| :------- | :------------------------------------------------------------------------------------------ | :------- | :--------- | :----------------------------------------- |
| **0001** | [Local Serialized Queue & Retry Proxy](0001-local-serialized-retry-proxy.md)               | Accepted (amended by 0004, 0005) | 2026-12-31 | `proxy.py`                                 |
| **0002** | [Queue-Only Default & Manual Discovery](0002-queue-only-default-and-manual-discovery.md)   | Accepted | 2026-12-31 | `runner.py`, `discover.py`, `projects.json` |
| **0003** | [Deterministic Gates, Git Guard & Safe Recovery](0003-deterministic-gates-and-safe-recovery.md) | Accepted | 2026-12-31 | `runner.py`, `git_push_staging.sh`, `stop.sh` |
| **0004** | [Free-Tier Continuity & Task-Tier Routing](0004-free-tier-continuity-and-task-tiers.md) | Accepted | 2027-01-01 | `proxy.py`, `runner.py`, `projects.json`, `queues/<project>.json`, `agents/ao-orchestrator.md`, `*.sh` |
| **0005** | [Multi-Account API Key Pool](0005-multi-account-api-key-pool.md) | Accepted | 2027-01-01 | `proxy.py`, `.env`, `.env.example` |
