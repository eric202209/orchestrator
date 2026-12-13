---
title: "Static Site File Materialization"
type: format_guide
applies_to: [planning, validation]
tags: [static-site, file-write, directories, css, svg]
priority: 96
---

For static-site tasks that create files under folders such as `css/`, `images/`,
`assets/`, or `js/`, materialize parent directories and files before appending
or verifying content.

Prefer structured operations:
- `write_file` for `index.html`, `css/style.css`, and SVG assets.
- Include the complete initial file content in the `write_file` operation.

Use `append_file` only after the file already exists. Do not write file
content with `printf` or other shell commands.

Never plan a verification command for `css/style.css` or `images/*.svg` before
the step that creates that exact file. Do not append to a nested path as the
first materialization action.
