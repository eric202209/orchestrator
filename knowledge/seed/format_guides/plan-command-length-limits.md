---
title: "Plan Command Length and Line Count Limits"
type: format_guide
applies_to: [planning, validation]
tags: [command-length, too-many-lines, brittle-command, plan-shape]
priority: 9
---

Each command in a plan step must stay within these hard limits:

- Max command length: 900 characters per command
- Max lines per step: keep steps to 1–3 commands
- Max steps in a plan: 4–6 for most tasks

Validator subcodes triggered when limits are exceeded:
- `oversized_command_length` — command is too long
- `too_many_lines` — step has too many lines

To stay within limits:
- Never inline full file content as a shell argument
- Put file content in `ops` (`write_file`, `append_file`, `replace_in_file`), not in commands
- Break multi-file writes into separate steps, one file per step
- Prefer short setup commands (`npm init -y`, `pip install fastapi`) over inline dependency specification
