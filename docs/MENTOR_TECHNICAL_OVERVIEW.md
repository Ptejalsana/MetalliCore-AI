# MetalliCore-AI — Mentor Technical Overview

**Branch:** `fix/accurate-spec-report`  
**Stack:** FastAPI, PostgreSQL + `pgvector`, PyMuPDF, Docling, `sentence-transformers` (`BAAI/bge-small-en-v1.5`), local Ollama (`llama3.2`), `python-docx`, React 19 + Vite.

---

## 1. System Architecture & Data Flow

MetalliCore-AI separates **deterministic structural extraction** from **local LLM synthesis** so numeric specification limits are never guessed by a small local model:

1. **Ingestion & Hybrid Storage (`POST /upload-pdf`, `POST /documents/{id}/reindex`):**
   - Native PDFs are parsed with `pymupdf`; scanned pages fall back to `docling` OCR (`_extract_scanned_page_with_docling`).
   - Multi-line table boxes are expanded into row-aligned Markdown (`_expand_raw_table_rows`, `_table_to_markdown`) and long tables are split by row (`_split_long_table_by_rows`) with preserved heading context.
   - Each chunk stores `chunk_text` (child), `parent_text` (expanded page/section context), `page_number`, and a 384-dim `BAAI/bge-small-en-v1.5` embedding in PostgreSQL (`document_chunks` joined to `material_documents`).

2. **Retrieval & Grounded Chat (`POST /chat-stream`):**
   - **Single-PDF (`retrieve_adaptive_context`):** Uses full ordered pages for `<= 20`-page documents; for larger documents, fuses `pgvector` cosine distance and PostgreSQL `websearch_to_tsquery` via Reciprocal Rank Fusion (RRF), plus `_fetch_grade_boosted_chat_chunks` for explicit grade/standard identifiers (`A36` / `A 36`, `A325`, `TP348`, `TP304`).
   - **Cross-PDF (`retrieve_cross_document_context`):** Runs the same RRF + grade-boosting pipeline across all indexed PDFs (`search_all_documents=True` or `document_id="all"`).
   - **Pre-LLM Chunk Hygiene:** Filters near-duplicate chunks (`_is_near_duplicate_chunk`), drops header-only Markdown table chunks (`_is_header_only_chunk`), strips conflicting embedded `[Page ...]` tags (`_clean_chunk_body`), and enforces positive integer page labels (`_normalize_chat_page`).

3. **Specification Report Pipeline (`POST /documents/{id}/report` & `POST /documents/{id}/report/docx`):**
   - **Coordinate Table Parser (`_extract_grade_specs_by_coords`):** Scans PDF pages via `page.get_text("words")`, handles both horizontal and 90°-transposed ASTM tables, matches target grades with strict word boundaries (`_build_grade_patterns`), parses chemical limits into the canonical 9-element matrix (`C, Si, Mn, P, S, Cr, Ni, Mo, Others`), resolves single-letter table footnotes (`_resolve_chem_footnote_limit`, e.g., Note `I` for Columbium and `Ta: 0.10% max` on `TP348`), and extracts mechanical properties (`Tensile`, `Yield`, `Elongation`, `Hardness`).
   - **Qualitative & Clause Grounding:** Extracts Page 1 scope/designation and `5.1`–`5.8` metallurgical clauses with deterministic fallbacks (`_extract_pdf_qual_fallbacks`), guarded by an early out-of-document check when a requested grade is absent from the PDF.
   - **Verification (`_verify_report_against_chunks`):** Validates extracted items against retrieved chunks using letter-boundary matching for short element symbols (preventing false Page 1 matches such as `"Cr"` inside `"description"`), preserving `source_page` and `source_pages: List[int]`.
   - **UI vs. `.DOCX` Separation:**
     - **Frontend (`frontend/src/App.jsx`):** `createFootnoteTracker()` + `reportToMarkdown()` attach continuous superscript markers (`a`, `b`, `c`...) and compact per-table PDF page legends directly beneath every rendered table.
     - **Word Export (`backend/docx_report.py`):** `build_cmti_spec_docx()` renders a clean A4 CMTI specification (double-line page border, merged `Code`/`Colour` cells, deduplicated standard/edition header via `_dedupe_repeated_edition`, zero inline superscript clutter, and `APPENDIX: SOURCE VERIFICATION SUMMARY`).

---

## 2. Key API Endpoints (`backend/main.py`)

| Endpoint | Method | Purpose |
|---|---|---|
| `/` | `GET` | Health/status check (DB + Ollama model status) |
| `/upload-pdf` | `POST` | Upload, parse, embed, and index a PDF |
| `/documents` | `GET` | List indexed documents (`{"documents": [...]}`) |
| `/documents/{document_id}/reindex` | `POST` | Re-parse and re-index an existing PDF |
| `/documents/{document_id}/summarize` | `POST` | 4-bullet grounded document summary |
| `/documents/{document_id}/report` | `POST` | Generate verified JSON specification report for a grade/topic |
| `/documents/{document_id}/report/docx` | `POST` | Export clean CMTI-formatted `.docx` report |
| `/chat-stream` | `POST` | Streaming NDJSON Q&A (single-PDF or All-PDFs scope) |

---

## 3. Recent Improvements on `fix/accurate-spec-report`

- **`a5183d2` – `9da1540`:** Replaced fragile LLM table parsing with PyMuPDF coordinate extraction (`_extract_grade_specs_by_coords`), added transposed-table clustering for ASTM A 312 Page 4 (`TP348`), and aligned the A4 `.docx` layout.
- **`d99e3de`:** Redesigned frontend into a ChatGPT-style workspace with collapsible sidebar, Knowledge Base refresh, `Indexed`/`Re-indexed` status badges, and `localStorage` session persistence.
- **`e50ad4b`:** Added cross-PDF `"All PDFs"` chat retrieval, grade-identifier boosting, chunk deduplication, header-only table filtering, and strict citation/grounding rules in `/chat-stream`.
- **`48538ca` + latest updates:** Added `source_pages` tracking across all report sections, resolved `TP348` Columbium (`Note I`) & Tantalum (`0.10% max`) in `Others`, fixed `Cr` Page 4 attribution, deduplicated repeated standard/edition strings in `Code`, and moved superscript footnotes + per-table legends into the UI while keeping `.docx` exports clean.

---

## 4. Verification Status

- `python -m py_compile backend/main.py backend/docx_report.py`: passes with exit code `0`.
- `npm --prefix frontend run build`: passes cleanly (`vite build`).
- Verified against `A 312 _ A 312M _ 01  ;QTMXMI0WMUE_.pdf` (`TP348` and `TP304`) for `Others` (`Cb: 10x C min, 1.00% max (Note I); Ta: 0.10% max`), `Cr` page attribution (`source_page == 4`), `Code` header deduplication, and clean `.docx` generation without inline superscripts.

---

## 5. Known Limitations & Recommended Next Steps

1. **Test Coverage:** Add a dedicated `pytest` suite covering coordinate table extraction, `_verify_report_against_chunks`, `/chat-stream` retrieval filters, and `.docx` generation so regressions are caught automatically in CI.
2. **Database Migrations:** Formalize `material_documents` and `document_chunks` schema management with Alembic rather than runtime `_ensure_chunk_schema()` checks.
3. **Optional Web Equivalents:** Web enrichment (`ddgs`) is currently excluded from Section 6 unless verified in the source PDF; if international equivalents are needed offline, consider indexing a local cross-reference standards table in PostgreSQL.
4. **Streaming Citation Post-Check:** Add a lightweight server-side guard or UI badge if an Ollama response references a page number not present in `deduped_sources`.
