# Plan: Owner UI (`0188`, `0206`-`0209`)

Parent sprint: [`0180-mvp-linear-replacement.md`](0180-mvp-linear-replacement.md), Phase E.

Owner decision (2026-12-30): all four owner workflows are MVP scope, built to the current mockups. `0188` keeps the foundation; each workflow has its own issue. The acceptance criteria are in the tracker issues.

Design source: [owner storyboards and mockups](https://claude.ai/artifact/TK36DWsyQmVULEZZjQkLRC) (private to the owner), built on the existing MagicPatterns-derived look.

## Order

Each step is one PR into `dev`, merged before the next one starts, so that the Alembic chain stays linear and `web/app.py` does not conflict.

| Step | Issue | Tier | Content |
|---:|---|---|---|
| 1 | `0188` | standard, keys `deep` | Team and project setup, API key page, issue detail, board, filtered list |
| 2 | `0206` | standard | Backlog grooming: saved views, grouping, bulk edit, undo |
| 3 | `0207` | standard | Releases and themes |
| 4 | `0208` | standard | Quick add |
| 5 | `0209` | deep | Triage suggestions: schema, MCP tools, queue |
| 6 | `0144`, `0145`, `0152` | standard | Overview drill-down, legacy saved views, browser regression coverage |

The owner asked for Sonnet implementers (2026-12-30). Merge reviews stay on the independent Opus reviewer.

## Rules for every step

- Legacy projects (this tracker's own `NNNN` project) keep their pages and behaviour. The new pages serve Linear-mode projects (ADR 0204).
- Routes and MCP tools call the same services. No lifecycle logic in templates or routes.
- The app makes no LLM calls. AI actions queue work for an agent session or show a copyable prompt.
- Keep the MagicPatterns layout, spacing and hierarchy. Record any needed divergence below.
- New web routes go in their own router modules, not in `web/app.py`.

## Decisions

- **Release** means a project milestone. Labels such as `release-7.1` stay for the existing scripts.
- **Untriaged** means waiting in the triage queue. An issue enters it when created with no release, no labels and no priority, or when sent there. It leaves when the owner finishes triaging it.
- **Possible duplicates** lists issues with an open duplicate suggestion, so it stays empty until `0209` is merged.
- **Bulk "Sprint" from the mockup is left out.** Linear-mode issues have no sprints: ADR 0204 puts cycles out of scope, and the interviews found no repo using them.

## Divergences from the mockups

None recorded yet, apart from the bulk "Sprint" action above.

## STOP

Complete when every issue above is closed with evidence, or the owner defers it by name.
