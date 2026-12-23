---
name: pdf
description: Read and summarise PDF files in the chat workspace
triggers: ["pdf", "contract", "invoice", "scan", "extract pdf"]
tools: [doc_extract, screen_ocr, fs_create_file]
enabled: true
---

# PDF files

**Read** a PDF with `doc_extract` — no approval needed. It pulls the text
layer of text-based PDFs (the first pages set by `tools.documents` config).

Rules:

- A scanned PDF has no text layer; `doc_extract` says so. Offer to OCR a
  screenshot of the page with `screen_ocr` (the user approves) when they
  agree, or ask them for a text version.
- Creating PDFs is not installed on this machine yet. When the user asks for
  a PDF deliverable, write the content as Markdown or text with
  `fs_create_file` and say a PDF export can be added later.
- Summarise long PDFs section by section; quote the relevant lines when the
  user asks for details.
