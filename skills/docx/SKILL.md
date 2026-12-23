---
name: docx
description: Create and read Word documents in the chat workspace
triggers: ["word", "docx", "document", "report", "memo", "letter"]
tools: [doc_extract, doc_build, fs_create_file]
enabled: true
---

# Word documents (docx)

**Read** an existing Word, PDF, Markdown or HTML file with `doc_extract` —
no approval needed. Use it before rewriting something the user already has.

**Create** a new Word file with `doc_build` (the user approves the write).
Pass a bare filename — the file is created in the chat's active workspace
folder (the one picked in the chat header), and the approval question shows
the full landing path. Write the document text into `content` — that is the
simplest shape; never send an empty spec:

```json
{"format": "docx", "path": "report.docx",
 "content": "Report Title\n\nFirst paragraph.\n\nSecond paragraph."}
```

Blank-line-separated paragraphs become paragraphs; a short first line
becomes the title. For headings and bullets use `spec` instead:

```json
{"format": "docx", "path": "report.docx",
 "spec": {"blocks": [{"text": "Title", "style": "title"},
                     {"text": "Body text", "style": "normal"},
                     {"text": "A point", "style": "bullet"}]}}
```

Rules:

- Styles: `title`, `h1`, `h2`, `h3`, `bullet`, `quote`, `normal`.
- Use a full absolute path only when the user names an exact location.
- Never overwrite an existing file — build `report-v2.docx` instead.
- Keep blocks short, one idea per paragraph. For a simple text deliverable
  (notes, outline) `fs_create_file` with Markdown is enough.
- The result message names the full path — repeat it back to the user.
