---
title: "Plan Rejected: Oversized Command"
type: failure_memory
applies_to: [planning, validation, failure]
tags: [command-length, brittle-command, oversized, plan-validation]
priority: 9
failure_signature: "oversized_command_length"
---

One or more plan steps contained a command exceeding the 900-character limit. The validator subcode is `oversized_command_length` and includes the step number and actual length.

Error patterns:
- "oversized_command_length"
- "Plan contains brittle heredoc-heavy or malformed commands"
- command length 1000+ chars in a single step

Root cause: Qwen inlines large file content directly into `printf` or `python3 -c` arguments — full source code in a single shell argument. Even when heredoc is banned, oversized `printf` bodies hit this limit.

Fix: move file content out of the command into the step's `ops` (`write_file`, `append_file` or `replace_in_file`). Keep each command under 700 characters. Never inline an entire source file as a shell argument.
