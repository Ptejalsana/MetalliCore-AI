# MetalliCore-AI

**Offline-first Metallurgical & Engineering Specification Intelligence (RAG Q&A + Grounded Grade Spec Report & `.docx` Generator)**

MetalliCore-AI lets metallurgists and engineers upload technical PDF standards (such as ASTM A 312/A 312M, structural steel test reports, or alloy datasheets), ask grounded questions across a single PDF or the entire knowledge base, generate structured 6-section material specification reports for any grade (e.g., `TP304`, `TP348`, `A36`), inspect exact PDF page citations in the UI, and export clean, CMTI-formatted `.docx` documents.

---

## Key Capabilities

- **PDF Standards Ingestion & Hybrid Indexing:** Parses native PDFs with PyMuPDF (`pymupdf`) and scanned pages with Docling (`docling`), splits long tables cleanly by row, preserves parent/child chunks, and stores `BAAI/bge-small-en-v1.5` (384-dim) embeddings in PostgreSQL + `pgvector` alongside full-text search indexes.
- **Single-PDF & Cross-PDF RAG Chat (`/chat-stream`):**
  - Supports searching **a selected PDF** or **All PDFs (Knowledge Base)**.
  - Combines `pgvector` cosine similarity, PostgreSQL full-text search (`websearch_to_tsquery`), Reciprocal Rank Fusion (RRF), and grade/standard identifier boosting (`A36` / `A 36`, `A325`, `TP348`, `TP304`) with per-page diversity and near-duplicate filtering.
  - Streams grounded answers from local Ollama (`llama3.2`) with clickable `[filename — Page N]` source excerpt pills.
- **Deterministic Coordinate-Based Spec Extraction (`/documents/{id}/report`):**
  - Uses PyMuPDF word-coordinate `(x, y)` table extraction (`_extract_grade_specs_by_coords`) for **Chemical Composition** and **Mechanical Properties** (supporting both horizontal tables and 90°-transposed multi-grade ASTM tables, hyphenated headers, and table footnote limits such as `TP348` Columbium Note `I` and Tantalum `0.10% max`).
  - Uses focused local LLM extraction + regex fallbacks for **Scope**, **Metallurgical Properties (`5.1`–`5.8`)**, and **PDF-grounded Equivalent Specifications**, with strict out-of-document grade guards and per-item verification (`_verify_report_against_chunks`).
- **Hybrid Citation Design (UI Traceability vs. Clean `.docx` Export):**
  - **In the UI:** Every section (`Scope`, `Chemical Composition`, `Mechanical Properties`, `Metallurgical Properties`, `Equivalent Specifications`) attaches lowercase superscript markers (`a`, `b`, `c`, `d`...) and renders a compact per-table PDF page footnote legend directly underneath each table, plus a `Page` column.
  - **In the exported `.docx`:** Keeps the 6-section CMTI A4 layout (double-line page border, Times New Roman, merged `Code`/`Colour` cells, 10-column element matrix, 8-clause metallurgical table) clean without inline superscript clutter, followed by an `APPENDIX: SOURCE VERIFICATION SUMMARY` table.

---

## System Architecture

### ASCII Flow

```text
+-----------------------------------------------------------------------------------+
|                              FRONTEND (React + Vite)                              |
|  - Collapsible 260px Sidebar: Knowledge Base (All PDFs / Single PDF), Upload,     |
|    Re-index status badges, Chat History (localStorage)                            |
|  - Centered Chat & Spec Report Workspace: FormattedMarkdown + <sup>a</sup>        |
|    per-table PDF page legends, clickable Page Reference pills, .DOCX download     |
+-----------------------------------------+-----------------------------------------+
                                          | HTTP / NDJSON Stream (127.0.0.1:8000)
                                          v
+-----------------------------------------------------------------------------------+
|                            BACKEND (FastAPI - main.py)                            |
|                                                                                   |
|  [1] Ingestion (/upload-pdf, /documents/{id}/reindex)                             |
|      PyMuPDF + Docling (OCR) -> Parent/Child Chunks -> BAAI/bge-small-en-v1.5     |
|      -> PostgreSQL (material_documents + document_chunks + pgvector)              |
|                                                                                   |
|  [2] Chat Q&A (/chat-stream)                                                      |
|      Single PDF (retrieve_adaptive_context) OR All PDFs (retrieve_cross_document) |
|      + Grade Boosting -> Dedupe & Header-Only Filter -> Local Ollama (llama3.2)   |
|                                                                                   |
|  [3] Grade Spec Report (/documents/{id}/report & /report/docx)                    |
|      _extract_grade_specs_by_coords (Chem/Mech) + Grounded Qualitative Call       |
|      -> _verify_report_against_chunks (source_page / source_pages)                |
|      -> JSON to UI (renders <sup> + table legends)                                |
|      -> build_cmti_spec_docx (docx_report.py) -> Clean A4 .DOCX + Appendix        |
+-----------------------------------------------------------------------------------+
```

### Mermaid Flow

```mermaid
flowchart TD
    User["Engineer / User (Browser UI)"] -->|Upload PDF| Upload["POST /upload-pdf"]
    Upload --> Parse["PyMuPDF + Docling OCR + Table Splitter"]
    Parse --> Embed["BAAI/bge-small-en-v1.5 Embeddings"]
    Embed --> DB[("PostgreSQL + pgvector")]

    User -->|Chat Q&A: Single or All PDFs| Chat["POST /chat-stream"]
    Chat --> Retrieve["RRF Hybrid + Grade Boosting + Dedupe"]
    DB --> Retrieve
    Retrieve --> Ollama["Local Ollama (llama3.2)"]
    Ollama -->|NDJSON Tokens + Sources| User

    User -->|Generate Grade Spec Report| Report["POST /documents/{id}/report"]
    Report --> Coords["Coordinate Extractor (_extract_grade_specs_by_coords)"]
    Report --> Qual["PDF Qualitative Extractor + Fallbacks"]
    DB --> Qual
    Coords --> Verify["_verify_report_against_chunks (source_page / source_pages)"]
    Qual --> Verify
    Verify -->|Verified JSON| UIView["UI Markdown Tables + Superscripts + Legends"]
    Verify -->|POST /documents/{id}/report/docx| Docx["build_cmti_spec_docx (docx_report.py)"]
    Docx -->|Clean A4 .DOCX + Verification Appendix| User
```

---

## Repository Structure

```text
MetalliCore-AI/
├── README.md                          # Project overview, architecture, and setup guide
├── docs/
│   ├── MY_WALKTHROUGH_NOTES.md        # Plain-English code walkthrough & 3-min demo script
│   └── MENTOR_TECHNICAL_OVERVIEW.md   # Technical architecture, branch changes & verification
├── backend/
│   ├── main.py                        # FastAPI app, PDF ingestion, RAG, report APIs & verifier
│   ├── docx_report.py                 # Clean A4 CMTI-style .docx generator
│   ├── database.py                    # SQLAlchemy PostgreSQL engine & connection check
│   ├── pdf_processor.py               # Legacy/auxiliary PDF helper module
│   ├── services/                      # Modular service helpers (chunking, embedding, vector_search, rag_service, chatbot, material_extraction, pdf_processor)
│   ├── check_db.py                    # DB connectivity diagnostic script
│   ├── check_sqlalchemy.py            # SQLAlchemy sanity check script
│   ├── requirements.txt               # Python dependencies
│   ├── .env                           # Local DB/Ollama configuration (not committed)
│   └── uploads/                       # Stored uploaded PDFs
└── frontend/
    ├── package.json                   # Vite + React 19 configuration
    ├── index.html
    └── src/
        ├── App.jsx                    # ChatGPT-style UI, Knowledge Base, Markdown + superscripts
        ├── index.css                  # Light/dark themes, layout, table & .mc-sup styles
        ├── App.css
        └── main.jsx
```

---

## Hybrid Citation Design

| Surface | Citation Behavior | Purpose |
|---|---|---|
| **UI Chat Q&A** | Clickable `[filename — Page N]` / `Page N · filename` pills with expandable source excerpts | Verify every streamed claim directly against the retrieved PDF text |
| **UI Grade Spec View** | Continuous lowercase superscripts (`a`, `b`, `c`...) on Scope, Chemical, Mechanical, Metallurgical, and Equivalent entries + `Page` column + compact legend under every table | Instant per-field PDF page traceability in the browser |
| **Exported `.DOCX`** | Clean 6-section CMTI specification tables without inline superscript clutter, plus `APPENDIX: SOURCE VERIFICATION SUMMARY` at the end | Executive/printable engineering specification ready for distribution |

---

## Local Setup & Run Commands

### Prerequisites
- Python 3.11+ (virtual environment at `backend/venv`)
- Node.js 18+ and `npm`
- PostgreSQL running locally (`127.0.0.1:5432`) with `pgvector` extension (optional; falls back gracefully if unavailable)
- Local [Ollama](https://ollama.com/) running on `127.0.0.1:11434` with `llama3.2` pulled (`ollama pull llama3.2`)

### Environment Variables (`backend/.env`)

| Variable | Required | Default | Description |
|---|---|---|---|
| `DB_USER` | Yes | — | PostgreSQL username |
| `DB_PASSWORD` | Yes | — | PostgreSQL password |
| `DB_NAME` | Yes | — | PostgreSQL database name |
| `DB_PORT` | No | `5432` | PostgreSQL port (`DB_HOST` is `127.0.0.1`) |
| `OLLAMA_HOST` | No | `http://127.0.0.1:11434` | Local Ollama server URL |
| `OLLAMA_MODEL` | No | `llama3.2` | Default Ollama model |

### Start Backend

```powershell
cd c:\MetalliCore-AI\backend
.\venv\Scripts\activate
pip install -r requirements.txt
uvicorn main:app --host 127.0.0.1 --port 8000 --reload
```

### Start Frontend

```powershell
cd c:\MetalliCore-AI\frontend
npm install
npm run dev
```

Open the Vite URL (typically `http://localhost:5173`) in your browser.
