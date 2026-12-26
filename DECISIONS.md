# Decisions

This file records design decisions for this project, one line each: the date, the decision, and the reason.
Claude Code reads it before starting work and adds a line whenever we settle a design choice, formula, standard, library or trade-off.
Old entries are never deleted. When a decision changes, a new line says what it replaces and why.

- 2026-12-16: Started this decisions log. Reason: Claude Code reads it before work and adds a line for each settled decision.
- 2026-12-26: Quality scores read pages whose PDF text layer is broken (listed in a corpus entry's `ocr_pages`) with Tesseract at 300 dpi instead of pdftotext. Reason: tam-review's own text is garbage after page 1, so a correct conversion scored 0.2 on text.
- 2026-12-26: Quality scores match right-to-left words whichever way round their letters come (a word and its reverse count as one), and keep combining marks in the word. Reason: pdftotext returns Arabic and Hebrew in page order, Word files in reading order, so correct output scored as wrong.
