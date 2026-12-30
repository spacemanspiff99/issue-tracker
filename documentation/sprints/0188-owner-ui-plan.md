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

Apart from the bulk "Sprint" action above, from `0188`:

- **Sidebar.** Linear-mode pages keep the existing light MagicPatterns sidebar, not the mockup's dark one. It shows Issues, Board, Labels, API keys and Workspace. Triage and Releases arrive with `0209` and `0207`; there is no Sprints entry.
- **Header.** Linear-mode pages hide the legacy search box and "Issue" button, because neither works on them (quick add is `0208`).
- **Issue list.** Filters are four select boxes with a Filter button, and paging is a "Next 50" link that keeps the filters in the URL. Search, saved views, grouping, sorting, chips, bulk edit and keyboard shortcuts are `0206`.
- **No mockup.** The issue page, board, labels, API keys, workspace setup and initiative pages have none; they reuse the existing cards, badges and board styles. The board scrolls sideways, and a card moves by its own "Move to" control or by dragging.
- **Phone width.** Linear-mode pages override the shell's column widths so that they fit 390 px. Legacy project pages do not fit (the sidebar strip makes them about 1200 px wide). That predates `0188` and was left unchanged.
- **Images.** Descriptions and comments come from agents and other hosts, so only this app's stored assets (`/assets/...`, relative or on `APP_BASE_URL`) render as images. Any other image is an ordinary link, so opening an issue makes no request to another server or to another route of this one.

## STOP

Complete when every issue above is closed with evidence, or the owner defers it by name.
