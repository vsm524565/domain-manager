# Domain Manager: agent rules

Applies to every AI tool working in this repository, in addition to the
owner's global workflow rules (roles, approval and token rules below are
copied from them so they hold here too).

## Roles and ownership

- **Codex** plans, integrates and verifies releases.
- **Claude Code** implements bounded assignments and owns the backend:
  `domain_manager/**`, `tests/` (except `tests/browser/`), `docs/**`,
  `README.md`, `AGENTS.md`, `pyproject.toml`, `.gitignore`, packaging.
- **Gemini (Antigravity)** owns the browser UI: `frontend/**` and
  `tests/browser/**` only. Other tools do not edit those paths.
- File ownership is disjoint. Change another owner's files only when the
  assignment says so. Preserve existing uncommitted work.

## Approval and live state

- Never commit, push, merge, tag, deploy, or change hosts, DNS, TLS,
  proxies, accounts, cron or services without explicit owner approval.
- No real outbound notifications (Telegram or other) until a reviewed
  phase enables them. Tests use fakes.
- Never put passwords, tokens, private keys or real monitoring data in the
  repository, logs, test output or chat.

## Engineering rules

- Python standard library only for the backend; vanilla JS frontend; no
  Node build step. No dependency on InfraGuard (Master, Agent, operator)
  or DSSA at runtime. Code adapted from InfraGuard carries an attribution
  comment naming the source file and commit.
- `docs/api-contract.md` and `docs/architecture.md` are the canonical
  contracts. Change them in the same change as behavior.
- Capability flags report only what is implemented. Never simulate
  monitoring, delivery or hostname activation.
- Modules stay under about 400 lines; split before growing.
- Every behavior change ships with focused tests. Run
  `python3 -m unittest discover -s tests -t .` and report counts, exits
  and skips. Do not overclaim: a passing unit suite is not a deployment test.

## Handbacks

Keep handbacks short: changed paths, exact test commands with pass/fail
counts, open gaps, and a copy-ready prompt for the next tool.
