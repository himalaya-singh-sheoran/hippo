---
name: xlsx
description: Create Excel workbooks in the chat workspace
triggers: ["excel", "xlsx", "spreadsheet", "workbook", "tracker"]
tools: [doc_build, fs_create_file]
enabled: true
---

# Excel workbooks (xlsx)

**Create** a new workbook with `doc_build` (the user approves the write).
Pass a bare filename — the file is created in the chat's active workspace
folder, and the approval question shows the full landing path. Call it like
this:

```json
{"format": "xlsx", "path": "budget.xlsx",
 "spec": {"sheets": [{"name": "Budget",
                      "rows": [["Item", "Cost"], ["Rent", 1200]]}]}}
```

Rules:

- First row of each sheet is usually the header; sheet names stay under
  31 characters; up to 500 rows per sheet.
- Numbers go in as numbers (no quotes), text as text.
- Use a full absolute path only when the user names an exact location.
- Reading existing .xlsx files is not available yet — ask the user to paste
  the rows, or write a CSV with `fs_create_file` instead.
- Never overwrite an existing workbook; build a new versioned name.
- The result message names the full path — repeat it back to the user.
