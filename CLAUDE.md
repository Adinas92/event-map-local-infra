# Claude Code instructions — event-map-local-infra

Claude is the primary development tool for Event Map. Codex remains a supported fallback. The repository rules live in `AGENTS.md`, which is imported below. Where this file and `AGENTS.md` differ for a Claude session, this file wins.

@AGENTS.md

## Claude-specific rules

- **Wiki and skills.** The project wiki, roles and skills live in [event-map-docs](https://github.com/Adinas92/event-map-docs/blob/main/README.md). Its roles (`.claude/agents/`) and skills (`.claude/skills/`) load natively from the project directory of a session started in `event-map-docs`. From this repository, read them by link or from the sibling checkout `../event-map-docs`. Roles are not selectable here: pass the role file body from `event-map-docs` as the brief and mark it as a prompt-level substitute. Start a card with [workflow-impl](https://github.com/Adinas92/event-map-docs/blob/main/.agents/skills/workflow-impl/SKILL.md); platform and environment operations follow [workflow-devops](https://github.com/Adinas92/event-map-docs/blob/main/.agents/skills/workflow-devops/SKILL.md). Do not copy skills or role definitions into this repository.
- **Model and effort.** Use the [Claude profile](https://github.com/Adinas92/event-map-docs/blob/main/docs/standards/dobor-roli-i-modelu.md#profil-claude): Claude Opus or Claude Sonnet 5.5 or newer, with at least `medium` effort. The human chooses the main session model. Choose the sub-session model per package as the standard describes, and record the actual model and effort used.
- **Harness.** The mapping from Codex to Claude is in [Claude harness](https://github.com/Adinas92/event-map-docs/blob/main/docs/llm/harness-claude.md).
