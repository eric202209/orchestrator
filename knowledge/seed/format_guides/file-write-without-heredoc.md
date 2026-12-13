---
title: "File Writing: Heredoc Banned — Use Structured Operations"
type: format_guide
applies_to: [planning, validation]
tags: [heredoc, file-write, ops, write_file, command-shape]
priority: 10
---

Heredoc syntax (`cat <<EOF`, `cat > file <<`, `<<'EOF'`) is unconditionally banned in all plan steps including repair output.

Put file content in the step's `ops`, never in a shell command:

- `write_file` for a new file or a complete small rewrite, with the full content.
- `append_file` to add to an existing file.
- `replace_in_file` to change part of an existing file.

Do not write file bodies with `printf`, `echo`, or `python3 -c "open(...).write(...)"`. Keep `commands` for setup and the step's verification.
