---
name: pptx
description: Create PowerPoint presentations in the chat workspace
triggers: ["powerpoint", "pptx", "slides", "presentation", "deck"]
tools: [doc_extract, doc_build]
enabled: true
---

# PowerPoint presentations (pptx)

**Create** a new deck with `doc_build` (the user approves the write).
Pass a bare filename — the file is created in the chat's active workspace
folder, and the approval question shows the full landing path. Call it like
this:

```json
{"format": "pptx", "path": "deck.pptx",
 "spec": {"slides": [{"title": "Q3 Plan",
                      "bullets": ["Revenue up", "Two new markets"],
                      "notes": "Speaker notes"}]}}
```

Rules:

- Draft the outline first; for long decks confirm the slide list with the
  user. Five to ten slides is a good default.
- Bullets stay short — one thought per line, no paragraphs, max 20 per slide.
- Read source documents with `doc_extract` first when the deck is based on
  existing files.
- Never overwrite an existing deck; build a new versioned name.
- The result message names the full path — repeat it back to the user.
