# MetalliCore-AI — Study & Live Demo Walkthrough Notes

This guide explains how MetalliCore-AI works in plain English, walks through every major file and function, and gives you a ready-to-use **3-minute live demo script** for your mentor review.

---

## 1. The End-to-End Story (What Happens Behind the Scenes)

### Step A: Uploading & Indexing a PDF
1. You click **Upload PDF** in the left sidebar of `frontend/src/App.jsx`.
2. The browser sends the PDF to `POST /upload-pdf` in `backend/main.py`.
3. `extract_pdf_text()` opens the PDF with PyMuPDF (`pymupdf`):
   - It detects tables on each page so table text is not duplicated as messy plain text.
   - If a page is scanned (very little selectable text), `_extract_scanned_page_with_docling()` runs Docling OCR on that page.
   - Multi-line table cells (like ASTM A 312 Table 1 or Table 4) are expanded into clean Markdown rows (`_expand_raw_table_rows` and `_table_to_markdown`).
4. `create_chunks()` splits pages into child chunks (keeping headings and long tables intact via `_split_long_table_by_rows`), while saving a larger `parent_text` context for each chunk.
5. `_embed_texts()` turns each chunk into a 384-number vector using `BAAI/bge-small-en-v1.5`, and `_store_document_chunks()` saves everything into PostgreSQL (`material_documents` and `document_chunks`).
6. The frontend re-fetches `GET /documents`, shows the PDF under **Knowledge Base (PDFs)**, and marks it **Indexed** (or **Re-indexed** if you click `↻`).

### Step B: Asking a Question in Chat Q&A
1. You type a question (e.g., *"What are the mechanical properties of A36 steel?"* or *"Compare TP304 and A36"*).
2. Depending on whether **All PDFs (Knowledge Base)** is selected or a single PDF is selected, the frontend sends `POST /chat-stream` with `search_all_documents: true/false`.
3. The backend retrieves relevant chunks:
   - **Single PDF:** `retrieve_adaptive_context()` returns full ordered pages for small docs (`<= 20` pages) or runs hybrid vector + keyword RRF search for large docs, plus `_fetch_grade_boosted_chat_chunks()` to surface exact grade matches like `A36`, `A 36`, `TP348`, or `TP304`.
   - **All PDFs:** `retrieve_cross_document_context()` searches across all indexed PDFs using grade boosting + `pgvector` cosine similarity + PostgreSQL full-text search.
4. Before sending chunks to Ollama, `/chat-stream` cleans them:
   - Removes duplicate/near-duplicate chunks (`_is_near_duplicate_chunk`).
   - Drops header-only Markdown table chunks with no data rows (`_is_header_only_chunk`).
   - Strips conflicting inner `[Page ...]` tags (`_clean_chunk_body`) and uses only real integer page numbers (`_normalize_chat_page`).
5. The backend streams a `sources` event first (so clickable page pills appear immediately), then streams Ollama tokens word by word.

### Step C: Generating a Grade Spec Report (e.g., `TP348` or `TP304`)
1. You switch the composer to **Grade Spec Report**, type `TP348`, and click **Generate**.
2. `POST /documents/{document_id}/report` runs a two-part grounded pipeline:
   - **Deterministic Numbers (`_extract_grade_specs_by_coords`):** Uses PyMuPDF word `(x, y)` coordinates across every page to find the exact row/column for `TP348` / `S34800` (even in 90°-transposed tables like ASTM A 312 Page 4!). It extracts `C`, `Si`, `Mn`, `P`, `S`, `Cr`, `Ni`, `Mo`, and resolves `Others` including footnote `I` (`Cb: 10x C min, 1.00% max (Note I)`) and `Ta: 0.10% max`, plus **Tensile**, **Yield**, and **Elongation** from Table 4 on Page 6.
   - **Grounded Qualitative Clauses:** Extracts `Scope`, `5.1`–`5.8` metallurgical clauses, and PDF-grounded `Equivalent Specifications` (with an early guard returning `"Not found in source document"` if you ask for a non-existent grade like `TP999`).
   - **Verification (`_verify_report_against_chunks`):** Checks extracted values against the PDF chunks using word-boundary matching (so `Cr` never falsely matches inside `"description"` on Page 1) and records `source_page` and `source_pages` on every item.
3. In the browser, `reportToMarkdown()` assigns lowercase superscript markers (`a`, `b`, `c`, `d`...) per unique page set and renders a compact legend (`ᵃ PDF Page 4`, `ᵇ PDF Page 6`) right beneath every table.

### Step D: Downloading the Clean `.docx` File
1. You click **Download .DOCX Spec Report**.
2. `POST /documents/{document_id}/report/docx` calls `build_cmti_spec_docx()` in `backend/docx_report.py`.
3. It builds an A4 Word document with a double-line page border, Times New Roman font, merged `Code` and `Colour` header cells, the 10-column chemical matrix, mechanical properties table, 8-row metallurgical table, equivalent specifications table, and the `APPENDIX: SOURCE VERIFICATION SUMMARY` — **without** inline superscript clutter.

---

## 2. File-by-File & Function-by-Function Breakdown

### `backend/database.py`
- Loads `DB_USER`, `DB_PASSWORD`, `DB_PORT`, `DB_NAME` from `backend/.env` (host `127.0.0.1`).
- Creates SQLAlchemy `engine` (`postgresql+psycopg://`) and `test_connection()`.

### `backend/main.py`
| Function / Route | What It Does | Why It Exists |
|---|---|---|
| `extract_pdf_text`, `create_chunks`, `_store_document_chunks` | Extracts native text, tables, and Docling OCR; creates parent/child chunks + `BAAI/bge-small-en-v1.5` embeddings | Turns raw engineering PDFs into searchable, table-safe chunks |
| `POST /upload-pdf`, `GET /documents`, `POST /documents/{id}/reindex` | Upload, list, and re-index PDFs in PostgreSQL | Manages the Knowledge Base |
| `_extract_grade_specs_by_coords`, `_extract_pdf_spec_tables` | Coordinate-based `(x, y)` parser for horizontal and transposed PDF tables + footnote resolution | Prevents LLMs from shifting table columns or misreading numbers |
| `_extract_pdf_qual_fallbacks` | Extracts Page 1 designation/scope and deterministic clause fallbacks (`5.1`–`5.8`) | Keeps metallurgical clauses grounded in real PDF clauses |
| `_verify_report_against_chunks`, `_find_verification_match` | Verifies extracted chemical, mechanical, metallurgical, and equivalent items against chunks and sets `source_page` / `source_pages` | Guarantees every page number shown in the UI is backed by the PDF |
| `POST /documents/{id}/report` | Orchestrates deterministic tables + qualitative extraction + verification + out-of-document grade guard | Produces the structured JSON report for the UI |
| `POST /documents/{id}/report/docx` | Calls `build_cmti_spec_docx()` and streams `.docx` download | Exports the formatted Word specification |
| `retrieve_adaptive_context`, `retrieve_cross_document_context`, `_fetch_grade_boosted_chat_chunks` | Hybrid vector + FTS + grade-boosted retrieval for single or all PDFs | Ensures grade queries (like `A36` or `TP348`) find the right pages |
| `POST /chat-stream` | Deduplicates chunks, drops header-only tables, cleans page tags, and streams Ollama NDJSON responses | Powers real-time grounded Chat Q&A |

### `backend/docx_report.py`
| Function | What It Does | Why It Exists |
|---|---|---|
| `_dedupe_repeated_edition` | Strips repeated edition/standard strings (`01a 01a` or `A 312/A 312M - 01a — ASTM A 312/A 312M - 01a`) | Keeps the `Code` header and Section 3 clean |
| `_build_docx_document` | Creates A4 page setup, double-line page border, and all 6 CMTI tables + `APPENDIX: SOURCE VERIFICATION SUMMARY` | Produces an executive-grade Word report without inline footnote clutter |
| `build_cmti_spec_docx` | Writes the `Document` into an in-memory `BytesIO` stream | Allows FastAPI to return the `.docx` directly to the browser |

### `frontend/src/App.jsx` & `frontend/src/index.css`
- **`createFootnoteTracker` & `reportToMarkdown`:** Converts report JSON into Markdown tables with `<sup>a</sup>` markers, a `Page` column on every table, and a compact footnote legend directly underneath each table.
- **`FormattedMarkdown` & `renderInline`:** Parses Markdown headings, bullets, tables, bold, inline code, and `<sup>...</sup>` tags (`.mc-sup` in `index.css`).
- **Sidebar & Composer:** Manages **All PDFs (Knowledge Base)** vs. single-PDF selection (preserving `selectedDocId` for Grade Spec Reports), `Indexed` / `Re-indexed` badges (`localStorage`), and streaming NDJSON responses.

---

## 3. Live Mentor Demo Script (~3 Minutes)

1. **0:00–0:40 — Knowledge Base & Single-PDF Chat:**
   - Point out the sidebar: show **Knowledge Base (PDFs)** with page counts and **Indexed** badges.
   - Select `ASTM A 312` and ask in **Chat Q&A**:
     > *"What is the required heat treatment temperature and cooling method for TP304?"*
   - Highlight the streamed answer, real `[filename — Page N]` citations, and click a **Page Reference** pill to show the raw PDF excerpt.

2. **0:40–1:30 — Cross-PDF Search ("All PDFs"):**
   - Click **All PDFs (Knowledge Base)** at the top of the sidebar (show the **`All PDFs`** pill in the composer).
   - Ask:
     > *"Compare the yield strength of A36 structural steel with ASTM A312 TP304."*
   - Show how it pulls from both PDFs and renders `[filename — Page N]` citation pills from different documents.

3. **1:30–2:30 — Grade Spec Report & UI Superscript Traceability:**
   - Switch the composer mode to **Grade Spec Report**, type `TP348`, and click **Generate**.
   - Show:
     - Clean deduplicated header (`TP348 (UNS S34800) - A 312/A 312M - 01a`).
     - **Chemical Composition** table with `Cr: 17.0–19.0` on Page 4 and `Others: Cb: 10x C min, 1.00% max (Note I); Ta: 0.10% max`.
     - Superscript markers (`a`, `b`, `c`...) and the compact PDF page footnote legend directly under **each** table (Chemical, Mechanical, Metallurgical, Equivalents).

4. **2:30–3:00 — Clean `.DOCX` Export & Architecture Wrap-up:**
   - Click **Download .DOCX Spec Report** and open the downloaded Word file.
   - Show the clean A4 CMTI layout (double border, merged cells, clean tables without inline superscripts, plus the `APPENDIX: SOURCE VERIFICATION SUMMARY` at the end).

### Likely Mentor Questions & Honest Answers
- **Q: Why are superscript footnotes in the UI tables but not inside the `.docx`?**
  - *A:* Engineers reviewing data in the browser want instant per-cell page traceability (`ᵃ PDF Page 4`), while the exported `.docx` needs to look like a clean, printable CMTI supply specification with verification details tucked into the `Appendix` at the end.
- **Q: How do you stop the local LLM (`llama3.2`) from hallucinating table numbers?**
  - *A:* For Chemical and Mechanical tables, the LLM doesn't parse the numbers at all—a deterministic PyMuPDF `(x, y)` coordinate parser extracts them directly from the PDF, and `_verify_report_against_chunks` verifies values against the source pages.
- **Q: Are there any current limitations or polish items?**
  - *A:* Yes: (1) local `llama3.2` can still be slower on CPU-only machines; (2) web-enriched equivalents (`ddgs`) are disabled in offline mode and currently excluded from Section 6 unless verified in the source PDF; and (3) very unusual PDF table layouts outside standard/transposed grids fall back to prose/LLM extraction.
