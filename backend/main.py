import os
import re
import time
import json
import uuid
import hashlib
import traceback
import urllib.request
import urllib.error
from contextlib import asynccontextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import List, Dict, Any, Optional, Union

import pymupdf
import httpx
from fastapi import FastAPI, UploadFile, File, HTTPException, Body
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, StreamingResponse
from pydantic import BaseModel, Field
from sqlalchemy import text

from database import engine, test_connection
from docx_report import build_cmti_spec_docx

OLLAMA_HOST = os.getenv("OLLAMA_HOST", "http://127.0.0.1:11434")
PREFERRED_MODEL = "llama3.2"
OLLAMA_MODEL = os.getenv("OLLAMA_MODEL", PREFERRED_MODEL)
SUMMARY_MAX_CHARS = 4500
REPORT_MAX_CHARS = 5000
OLLAMA_TIMEOUT_SECONDS = 300.0
EMBEDDING_MODEL_NAME = "BAAI/bge-small-en-v1.5"
EMBEDDING_DIM = 384
_DOCLING_CONVERTER = None
_EMBEDDING_MODEL = None
_EMBEDDING_MODEL_CHECKED = False
_CHUNK_SCHEMA_ENSURED = False
_HAS_PGVECTOR = False


def _get_docling_converter():
    """Lazy-init Docling converter ONLY as fallback for scanned pages (<40 chars selectable text)."""
    global _DOCLING_CONVERTER
    if _DOCLING_CONVERTER is None:
        from docling.document_converter import DocumentConverter, PdfFormatOption
        from docling.datamodel.base_models import InputFormat
        from docling.datamodel.pipeline_options import PdfPipelineOptions

        pipeline_options = PdfPipelineOptions(
            do_table_structure=True,
            do_ocr=True,
        )
        _DOCLING_CONVERTER = DocumentConverter(
            format_options={
                InputFormat.PDF: PdfFormatOption(pipeline_options=pipeline_options)
            }
        )
    return _DOCLING_CONVERTER


def _get_embedding_model():
    """Load BAAI/bge-small-en-v1.5 once at startup (offline-safe)."""
    global _EMBEDDING_MODEL, _EMBEDDING_MODEL_CHECKED
    if not _EMBEDDING_MODEL_CHECKED:
        _EMBEDDING_MODEL_CHECKED = True
        try:
            from sentence_transformers import SentenceTransformer

            try:
                _EMBEDDING_MODEL = SentenceTransformer(EMBEDDING_MODEL_NAME, local_files_only=True)
            except Exception:
                _EMBEDDING_MODEL = SentenceTransformer(EMBEDDING_MODEL_NAME)
        except Exception as exc:
            print(f"{EMBEDDING_MODEL_NAME} unavailable, skipping embeddings: {exc}")
            _EMBEDDING_MODEL = None
    return _EMBEDDING_MODEL


def _embed_texts(texts: List[str]) -> List[Optional[List[float]]]:
    if not texts:
        return []
    model = _get_embedding_model()
    if model is None:
        return [None] * len(texts)
    try:
        vectors = model.encode(
            texts,
            batch_size=64,
            normalize_embeddings=True,
            show_progress_bar=False,
        )
        return [v.tolist() for v in vectors]
    except Exception as exc:
        print(f"Embedding generation failed: {exc}")
        return [None] * len(texts)


def _ensure_chunk_schema() -> None:
    """Ensure parent_text, chunk_text, embedding(384) columns and GIN FTS index exist."""
    global _CHUNK_SCHEMA_ENSURED, _HAS_PGVECTOR
    if _CHUNK_SCHEMA_ENSURED:
        return

    try:
        with engine.begin() as conn:
            conn.execute(text("CREATE EXTENSION IF NOT EXISTS vector"))
        _HAS_PGVECTOR = True
    except Exception:
        _HAS_PGVECTOR = False

    with engine.begin() as conn:
        conn.execute(text("ALTER TABLE document_chunks ADD COLUMN IF NOT EXISTS parent_text TEXT"))
        conn.execute(text("ALTER TABLE document_chunks ADD COLUMN IF NOT EXISTS chunk_text TEXT"))
        if _HAS_PGVECTOR:
            conn.execute(text(f"ALTER TABLE document_chunks ADD COLUMN IF NOT EXISTS embedding vector({EMBEDDING_DIM})"))
        else:
            conn.execute(text("ALTER TABLE document_chunks ADD COLUMN IF NOT EXISTS embedding DOUBLE PRECISION[]"))
        conn.execute(
            text("""
                CREATE INDEX IF NOT EXISTS idx_chunks_chunk_text_fts
                ON document_chunks USING GIN (to_tsvector('english', COALESCE(chunk_text, content)))
            """)
        )
    _CHUNK_SCHEMA_ENSURED = True


def get_local_ollama_status() -> Dict[str, Any]:
    """Checks local Ollama server (127.0.0.1:11434) and auto-detects installed offline models."""
    try:
        req = urllib.request.Request(f"{OLLAMA_HOST}/api/tags", method="GET")
        with urllib.request.urlopen(req, timeout=3) as resp:
            data = json.loads(resp.read().decode("utf-8"))
            models = [m["name"] for m in data.get("models", [])]
            chosen = next(
                (m for m in models if m.startswith(OLLAMA_MODEL)),
                models[0] if models else OLLAMA_MODEL,
            )
            return {"running": True, "models": models, "active_model": chosen}
    except Exception as exc:
        return {"running": False, "models": [], "active_model": OLLAMA_MODEL, "error": str(exc)}


def _trim_parent_text(text_val: str, max_chars: int = 2200) -> str:
    if not text_val or len(text_val) <= max_chars:
        return text_val
    cut = text_val.rfind("\n", 0, max_chars)
    if cut < max_chars // 2:
        cut = max_chars
    return text_val[:cut].strip()


def _format_active_heading(heading_stack: List[tuple[int, str]], caption: Optional[str] = None) -> str:
    parts = [h for _, h in heading_stack if h]
    if caption and caption not in parts:
        parts.append(caption)
    return " > ".join(parts) if parts else "General"


def _expand_raw_table_rows(raw_table: List[List[Any]]) -> List[List[str]]:
    """Expand stacked multi-line cells in PyMuPDF table rows into aligned 1-line rows."""
    cleaned_rows: List[List[str]] = []
    for row_idx, row in enumerate(raw_table or []):
        cell_lines = [
            [" ".join(ln.split()) for ln in str(cell or "").splitlines() if ln.strip()]
            for cell in row
        ]
        max_lines = max((len(cl) for cl in cell_lines), default=0)
        if max_lines == 0:
            continue

        multi_line_cols = sum(1 for cl in cell_lines if len(cl) > 1)
        if row_idx > 0 and max_lines > 1 and (multi_line_cols >= 2 or max_lines >= 3):
            for line_idx in range(max_lines):
                expanded_cells = [
                    cl[line_idx] if line_idx < len(cl) else ""
                    for cl in cell_lines
                ]
                if any(expanded_cells):
                    cleaned_rows.append(expanded_cells)
        else:
            single_row = [" ".join(cl) for cl in cell_lines]
            if any(single_row):
                cleaned_rows.append(single_row)

    if not cleaned_rows:
        return []
    num_cols = max(len(r) for r in cleaned_rows)
    return [r + [""] * (num_cols - len(r)) for r in cleaned_rows]


def _table_to_markdown(raw_table: List[List[Any]]) -> str:
    """Convert PyMuPDF extracted table matrix into a clean row-aligned Markdown pipe table."""
    padded = _expand_raw_table_rows(raw_table)
    if not padded:
        return ""
    num_cols = len(padded[0])
    if num_cols == 0:
        return ""

    header = "| " + " | ".join(padded[0]) + " |"
    separator = "| " + " | ".join(["---"] * num_cols) + " |"
    body = ["| " + " | ".join(r) + " |" for r in padded[1:]]
    return "\n".join([header, separator] + body)


CANONICAL_CHEM_ORDER = ["C", "Si", "Mn", "P", "S", "Cr", "Ni", "Mo", "Others"]

_CHEM_HEADER_ALIASES = {
    "carbon": "C",
    "c": "C",
    "silicon": "Si",
    "si": "Si",
    "manganese": "Mn",
    "mn": "Mn",
    "phosphorus": "P",
    "phosphorous": "P",
    "p": "P",
    "sulfur": "S",
    "sulphur": "S",
    "s": "S",
    "chromium": "Cr",
    "cr": "Cr",
    "nickel": "Ni",
    "ni": "Ni",
    "molybdenum": "Mo",
    "mo": "Mo",
}

_EXTRA_CHEM_TOKENS = {
    "nitrogen": "N",
    "n": "N",
    "titanium": "Ti",
    "ti": "Ti",
    "columbium": "Cb",
    "cb": "Cb",
    "niobium": "Nb",
    "nb": "Nb",
    "copper": "Cu",
    "cu": "Cu",
    "vanadium": "V",
    "v": "V",
    "tungsten": "W",
    "w": "W",
    "aluminum": "Al",
    "aluminium": "Al",
    "al": "Al",
    "boron": "B",
    "b": "B",
    "tantalum": "Ta",
    "tanta": "Ta",
    "ta": "Ta",
    "others": "Others",
    "other": "Others",
}


def _resolve_chem_footnote_limit(val_str: str, page_text: str, extra_sym: str) -> str:
    """Resolve single-letter table footnote markers (e.g. 'I' for Columbium in TP348) from page text."""
    v = (val_str or "").strip()
    if not re.fullmatch(r"[A-Z]", v) or not page_text:
        return ""
    for m_fn in re.finditer(
        rf"(?m)^\s*{v}\s+([^\n]+(?:\n(?![A-Z]\s+)[^\n]+){{0,2}})",
        page_text,
    ):
        fn_txt = " ".join(m_fn.group(1).split()).strip()
        # Skip table ellipsis/dot lines (e.g. "I . . . . . .") and match real prose footnotes
        if len(re.findall(r"[A-Za-z]{3,}", fn_txt)) < 3:
            continue
        low = fn_txt.lower()
        if "columbium" in low or "niobium" in low or extra_sym in {"Cb", "Nb"}:
            if ("ten times" in low or "10 times" in low or "10x" in low) and "1.00" in low:
                return f"{extra_sym}: 10x C min, 1.00% max (Note {v})"
            if ("eight times" in low or "8 times" in low) and ("1.0" in low or "1.00" in low):
                return f"{extra_sym}: 8x C min, 1.0% max (Note {v})"
        return f"{extra_sym}: {fn_txt[:80]} (Note {v})"
    return ""


def _parse_chem_cell(cell_val: str) -> tuple[str, str]:
    """Parse a chemical limit cell into (min_val, max_val) using '—' for absent bounds."""
    raw = " ".join((cell_val or "").split()).strip()
    if not raw or raw in {"-", "—", "–", "...", "…", "N/A", "n/a"}:
        return "—", "—"

    # Range like 18.0-20.0, 18.0–20.0, 18.0 to 20.0
    m_range = re.search(r"(\d+(?:\.\d+)?)\s*(?:-|–|—|to)\s*(\d+(?:\.\d+)?)", raw, re.IGNORECASE)
    if m_range:
        return m_range.group(1), m_range.group(2)

    m_min = re.search(r"(\d+(?:\.\d+)?)\s*min\b", raw, re.IGNORECASE)
    if m_min:
        return m_min.group(1), "—"

    m_single = re.search(r"(\d+(?:\.\d+)?)", raw)
    if m_single:
        return "—", m_single.group(1)

    return "—", "—"


def _map_chem_columns(header_row: List[str]) -> Dict[int, str]:
    col_map: Dict[int, str] = {}
    for idx, h in enumerate(header_row):
        low = h.lower()
        tokens = re.findall(r"[a-z]+", low)
        mapped = None
        for tok in tokens:
            if tok in _CHEM_HEADER_ALIASES:
                mapped = _CHEM_HEADER_ALIASES[tok]
                break
        if mapped is None:
            for tok in tokens:
                if tok in _EXTRA_CHEM_TOKENS:
                    mapped = f"EXTRA:{_EXTRA_CHEM_TOKENS[tok]}"
                    break
        if mapped:
            col_map[idx] = mapped
    return col_map


def _map_mech_columns(header_row: List[str]) -> Dict[str, int]:
    mech_map: Dict[str, int] = {}
    for idx, h in enumerate(header_row):
        low = h.lower()
        if "tensile" in low and "tensile" not in mech_map:
            mech_map["tensile"] = idx
        elif "yield" in low and "yield" not in mech_map:
            mech_map["yield"] = idx
        elif "elongation" in low and "elongation" not in mech_map:
            mech_map["elongation"] = idx
        elif "hardness" in low and "hardness" not in mech_map:
            mech_map["hardness"] = idx
    return mech_map


def _select_grade_row(
    rows_with_pages: List[tuple[int, List[str]]], target_grade: str
) -> Optional[tuple[int, List[str]]]:
    if not rows_with_pages:
        return None
    if target_grade and target_grade.strip():
        toks = [t.lower() for t in re.findall(r"[A-Za-z0-9\-]+", target_grade) if len(t) >= 2]
        for pg, row in rows_with_pages:
            row_str = " ".join(row).lower()
            if any(tok in row_str for tok in toks):
                return pg, row
    # Default flagship on multi-grade ASTM A312: TP304 / S30400
    for pg, row in rows_with_pages:
        row_str = " ".join(row).lower()
        if "tp304" in row_str or "s30400" in row_str:
            return pg, row
    # Otherwise pick the most complete data row (most numeric cells), never an incomplete stub row
    best_pair = None
    best_num_count = 0
    for pg, row in rows_with_pages:
        num_count = sum(1 for c in row if re.search(r"\d", c))
        if num_count > best_num_count:
            best_num_count = num_count
            best_pair = (pg, row)
    return best_pair or rows_with_pages[0]


def _parse_mech_value(cell_val: str, header_hint: str) -> tuple[str, str, str]:
    """Parse a mechanical cell (e.g., '75 [515]' or '850-1000') into (min_val, max_val, unit)."""
    raw = " ".join((cell_val or "").split()).strip()
    if not raw or raw in {"-", "—", "–", "...", "…"}:
        return "", "", ""

    # Dual ksi [MPa] format like "75 [515]" or "75 (515)"
    m_dual = re.match(r"^(\d+(?:\.\d+)?)\s*[\[\(]\s*(\d+(?:\.\d+)?)\s*[\]\)]$", raw)
    if m_dual:
        return f"{m_dual.group(1)} ksi [{m_dual.group(2)} MPa]", "—", ""

    m_range = re.search(r"(\d+(?:\.\d+)?)\s*(?:-|–|—|to)\s*(\d+(?:\.\d+)?)", raw, re.IGNORECASE)
    unit = ""
    h_low = (header_hint or "").lower()
    if "mpa" in raw.lower() or "mpa" in h_low:
        unit = "MPa"
    elif "ksi" in raw.lower() or "ksi" in h_low:
        unit = "ksi"
    elif "hbs" in raw.lower() or "hbs" in h_low:
        unit = "HBS"
    elif "hb" in raw.lower() or "hb" in h_low:
        unit = "HB"
    elif "hrc" in raw.lower() or "hrc" in h_low:
        unit = "HRC"
    elif "%" in raw or "%" in h_low or "elongation" in h_low:
        unit = "%"

    if m_range:
        return m_range.group(1), m_range.group(2), unit

    m_num = re.search(r"(\d+(?:\.\d+)?)", raw)
    if m_num:
        return m_num.group(1), "—", unit
    return raw, "—", unit


def _group_words_into_rows(words: List[tuple], y_tol: float = 3.0) -> List[List[tuple]]:
    """Group PyMuPDF get_text('words') tuples into horizontal rows within y_tol points."""
    if not words:
        return []
    sorted_w = sorted(words, key=lambda w: (w[1], w[0]))
    rows: List[List[tuple]] = []
    current_row: List[tuple] = [sorted_w[0]]
    current_y = sorted_w[0][1]

    for w in sorted_w[1:]:
        if abs(w[1] - current_y) <= y_tol:
            current_row.append(w)
        else:
            current_row.sort(key=lambda item: item[0])
            rows.append(current_row)
            current_row = [w]
            current_y = w[1]

    if current_row:
        current_row.sort(key=lambda item: item[0])
        rows.append(current_row)
    return rows


def _is_valid_grade_code(token: str) -> bool:
    """Reject specimen/heat IDs, report codes (NIST/NCSTAR), trailing-hyphen fragments, and 1-char tokens."""
    t = re.sub(r"[,:;]+$", "", (token or "").strip())
    if len(t) < 2 or t.endswith("-") or t.endswith("/"):
        return False
    if re.match(r"^\d+(?:\.\d+)?$", t):
        return False
    if re.match(r"^[A-Z]\d{2,4}[A-Z]?-\w*", t):
        return False
    if re.match(r"^(?:NIST|NCSTAR|ASTM|ASME|TABLE|FIGURE|PAGE|SECTION|CLAUSE)\b", t, re.IGNORECASE):
        return False
    return True


_GRADE_ALIAS_MAP: Dict[str, str] = {
    "tp304": "S30400", "s30400": "TP304",
    "tp304l": "S30403", "s30403": "TP304L",
    "tp316": "S31600", "s31600": "TP316",
    "tp316l": "S31603", "s31603": "TP316L",
    "817m40": "EN24 4340", "en24": "817M40 4340", "4340": "817M40 EN24",
}


def _expand_grade_hint(grade_hint: str) -> str:
    if not grade_hint or not grade_hint.strip():
        return ""
    extra: List[str] = []
    for tok in re.findall(r"[A-Za-z0-9][A-Za-z0-9\-/]*", grade_hint):
        al = _GRADE_ALIAS_MAP.get(tok.lower())
        if al:
            extra.append(al)
    return " ".join([grade_hint.strip()] + extra).strip()


def _build_grade_patterns(grade_hint: str) -> List[re.Pattern]:
    """Build strict word-boundary regexes normalized across spaces/hyphens (e.g. A325 == A 325, TP304 != TP304H)."""
    if not grade_hint or not grade_hint.strip():
        return []
    # Rejoin spaced letter+digit grade tokens like 'A 36' or 'A 325' before splitting
    norm_hint = re.sub(r"\b([A-Za-z]{1,4})\s+(\d{2,5}[A-Za-z]?)\b", r"\1\2", grade_hint.strip())
    toks = [t for t in re.findall(r"[A-Za-z0-9][A-Za-z0-9\-/]*", norm_hint) if len(t) >= 2]
    pats: List[re.Pattern] = []
    for t in toks:
        m_ld = re.match(r"^([A-Za-z]+)(\d+[A-Za-z0-9]*)$", t)
        if m_ld:
            pats.append(
                re.compile(
                    rf"(?<![A-Za-z0-9]){re.escape(m_ld.group(1))}[\s\-]?{re.escape(m_ld.group(2))}(?![A-Za-z0-9])",
                    re.IGNORECASE,
                )
            )
        else:
            pats.append(re.compile(rf"(?<![A-Za-z0-9]){re.escape(t)}(?![A-Za-z0-9])", re.IGNORECASE))
    return pats


def _merge_hyphenated_words(words: List[tuple]) -> List[tuple]:
    """Merge hyphen-wrapped header/label words (e.g. 'Manga-' + 'nese') into single tokens."""
    if not words:
        return []
    used: set[int] = set()
    merged: List[tuple] = []
    for i, w in enumerate(words):
        if i in used:
            continue
        txt = str(w[4]).strip()
        if txt.endswith("-") and len(txt) >= 3 and txt[:-1].isalpha():
            best_j = None
            best_dist = 1e9
            for j, w2 in enumerate(words):
                if j == i or j in used:
                    continue
                t2 = str(w2[4]).strip()
                if not t2 or not re.match(r"^[A-Za-z]+$", t2):
                    continue
                dx = abs(w2[0] - w[0])
                dy = w2[1] - w[1]
                if dx <= 20.0 and -4.0 <= dy <= 16.0:
                    dist = dx + abs(dy)
                    if dist < best_dist:
                        best_dist = dist
                        best_j = j
            if best_j is not None:
                w2 = words[best_j]
                used.add(best_j)
                merged.append((
                    min(w[0], w2[0]),
                    min(w[1], w2[1]),
                    max(w[2], w2[2]),
                    max(w[3], w2[3]),
                    txt[:-1] + str(w2[4]).strip(),
                    w[5], w[6], w[7],
                ))
                continue
        merged.append(w)
    return merged


def _match_chem_token(raw_tok: str) -> Optional[str]:
    """Match an element header token (stripping trailing footnote letters like 'NitrogenC')."""
    if not raw_tok or any(ch.isdigit() for ch in raw_tok):
        return None
    clean = re.sub(r"[^A-Za-z]", "", raw_tok or "")
    if not clean:
        return None
    low = clean.lower()
    if low in _CHEM_HEADER_ALIASES:
        return _CHEM_HEADER_ALIASES[low]
    if low in _EXTRA_CHEM_TOKENS:
        return f"EXTRA:{_EXTRA_CHEM_TOKENS[low]}"
    if low.startswith("tanta"):
        return "EXTRA:Ta"
    if len(clean) >= 4 and clean[-1].isupper():
        low_trim = clean[:-1].lower()
        if low_trim in _CHEM_HEADER_ALIASES:
            return _CHEM_HEADER_ALIASES[low_trim]
        if low_trim in _EXTRA_CHEM_TOKENS:
            return f"EXTRA:{_EXTRA_CHEM_TOKENS[low_trim]}"
    return None


def _extract_grade_specs_by_coords(pdf_path: str, target_grade: str = "") -> Dict[str, Any]:
    """Coordinate-based word-grid table extractor supporting both standard and 90°-transposed tables."""
    grade_pats = _build_grade_patterns(target_grade)
    default_pats = _build_grade_patterns("TP304 S30400")

    def _matches_any(text: str, pats: List[re.Pattern]) -> bool:
        return any(p.search(text) for p in pats)

    matched_grade_name = ""
    matched_uns_code = ""
    covered_grades: List[str] = []
    chemical_composition: List[Dict[str, Any]] = []
    mechanical_properties: List[Dict[str, Any]] = []

    # Fallback accumulators for horizontal multi-page tables
    active_chem_cols: List[tuple[float, str]] = []
    horiz_chem_rows: List[tuple[int, List[tuple]]] = []

    active_mech_cols: Dict[str, float] = {}
    mech_x_min: float = 165.0
    mech_x_max: float = 310.0
    mech_page_candidates: List[tuple[int, float, float, float, Dict[str, float], List[tuple], List[List[tuple]]]] = []

    with pymupdf.open(pdf_path) as doc:
        for page_idx in range(len(doc)):
            page_no = page_idx + 1
            page = doc[page_idx]
            raw_words = page.get_text("words") or []
            if not raw_words:
                continue
            words = _merge_hyphenated_words(raw_words)
            rows = _group_words_into_rows(words, y_tol=3.0)

            # --- A. Detect Chemical Elements on this page ---
            elem_tokens: List[tuple[float, float, str, tuple]] = []
            for w in words:
                key = _match_chem_token(str(w[4]))
                if key:
                    elem_tokens.append(((w[0] + w[2]) / 2.0, (w[1] + w[3]) / 2.0, key, w))

            distinct_elems = {k for _, _, k, _ in elem_tokens}
            if len(distinct_elems) >= 4 and not chemical_composition:
                # Filter to full-word capitalized element labels if >= 4 exist (avoids lowercase footnote words like 'carbon'/'nickel')
                full_word_elems = [et for et in elem_tokens if len(re.sub(r"[^A-Za-z]", "", str(et[3][4]))) >= 4]
                cap_elems = [et for et in full_word_elems if str(et[3][4])[:1].isupper()]
                cluster_pool = cap_elems if len(cap_elems) >= 4 else (full_word_elems if len(full_word_elems) >= 4 else elem_tokens)

                # Cluster element labels by x0 (+-25pt) so footnote prose on the right does not break transposed-table detection
                best_cluster: List[tuple[float, float, str, tuple]] = []
                for seed in cluster_pool:
                    sx0 = seed[3][0]
                    grp = [et for et in cluster_pool if abs(et[3][0] - sx0) <= 25.0]
                    if len({g[2] for g in grp}) > len({g[2] for g in best_cluster}):
                        best_cluster = grp
                check_elems = best_cluster if len({g[2] for g in best_cluster}) >= 4 else cluster_pool
                xs = [xc for xc, _, _, _ in check_elems]
                ys = [yc for _, yc, _, _ in check_elems]
                x_spread = max(xs) - min(xs)
                y_spread = max(ys) - min(ys)

                # Case 1: Transposed / 90°-Rotated Table (Elements stacked vertically on left, grades as columns along x)
                if y_spread > 120.0 and x_spread < 90.0:
                    elem_tokens = check_elems
                    max_elem_x = max(w[2] for _, _, _, w in elem_tokens)
                    grade_cand_words = [
                        w for w in words
                        if w[0] > max_elem_x + 5.0
                        and _is_valid_grade_code(str(w[4]))
                        and re.match(r"^(?:[A-Z]{1,4}\d{2,5}[A-Z0-9\-]*|[A-Z]\d{5})$", re.sub(r"[,:;]$", "", str(w[4]).strip()))
                    ]

                    chosen_word = None
                    if grade_pats:
                        for w in grade_cand_words:
                            if _matches_any(str(w[4]), grade_pats):
                                chosen_word = w
                                break
                    if chosen_word is None and not grade_pats:
                        for w in grade_cand_words:
                            if _matches_any(str(w[4]), default_pats):
                                chosen_word = w
                                break

                    if chosen_word is not None:
                        col_x0 = chosen_word[0]
                        col_words = [w for w in words if abs(w[0] - col_x0) <= 3.8]
                        # Identify Grade & UNS in this column
                        for cw in col_words:
                            ct = re.sub(r"[,:;]$", "", str(cw[4]).strip())
                            if re.match(r"^[A-Z]\d{5}$", ct) and not matched_uns_code:
                                matched_uns_code = ct
                            elif re.match(r"^(?:TP|S|EN|AISI|SS)\w*\d+", ct, re.IGNORECASE) and not re.match(r"^[A-Z]\d{5}$", ct):
                                if not matched_grade_name:
                                    matched_grade_name = ct
                        if not matched_grade_name:
                            matched_grade_name = re.sub(r"[,:;]$", "", str(chosen_word[4]).strip())

                        # Collect other grades near the chosen word's y-band
                        for w in grade_cand_words:
                            if abs(w[1] - chosen_word[1]) <= 20.0:
                                gt = re.sub(r"[,:;]$", "", str(w[4]).strip())
                                if gt not in covered_grades and gt != matched_grade_name:
                                    covered_grades.append(gt)

                        by_elem: Dict[str, tuple[str, str]] = {}
                        others_parts: List[str] = []
                        for _xc, ey, ekey, _ew in elem_tokens:
                            # Find closest word in col_words within +-12pt of element y
                            near = [cw for cw in col_words if abs(((cw[1] + cw[3]) / 2.0) - ey) <= 12.0]
                            if not near:
                                continue
                            best_w = min(near, key=lambda cw: abs(((cw[1] + cw[3]) / 2.0) - ey))
                            val_str = str(best_w[4]).strip()
                            mn, mx = _parse_chem_cell(val_str)
                            if ekey.startswith("EXTRA:"):
                                extra_sym = ekey.split(":", 1)[1]
                                if mn != "—" or mx != "—":
                                    if mn != "—" and mx != "—":
                                        others_parts.append(f"{extra_sym}: {mn}-{mx}")
                                    elif mx != "—":
                                        pct = "%" if extra_sym in {"Ta", "Cb", "Nb"} and "%" not in mx else ""
                                        others_parts.append(f"{extra_sym}: {mx}{pct} max")
                                    else:
                                        others_parts.append(f"{extra_sym}: {mn} min")
                                else:
                                    fn_limit = _resolve_chem_footnote_limit(val_str, page.get_text("text") or "", extra_sym)
                                    if fn_limit:
                                        others_parts.append(fn_limit)
                            elif ekey in CANONICAL_CHEM_ORDER and ekey not in by_elem:
                                if mn != "—" or mx != "—":
                                    by_elem[ekey] = (mn, mx)

                        if by_elem:
                            for elem in CANONICAL_CHEM_ORDER:
                                if elem == "Others":
                                    chemical_composition.append({
                                        "element": "Others",
                                        "min_val": "—",
                                        "max_val": "; ".join(others_parts) if others_parts else "—",
                                        "source_page": page_no,
                                    })
                                else:
                                    mn, mx = by_elem.get(elem, ("—", "—"))
                                    chemical_composition.append({
                                        "element": elem,
                                        "min_val": mn,
                                        "max_val": mx,
                                        "source_page": page_no,
                                    })

            # Case 2: Standard Horizontal Chemical Header Row
            for row in rows:
                row_texts = [str(w[4]).strip() for w in row]
                row_str_low = " ".join(row_texts).lower()

                chem_hits: List[tuple[float, str]] = []
                for w in row:
                    ckey = _match_chem_token(str(w[4]))
                    if ckey:
                        chem_hits.append(((w[0] + w[2]) / 2.0, ckey))

                if len(chem_hits) >= 3:
                    active_chem_cols = chem_hits
                    continue

                if active_chem_cols and any(re.search(r"\d+\.\d+", t) for t in row_texts):
                    horiz_chem_rows.append((page_no, row))

            # --- B. Detect Mechanical Table Header Band on this page ---
            for r_idx, row in enumerate(rows):
                row_str_low = " ".join(str(w[4]).strip().lower() for w in row)
                if not ("tensile" in row_str_low or ("yield" in row_str_low and "strength" in row_str_low) or "hardness" in row_str_low):
                    continue
                # Verify it's a real table header (check this row + next 2 rows within 28pt)
                band_words: List[tuple] = []
                base_y = row[0][1]
                for w in words:
                    if -5.0 <= (w[1] - base_y) <= 28.0:
                        band_words.append(w)
                band_low = " ".join(str(w[4]).lower() for w in band_words)
                if not any(kw in band_low for kw in ("ksi", "mpa", "strength", "hardness", "elongation", "yield")):
                    continue
                if "table" not in band_low and not any(u in band_low for u in ("ksi", "mpa", "hb", "hrc", "min", "max")):
                    continue

                new_mech_cols: Dict[str, float] = {}
                prop_x0s: List[float] = []
                prop_x1s: List[float] = []
                for w in band_words:
                    tok = re.sub(r"[^a-z]", "", str(w[4]).lower())
                    xc = (w[0] + w[2]) / 2.0
                    if tok == "tensile" and "tensile" not in new_mech_cols:
                        new_mech_cols["tensile"] = xc
                        prop_x0s.append(float(w[0]))
                        prop_x1s.append(float(w[2]))
                    elif tok == "yield" and "yield" not in new_mech_cols:
                        new_mech_cols["yield"] = xc
                        prop_x0s.append(float(w[0]))
                        prop_x1s.append(float(w[2]))
                    elif tok == "hardness" and "hardness" not in new_mech_cols:
                        new_mech_cols["hardness"] = xc
                        prop_x0s.append(float(w[0]))
                        prop_x1s.append(float(w[2]))
                    elif tok == "elongation" and "elongation" not in new_mech_cols:
                        new_mech_cols["elongation"] = xc

                if new_mech_cols and prop_x0s and (len(new_mech_cols) >= 2 or "table" in band_low):
                    mx_min = min(prop_x0s) - 14.0
                    mx_max = max(prop_x1s) + 65.0
                    mech_page_candidates.append((page_no, base_y, mx_min, mx_max, new_mech_cols, words, rows))
                    break

    # --- Fallback for Standard Horizontal Chemical Table (including Min/Max single-grade tables) ---
    if not chemical_composition and active_chem_cols and horiz_chem_rows:
        min_row = None
        max_row = None
        for pg, r in horiz_chem_rows:
            first_low = str(r[0][4]).strip().lower() if r else ""
            if first_low.startswith("min"):
                min_row = (pg, r)
            elif first_low.startswith("max"):
                max_row = (pg, r)

        if min_row or max_row:
            chem_pg = (min_row or max_row)[0]
            min_map: Dict[str, str] = {}
            max_map: Dict[str, str] = {}
            min_col_x = min(xc for xc, _ in active_chem_cols) - 22.0
            if min_row:
                for w in min_row[1]:
                    wx = (w[0] + w[2]) / 2.0
                    if wx < min_col_x:
                        continue
                    nearest_x, nearest_key = min(active_chem_cols, key=lambda col: abs(col[0] - wx))
                    if abs(nearest_x - wx) <= 55.0 and re.search(r"\d", str(w[4])):
                        min_map[nearest_key] = str(w[4]).strip()
            if max_row:
                for w in max_row[1]:
                    wx = (w[0] + w[2]) / 2.0
                    if wx < min_col_x:
                        continue
                    nearest_x, nearest_key = min(active_chem_cols, key=lambda col: abs(col[0] - wx))
                    if abs(nearest_x - wx) <= 55.0 and re.search(r"\d", str(w[4])):
                        max_map[nearest_key] = str(w[4]).strip()
            if min_map or max_map:
                for elem in CANONICAL_CHEM_ORDER:
                    chemical_composition.append({
                        "element": elem,
                        "min_val": min_map.get(elem, "—"),
                        "max_val": max_map.get(elem, "—"),
                        "source_page": chem_pg,
                    })
        else:
            # Multi-grade horizontal table
            chosen_chem = None
            pats_to_use = _build_grade_patterns(_expand_grade_hint(target_grade)) if grade_pats else default_pats
            for pg, r in horiz_chem_rows:
                row_txt = " ".join(str(w[4]) for w in r)
                # Never treat mechanical [MPa] rows (e.g. Table 4) as chemical composition rows
                if re.search(r"\[\s*\d+\s*\]", row_txt):
                    continue
                if _matches_any(row_txt, pats_to_use):
                    chosen_chem = (pg, r)
                    break

            if chosen_chem is not None:
                chem_pg, chem_row = chosen_chem
                min_col_x = min(xc for xc, _ in active_chem_cols) - 22.0
                if not matched_grade_name:
                    gtoks = [
                        str(w[4]).strip()
                        for w in chem_row
                        if w[0] < min_col_x and _is_valid_grade_code(str(w[4]).strip())
                    ]
                    if gtoks:
                        matched_grade_name = gtoks[0]

                by_elem: Dict[str, tuple[str, str]] = {}
                others_parts: List[str] = []
                for w in chem_row:
                    wx = (w[0] + w[2]) / 2.0
                    if wx < min_col_x:
                        continue
                    val_str = str(w[4]).strip()
                    if not (re.search(r"\d", val_str) or val_str in {"-", "—", "–"}):
                        continue
                    # Reject grade numbers (348, 34800), standard numbers, and mechanical strength integers (75, 515)
                    if re.match(r"^\d{2,}$", val_str) or _is_valid_grade_code(val_str):
                        continue
                    nearest_x, nearest_key = min(active_chem_cols, key=lambda col: abs(col[0] - wx))
                    if abs(nearest_x - wx) > 55.0:
                        continue
                    if nearest_key.startswith("EXTRA:"):
                        extra_sym = nearest_key.split(":", 1)[1]
                        mn, mx = _parse_chem_cell(val_str)
                        if mn != "—" or mx != "—":
                            others_parts.append(f"{extra_sym}: {mn}-{mx}" if (mn != "—" and mx != "—") else f"{extra_sym}: {mx if mx != '—' else mn}")
                    elif nearest_key in CANONICAL_CHEM_ORDER and nearest_key not in by_elem:
                        by_elem[nearest_key] = _parse_chem_cell(val_str)

                for elem in CANONICAL_CHEM_ORDER:
                    if elem == "Others":
                        chemical_composition.append({
                            "element": "Others",
                            "min_val": "—",
                            "max_val": "; ".join(others_parts) if others_parts else "—",
                            "source_page": chem_pg,
                        })
                    else:
                        mn, mx = by_elem.get(elem, ("—", "—"))
                        chemical_composition.append({
                            "element": elem,
                            "min_val": mn,
                            "max_val": mx,
                            "source_page": chem_pg,
                        })

    # --- Parse Mechanical Properties (strictly right of mx_min and left of mx_max) ---
    _GRADE_UNS_ALIASES: Dict[str, str] = {
        "tp304": "S30400", "s30400": "TP304",
        "tp304l": "S30403", "s30403": "TP304L",
        "tp316": "S31600", "s31600": "TP316",
        "tp316l": "S31603", "s31603": "TP316L",
    }
    alias_tokens: List[str] = []
    if target_grade:
        for tok in re.findall(r"[A-Za-z0-9][A-Za-z0-9\-/]*", target_grade):
            alias = _GRADE_UNS_ALIASES.get(tok.lower())
            if alias:
                alias_tokens.append(alias)
    if matched_grade_name:
        alias_tokens.append(matched_grade_name)
    if matched_uns_code:
        alias_tokens.append(matched_uns_code)
    combined_mech_hint = " ".join(
        p for p in [target_grade.strip(), " ".join(alias_tokens)] if p
    ).strip()
    pats_mech = _build_grade_patterns(combined_mech_hint) if combined_mech_hint else default_pats

    for mech_pg, header_y, mx_min, mx_max, cols_map, page_words, page_rows in mech_page_candidates:
        # Match any word/token in the left Grade/UNS columns (x < 220 & < mx_min)
        left_limit = min(mx_min, 220.0) if mx_min > 40.0 else mx_min
        matched_row = None
        for r in page_rows:
            if r[0][1] <= header_y + 10.0:
                continue
            left_words = [w for w in r if w[0] < left_limit]
            if any(_matches_any(str(w[4]).strip(), pats_mech) for w in left_words):
                matched_row = r
                break

        if matched_row is None and not grade_pats:
            # Only fall back to first data row when NO target_grade was specified
            for r in page_rows:
                if r[0][1] <= header_y + 10.0:
                    continue
                prop_txt = " ".join(str(w[4]).strip() for w in r if mx_min <= w[0] <= mx_max)
                if re.search(r"\d+(?:\.\d+)?\s*\[\s*\d+(?:\.\d+)?\s*\]", prop_txt):
                    matched_row = r
                    break

        if matched_row is None:
            continue

        row_y = sum(w[1] for w in matched_row) / len(matched_row)
        # Try exact row (+-4.5pt) first, then +-14pt vertical band for stacked Grade/UNS lines
        for y_band in (4.5, 14.0):
            band_prop_words = sorted(
                [
                    w for w in page_words
                    if abs(w[1] - row_y) <= y_band and mx_min <= w[0] <= mx_max
                ],
                key=lambda w: (round(w[1], 1), w[0]),
            )
            joined_vals = " ".join(str(w[4]).strip() for w in band_prop_words)
            bracket_matches = re.findall(r"(\d+(?:\.\d+)?)\s*\[\s*(\d+(?:\.\d+)?)\s*\]", joined_vals)
            if bracket_matches:
                t_ksi, t_mpa = bracket_matches[0]
                mechanical_properties.append({
                    "property_name": "Tensile Strength",
                    "min_val": f"{t_ksi} ksi [{t_mpa} MPa]",
                    "max_val": "—",
                    "unit": "",
                    "source_page": mech_pg,
                })
                if len(bracket_matches) >= 2:
                    y_ksi, y_mpa = bracket_matches[1]
                    mechanical_properties.append({
                        "property_name": "Yield Strength",
                        "min_val": f"{y_ksi} ksi [{y_mpa} MPa]",
                        "max_val": "—",
                        "unit": "",
                        "source_page": mech_pg,
                    })
                break

        if not mechanical_properties and cols_map:
            val_words = [w for w in matched_row if mx_min <= w[0] <= mx_max]
            for key, label in (("tensile", "Tensile Strength"), ("yield", "Yield Strength"), ("hardness", "Hardness")):
                if key not in cols_map:
                    continue
                target_x = cols_map[key]
                cand_w = [w for w in val_words if abs(((w[0] + w[2]) / 2.0) - target_x) <= 50.0 and re.search(r"\d", str(w[4]))]
                if cand_w:
                    mn, mx, unit = _parse_mech_value(str(cand_w[0][4]), key)
                    if mn:
                        mechanical_properties.append({
                            "property_name": label,
                            "min_val": mn,
                            "max_val": mx,
                            "unit": unit,
                            "source_page": mech_pg,
                        })

        # Extract Elongation footer rows on this mechanical page
        elong_header_row = None
        for r in page_rows:
            r_low = " ".join(str(w[4]).lower() for w in r)
            if "elongation" in r_low and ("longi" in r_low or "trans" in r_low or "%" in r_low):
                elong_header_row = r
                break

        if elong_header_row is not None:
            el_y = elong_header_row[0][1]
            long_x = None
            trans_x = None
            for w in elong_header_row:
                wl = str(w[4]).lower()
                if "longi" in wl:
                    long_x = (w[0] + w[2]) / 2.0
                elif "trans" in wl:
                    trans_x = (w[0] + w[2]) / 2.0

            below_rows = [r for r in page_rows if el_y + 6.0 <= r[0][1] <= el_y + 70.0]
            chosen_el_row = None
            # Check for grade-specific elongation row first
            for br in below_rows:
                br_txt = " ".join(str(w[4]) for w in br)
                if "except" not in br_txt.lower() and _matches_any(br_txt, pats_mech):
                    chosen_el_row = br
                    break
            if chosen_el_row is None:
                for br in below_rows:
                    br_txt = " ".join(str(w[4]) for w in br).lower()
                    if "all grades" in br_txt or "elongation" in br_txt:
                        chosen_el_row = br
                        break
            if chosen_el_row is not None:
                el_nums = [w for w in chosen_el_row if w[0] >= mx_min and re.match(r"^\d+(?:\.\d+)?%?$", str(w[4]).strip())]
                parts: List[str] = []
                if long_x is not None and el_nums:
                    lw = min(el_nums, key=lambda w: abs(((w[0] + w[2]) / 2.0) - long_x))
                    if abs(((lw[0] + lw[2]) / 2.0) - long_x) <= 35.0:
                        parts.append(f"{str(lw[4]).strip().rstrip('%')}% Longitudinal")
                if trans_x is not None and el_nums:
                    tw = min(el_nums, key=lambda w: abs(((w[0] + w[2]) / 2.0) - trans_x))
                    if abs(((tw[0] + tw[2]) / 2.0) - trans_x) <= 35.0:
                        parts.append(f"{str(tw[4]).strip().rstrip('%')}% Transverse")
                if not parts and el_nums:
                    parts = [f"{str(w[4]).strip().rstrip('%')}%" for w in el_nums[:2]]
                if parts:
                    mechanical_properties.append({
                        "property_name": "Elongation",
                        "min_val": " / ".join(parts),
                        "max_val": "—",
                        "unit": "",
                        "source_page": mech_pg,
                    })

        if mechanical_properties:
            break

    other_grades = [g for g in covered_grades if g.lower() != matched_grade_name.lower()][:5]
    return {
        "matched_grade": matched_grade_name,
        "matched_uns": matched_uns_code,
        "other_grades": other_grades,
        "chemical_composition": chemical_composition,
        "mechanical_properties": mechanical_properties,
    }


def _extract_pdf_spec_tables(pdf_path: str, target_grade: str = "") -> Dict[str, Any]:
    """Deterministically extract Chemical Composition & Mechanical Properties for target_grade via PyMuPDF."""
    chem_headers: Optional[List[str]] = None
    chem_col_map: Dict[int, str] = {}
    chem_rows: List[tuple[int, List[str]]] = []

    mech_headers: Optional[List[str]] = None
    mech_col_map: Dict[str, int] = {}
    mech_rows: List[tuple[int, List[str]]] = []
    elongation_notes: List[tuple[int, str]] = []

    with pymupdf.open(pdf_path) as doc:
        for page_idx in range(len(doc)):
            page_no = page_idx + 1
            page = doc[page_idx]
            if len(page.get_drawings()) < 2:
                continue

            finder = page.find_tables()
            tables = getattr(finder, "tables", []) or []
            if not tables:
                continue

            page_text_lines = [ln.strip() for ln in (page.get_text("text") or "").splitlines() if ln.strip()]
            for ln in page_text_lines:
                low_ln = ln.lower()
                if "elongation" in low_ln and any(ch.isdigit() for ch in ln):
                    elongation_notes.append((page_no, ln))

            for tbl in tables:
                expanded = _expand_raw_table_rows(tbl.extract())
                if len(expanded) < 2:
                    continue

                header_row = expanded[0]
                c_map = _map_chem_columns(header_row)
                m_map = _map_mech_columns(header_row)

                # Handle 2-row header if row 1 also has subheaders (e.g. ksi / MPa)
                data_start = 1
                if len(expanded) >= 3:
                    r1_low = " ".join(expanded[1]).lower()
                    if any(u in r1_low for u in ("ksi", "mpa", "max", "min", "%")) and not any(
                        tok in r1_low for tok in ("tp304", "tp316", "s30400", "817m40")
                    ):
                        combined_hdr = [f"{a} {b}".strip() for a, b in zip(expanded[0], expanded[1])]
                        c_map2 = _map_chem_columns(combined_hdr)
                        m_map2 = _map_mech_columns(combined_hdr)
                        if len(c_map2) >= len(c_map):
                            c_map = c_map2
                            header_row = combined_hdr
                        if len(m_map2) >= len(m_map):
                            m_map = m_map2
                            header_row = combined_hdr
                        data_start = 2

                if len(c_map) >= 3:
                    chem_headers = header_row
                    chem_col_map = c_map
                    for r in expanded[data_start:]:
                        chem_rows.append((page_no, r))
                elif len(m_map) >= 1:
                    mech_headers = header_row
                    mech_col_map = m_map
                    for r in expanded[data_start:]:
                        mech_rows.append((page_no, r))
                elif chem_headers and len(expanded[0]) == len(chem_headers) and any(
                    re.search(r"\d", c) for c in expanded[0]
                ):
                    for r in expanded:
                        chem_rows.append((page_no, r))
                elif mech_headers and len(expanded[0]) == len(mech_headers) and any(
                    re.search(r"\d", c) for c in expanded[0]
                ):
                    for r in expanded:
                        mech_rows.append((page_no, r))

    matched_grade_name = ""
    covered_grades: List[str] = []
    for _pg, r in chem_rows or mech_rows:
        candidate = (r[0] if r else "").strip()
        if candidate and candidate not in covered_grades and len(candidate) <= 24:
            covered_grades.append(candidate)

    # Build canonical 9-column chemical composition
    chemical_composition: List[Dict[str, Any]] = []
    chem_match = _select_grade_row(chem_rows, target_grade)
    if chem_match and chem_col_map:
        chem_pg, chem_row = chem_match
        if chem_row and chem_row[0].strip():
            matched_grade_name = chem_row[0].strip()

        by_elem: Dict[str, tuple[str, str]] = {}
        others_parts: List[str] = []
        for col_idx, mapped_key in chem_col_map.items():
            if col_idx >= len(chem_row):
                continue
            cell_val = chem_row[col_idx]
            if mapped_key.startswith("EXTRA:"):
                extra_sym = mapped_key.split(":", 1)[1]
                mn, mx = _parse_chem_cell(cell_val)
                if mn != "—" or mx != "—":
                    if mn != "—" and mx != "—":
                        others_parts.append(f"{extra_sym}: {mn}-{mx}")
                    elif mx != "—":
                        others_parts.append(f"{extra_sym}: {mx} max")
                    else:
                        others_parts.append(f"{extra_sym}: {mn} min")
            elif mapped_key in CANONICAL_CHEM_ORDER:
                by_elem[mapped_key] = _parse_chem_cell(cell_val)

        for elem in CANONICAL_CHEM_ORDER:
            if elem == "Others":
                if others_parts:
                    chemical_composition.append({
                        "element": "Others",
                        "min_val": "—",
                        "max_val": "; ".join(others_parts),
                        "source_page": chem_pg,
                    })
                else:
                    chemical_composition.append({
                        "element": "Others",
                        "min_val": "—",
                        "max_val": "—",
                        "source_page": chem_pg,
                    })
            else:
                mn, mx = by_elem.get(elem, ("—", "—"))
                chemical_composition.append({
                    "element": elem,
                    "min_val": mn,
                    "max_val": mx,
                    "source_page": chem_pg,
                })

    # Build mechanical properties
    mechanical_properties: List[Dict[str, Any]] = []
    mech_match = _select_grade_row(mech_rows, target_grade or matched_grade_name)
    if mech_match and mech_col_map:
        mech_pg, mech_row = mech_match
        if not matched_grade_name and mech_row and mech_row[0].strip():
            matched_grade_name = mech_row[0].strip()

        label_map = [
            ("tensile", "Tensile Strength"),
            ("yield", "Yield Strength"),
            ("elongation", "Elongation"),
            ("hardness", "Hardness"),
        ]
        for key, prop_label in label_map:
            if key not in mech_col_map:
                continue
            c_idx = mech_col_map[key]
            if c_idx >= len(mech_row):
                continue
            hdr_hint = mech_headers[c_idx] if mech_headers and c_idx < len(mech_headers) else ""
            mn, mx, unit = _parse_mech_value(mech_row[c_idx], hdr_hint)
            if mn:
                mechanical_properties.append({
                    "property_name": prop_label,
                    "min_val": mn,
                    "max_val": mx,
                    "unit": unit,
                    "source_page": mech_pg,
                })

        if "elongation" not in mech_col_map and elongation_notes:
            el_pg, el_txt = elongation_notes[0]
            m_long = re.search(r"(\d+(?:\.\d+)?)\s*%?\s*longitudinal", el_txt, re.IGNORECASE)
            m_trans = re.search(r"(\d+(?:\.\d+)?)\s*%?\s*transverse", el_txt, re.IGNORECASE)
            if m_long or m_trans:
                parts = []
                if m_long:
                    parts.append(f"{m_long.group(1)}% (Long.)")
                if m_trans:
                    parts.append(f"{m_trans.group(1)}% (Trans.)")
                mechanical_properties.append({
                    "property_name": "Elongation",
                    "min_val": " / ".join(parts),
                    "max_val": "—",
                    "unit": "",
                    "source_page": el_pg,
                })

    other_grades = [g for g in covered_grades if g.lower() != matched_grade_name.lower()][:5]
    return {
        "matched_grade": matched_grade_name,
        "other_grades": other_grades,
        "chemical_composition": chemical_composition,
        "mechanical_properties": mechanical_properties,
    }


_extract_exact_pdf_tables = _extract_pdf_spec_tables
_extract_grade_tables_from_pdf = _extract_pdf_spec_tables


def _overlaps_any_table(
    block_bbox: tuple[float, float, float, float],
    table_bboxes: List[tuple[float, float, float, float]],
) -> bool:
    """Return True if a text block overlaps any detected table bounding box."""
    bx0, by0, bx1, by1 = block_bbox
    b_area = max(1.0, (bx1 - bx0) * (by1 - by0))
    cx = (bx0 + bx1) / 2.0
    cy = (by0 + by1) / 2.0

    for tx0, ty0, tx1, ty1 in table_bboxes:
        if tx0 <= cx <= tx1 and ty0 <= cy <= ty1:
            return True
        ix0 = max(bx0, tx0)
        iy0 = max(by0, ty0)
        ix1 = min(bx1, tx1)
        iy1 = min(by1, ty1)
        if ix1 > ix0 and iy1 > iy0:
            inter_area = (ix1 - ix0) * (iy1 - iy0)
            if inter_area / b_area > 0.25:
                return True
    return False


_NUMBERED_HEADING_RE = re.compile(r"^(\d+(?:\.\d+){0,3})\.?\s+([A-Z].*)$")
_KEYWORD_HEADING_RE = re.compile(r"^(?:Table|Section|Chapter|Appendix)\s+[A-Z0-9]+.*$", re.IGNORECASE)


def _detect_heading(text_val: str) -> Optional[tuple[int, str]]:
    """Detect section/table headings from a PyMuPDF text block."""
    clean = " ".join((text_val or "").split())
    if not clean or len(clean) > 140 or "\n" in text_val.strip():
        return None

    m_num = _NUMBERED_HEADING_RE.match(clean)
    if m_num:
        level = m_num.group(1).count(".") + 1
        return level, clean

    if _KEYWORD_HEADING_RE.match(clean):
        return 2, clean

    alpha_chars = [c for c in clean if c.isalpha()]
    if (
        4 <= len(clean) <= 65
        and not clean.endswith(".")
        and len(alpha_chars) >= 3
        and sum(1 for c in alpha_chars if c.isupper()) / len(alpha_chars) >= 0.8
    ):
        return 1, clean

    return None


def _extract_scanned_page_with_docling(file_path: str, page_no: int) -> str:
    """Fallback to Docling OCR ONLY for scanned pages with near-zero selectable text."""
    try:
        converter = _get_docling_converter()
        conv_res = converter.convert(file_path, page_range=(page_no, page_no))
        return conv_res.document.export_to_markdown(page_no=page_no).strip()
    except Exception as exc:
        print(f"Docling scanned-page fallback failed on page {page_no}: {exc}")
        return ""


def extract_pdf_text(file_path: str) -> Dict[str, Any]:
    """Fast native PyMuPDF table + heading extractor with Docling fallback for scanned pages."""
    pages: List[Dict[str, Any]] = []
    heading_stack: List[tuple[int, str]] = []
    used_docling_fallback = False

    with pymupdf.open(file_path) as doc:
        total_pages = len(doc)
        for page_index in range(total_pages):
            page_no = page_index + 1
            page = doc[page_index]
            raw_text = (page.get_text("text") or "").strip()

            # Scanned page fallback (< 40 chars of selectable text)
            if len(raw_text) < 40:
                docling_md = _extract_scanned_page_with_docling(file_path, page_no)
                if docling_md:
                    used_docling_fallback = True
                    active_heading = _format_active_heading(heading_stack)
                    tagged = f"[Page {page_no} | Heading: {active_heading}]\n{docling_md}"
                    pages.append({
                        "page_number": page_no,
                        "content": tagged,
                        "parent_text": _trim_parent_text(tagged, max_chars=2200),
                    })
                elif raw_text:
                    active_heading = _format_active_heading(heading_stack)
                    tagged = f"[Page {page_no} | Heading: {active_heading}]\n{raw_text}"
                    pages.append({
                        "page_number": page_no,
                        "content": tagged,
                        "parent_text": _trim_parent_text(tagged, max_chars=2200),
                    })
                continue

            # 1. Detect native tables via page.find_tables() (only when page has vector lines/drawings)
            table_items: List[tuple[float, float, str, str]] = []
            table_bboxes: List[tuple[float, float, float, float]] = []
            try:
                if len(page.get_drawings()) >= 2:
                    finder = page.find_tables()
                    for tbl in getattr(finder, "tables", []) or []:
                        md_tbl = _table_to_markdown(tbl.extract())
                        if md_tbl:
                            bbox = tuple(tbl.bbox)
                            table_bboxes.append(bbox)
                            table_items.append((bbox[1], bbox[0], "table", md_tbl))
            except Exception as exc:
                print(f"Table detection warning on page {page_no}: {exc}")

            # 2. Extract non-table text blocks in reading order, excluding table bboxes
            text_items: List[tuple[float, float, str, str]] = []
            for blk in page.get_text("blocks") or []:
                if len(blk) < 7 or blk[6] != 0:
                    continue
                bbox = (float(blk[0]), float(blk[1]), float(blk[2]), float(blk[3]))
                if table_bboxes and _overlaps_any_table(bbox, table_bboxes):
                    continue
                blk_text = (blk[4] or "").strip()
                if blk_text:
                    text_items.append((bbox[1], bbox[0], "text", blk_text))

            # 3. Merge in reading order (top-to-bottom, left-to-right) and bind headings
            ordered_items = sorted(text_items + table_items, key=lambda it: (round(it[0], 1), round(it[1], 1)))
            page_blocks: List[str] = []

            for _y0, _x0, kind, content_str in ordered_items:
                if kind == "text":
                    heading_hit = _detect_heading(content_str)
                    if heading_hit:
                        lvl, h_title = heading_hit
                        while heading_stack and heading_stack[-1][0] >= lvl:
                            heading_stack.pop()
                        heading_stack.append((lvl, h_title))
                        continue
                    active_heading = _format_active_heading(heading_stack)
                    page_blocks.append(f"[Page {page_no} | Heading: {active_heading}]\n{content_str}")
                else:
                    active_heading = _format_active_heading(heading_stack)
                    page_blocks.append(f"[Page {page_no} | Heading: {active_heading}]\n{content_str}")

            page_content = "\n\n".join(page_blocks).strip()
            if not page_content and raw_text:
                active_heading = _format_active_heading(heading_stack)
                page_content = f"[Page {page_no} | Heading: {active_heading}]\n{raw_text}"

            if page_content:
                pages.append({
                    "page_number": page_no,
                    "content": page_content,
                    "parent_text": _trim_parent_text(page_content, max_chars=2200),
                })

    parser_name = "pymupdf+docling" if used_docling_fallback else "pymupdf"
    return {"total_pages": total_pages, "pages": pages, "parser": parser_name}


def _split_long_table_by_rows(
    table_text: str, heading_prefix: str = "", max_chars: int = 1800
) -> List[str]:
    """Split an oversized Markdown table only at complete row boundaries, preserving headers."""
    lines = [ln for ln in table_text.splitlines() if ln.strip()]
    if not lines:
        return []

    header_lines: List[str] = []
    body_lines = lines
    if len(lines) >= 2 and re.match(r"^\s*\|[\s:\-\|]+\|\s*$", lines[1]):
        header_lines = lines[:2]
        body_lines = lines[2:]

    prefix_lines = [heading_prefix] if heading_prefix else []
    base_lines = prefix_lines + header_lines
    base_len = len("\n".join(base_lines))

    chunks: List[str] = []
    current_lines: List[str] = list(base_lines)
    current_len = base_len

    for row in body_lines:
        row_len = len(row) + (1 if current_lines else 0)
        if current_lines and len(current_lines) > len(base_lines) and current_len + row_len > max_chars:
            chunks.append("\n".join(current_lines))
            current_lines = list(base_lines) + [row]
            current_len = base_len + (1 if base_len else 0) + len(row)
        else:
            current_lines.append(row)
            current_len += row_len

    if current_lines:
        chunks.append("\n".join(current_lines))
    return chunks


def _split_plain_text(
    text_block: str, heading_prefix: str = "", chunk_size: int = 600, chunk_overlap: int = 100
) -> List[str]:
    full = f"{heading_prefix}\n{text_block}" if heading_prefix else text_block
    if len(full) <= chunk_size:
        return [full]

    eff_size = max(200, chunk_size - (len(heading_prefix) + 1 if heading_prefix else 0))
    chunks: List[str] = []
    start = 0
    text_length = len(text_block)
    while start < text_length:
        end = min(text_length, start + eff_size)
        if end < text_length:
            nl = text_block.rfind("\n", start, end)
            sp = text_block.rfind(" ", start, end)
            split_at = max(nl, sp)
            if split_at > start + eff_size // 2:
                end = split_at
        part = text_block[start:end].strip()
        if part:
            chunks.append(f"{heading_prefix}\n{part}" if heading_prefix else part)
        if end >= text_length:
            break
        start = max(start + 1, end - chunk_overlap)
    return chunks


def create_chunks(
    text_content: str,
    chunk_size: int = 600,
    chunk_overlap: int = 100,
    max_table_chunk_size: int = 1800,
) -> List[str]:
    """Split page text into ~600-char child chunks while keeping Markdown tables & headings intact."""
    if not text_content or not text_content.strip():
        return []

    heading_re = re.compile(r"^\[Page \d+ \| Heading: .+\]$")
    lines = text_content.splitlines()
    blocks: List[tuple[bool, str, str]] = []  # (is_table, heading_prefix, body_text)

    i = 0
    n = len(lines)
    active_prefix = ""
    while i < n:
        stripped = lines[i].lstrip()
        if not stripped:
            i += 1
            continue

        if heading_re.match(stripped):
            active_prefix = stripped
            i += 1
            continue

        is_table_line = stripped.startswith("|") and "|" in stripped[1:]
        if is_table_line:
            tbl_lines = []
            while i < n:
                s = lines[i].lstrip()
                if s.startswith("|") and "|" in s[1:]:
                    tbl_lines.append(lines[i])
                    i += 1
                else:
                    break
            blocks.append((True, active_prefix, "\n".join(tbl_lines).strip()))
            active_prefix = ""
        else:
            para_lines = []
            while i < n:
                s = lines[i].lstrip()
                if not s or heading_re.match(s) or (s.startswith("|") and "|" in s[1:]):
                    break
                para_lines.append(lines[i])
                i += 1
            para_text = "\n".join(para_lines).strip()
            if para_text:
                blocks.append((False, active_prefix, para_text))
                active_prefix = ""

    chunks: List[str] = []
    buf = ""

    for is_table, prefix, body in blocks:
        full_block = f"{prefix}\n{body}" if prefix else body
        if is_table:
            if len(full_block) > max_table_chunk_size:
                if buf:
                    chunks.append(buf)
                    buf = ""
                chunks.extend(
                    _split_long_table_by_rows(body, heading_prefix=prefix, max_chars=max_table_chunk_size)
                )
                continue

            candidate = f"{buf}\n\n{full_block}" if buf else full_block
            if len(candidate) <= max_table_chunk_size:
                buf = candidate
            else:
                if buf:
                    chunks.append(buf)
                buf = full_block
        else:
            if len(full_block) > chunk_size:
                if buf:
                    chunks.append(buf)
                    buf = ""
                chunks.extend(
                    _split_plain_text(
                        body, heading_prefix=prefix, chunk_size=chunk_size, chunk_overlap=chunk_overlap
                    )
                )
                continue

            candidate = f"{buf}\n\n{full_block}" if buf else full_block
            if len(candidate) <= chunk_size:
                buf = candidate
            else:
                if buf:
                    chunks.append(buf)
                buf = full_block

    if buf:
        chunks.append(buf)

    return chunks


def _store_document_chunks(connection, document_id: int, pages: List[Dict[str, Any]]) -> int:
    """Chunk pages, generate embeddings if available, and insert parent-child rows into document_chunks."""
    records: List[Dict[str, Any]] = []
    chunk_idx = 0
    for page in pages:
        parent_text = page.get("parent_text") or _trim_parent_text(page["content"], max_chars=2200)
        for chunk in create_chunks(page["content"]):
            records.append({
                "document_id": document_id,
                "chunk_index": chunk_idx,
                "page_number": page["page_number"],
                "content": chunk,
                "chunk_text": chunk,
                "parent_text": parent_text,
            })
            chunk_idx += 1

    if not records:
        return 0

    embeddings = _embed_texts([r["chunk_text"] for r in records])
    insert_sql = (
        """
        INSERT INTO document_chunks
        (document_id, chunk_index, page_number, content, chunk_text, parent_text, embedding)
        VALUES
        (:document_id, :chunk_index, :page_number, :content, :chunk_text, :parent_text, CAST(:embedding AS vector))
        """
        if _HAS_PGVECTOR
        else """
        INSERT INTO document_chunks
        (document_id, chunk_index, page_number, content, chunk_text, parent_text, embedding)
        VALUES
        (:document_id, :chunk_index, :page_number, :content, :chunk_text, :parent_text, :embedding)
        """
    )

    for rec, vec in zip(records, embeddings):
        emb_param: Any = None
        if vec is not None:
            emb_param = f"[{','.join(f'{x:.6f}' for x in vec)}]" if _HAS_PGVECTOR else vec
        connection.execute(
            text(insert_sql),
            {**rec, "embedding": emb_param},
        )

    return len(records)


STOPWORDS = {
    "what", "when", "where", "which", "who", "whom", "whose", "why", "how",
    "the", "and", "for", "with", "from", "that", "this", "these", "those",
    "are", "was", "were", "been", "being", "have", "has", "had", "does",
    "did", "will", "would", "shall", "should", "can", "could", "may", "might",
    "about", "into", "between", "through", "during", "before", "after",
    "above", "below", "compare", "explain", "summarize", "generate", "report",
    "comprehensive", "specification", "specifications", "material", "materials",
}


def retrieve_relevant_chunks(query: str, limit: int = 4) -> List[Dict[str, Any]]:
    """OR-ranked PostgreSQL Full-Text Search + technical keyword fallback."""
    tokens = re.findall(r"[A-Za-z0-9\-]+", query)
    keywords = [t for t in tokens if len(t) >= 2 and t.lower() not in STOPWORDS]
    if not keywords:
        keywords = [t for t in tokens if len(t) >= 2] or [query]

    seen = set()
    unique_terms = []
    for kw in keywords:
        low = kw.lower()
        if low not in seen:
            seen.add(low)
            unique_terms.append(kw)

    or_tsquery = " | ".join(unique_terms[:10])
    like_clauses = " OR ".join([f"dc.content ILIKE :kw_{i}" for i in range(min(len(unique_terms), 8))])
    params: Dict[str, Any] = {"or_q": or_tsquery, "lim": limit}
    for i, term in enumerate(unique_terms[:8]):
        params[f"kw_{i}"] = f"%{term}%"

    with engine.connect() as connection:
        result = connection.execute(
            text(f"""
                SELECT dc.id, dc.document_id, dc.page_number, LEFT(dc.content, 850) AS content, md.file_name,
                       ts_rank_cd(
                           to_tsvector('english', dc.content),
                           to_tsquery('english', :or_q)
                       ) AS rank
                FROM document_chunks dc
                JOIN material_documents md ON dc.document_id = md.id
                WHERE to_tsvector('english', dc.content) @@ to_tsquery('english', :or_q)
                   OR ({like_clauses})
                ORDER BY rank DESC, dc.id ASC
                LIMIT :lim
            """),
            params,
        )
        matches = [dict(row) for row in result.mappings().all()]

    return matches


@asynccontextmanager
async def lifespan(_app: FastAPI):
    _get_embedding_model()
    yield


app = FastAPI(
    title="AI-Based Material Specification Knowledge Retrieval (Offline)",
    version="3.2",
    lifespan=lifespan,
)

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
    expose_headers=["Content-Disposition"],
)

BASE_DIR = Path(__file__).resolve().parent
UPLOAD_DIR = BASE_DIR / "uploads"
UPLOAD_DIR.mkdir(exist_ok=True)


class ChatMessage(BaseModel):
    role: str
    content: str


class ChatRequest(BaseModel):
    question: str
    history: Optional[List[ChatMessage]] = []
    mode: str = "chat"
    document_id: Optional[Union[int, str]] = None
    search_all_documents: bool = False


class EquivalentHeaderSpecItem(BaseModel):
    spec_code: str
    standard: str = ""


class ChemicalCompositionItem(BaseModel):
    element: str
    min_val: str = ""
    max_val: str = ""
    source_page: int = 0
    source_pages: List[int] = Field(default_factory=list)


class MechanicalPropertyItem(BaseModel):
    property_name: str
    min_val: str = ""
    max_val: str = ""
    unit: str = ""
    source_page: int = 0
    source_pages: List[int] = Field(default_factory=list)


class MetallurgicalPropertyItem(BaseModel):
    clause: str
    parameter: str
    requirement: str = "Not specified in source document"
    source_page: int = 0
    source_pages: List[int] = Field(default_factory=list)


class EquivalentSpecificationItem(BaseModel):
    country: str
    standard_body: str = ""
    grade: str = ""
    source_page: int = 0
    source_pages: List[int] = Field(default_factory=list)
    verification_status: Optional[str] = None


class ReportSchema(BaseModel):
    scope_description: str = ""
    scope_source_pages: List[int] = Field(default_factory=list)
    source_pages: List[int] = Field(default_factory=list)
    material_code: str = "Not specified"
    colour_code: str = "—"
    equivalent_header_specs: List[EquivalentHeaderSpecItem] = Field(default_factory=list)
    chemical_composition: List[ChemicalCompositionItem] = Field(default_factory=list)
    composition_footnote: str = ""
    mechanical_properties: List[MechanicalPropertyItem] = Field(default_factory=list)
    metallurgical_properties: List[MetallurgicalPropertyItem] = Field(default_factory=list)
    equivalent_specifications: List[EquivalentSpecificationItem] = Field(default_factory=list)
    pages_analyzed: List[int] = Field(default_factory=list)


class ReportPart1Schema(BaseModel):
    scope_description: str = ""
    material_code: str = "Not specified in source document"
    colour_code: str = "—"
    equivalent_header_specs: List[EquivalentHeaderSpecItem] = Field(default_factory=list)
    chemical_composition: List[ChemicalCompositionItem] = Field(default_factory=list)
    composition_footnote: str = ""
    mechanical_properties: List[MechanicalPropertyItem] = Field(default_factory=list)


class ReportPart2Schema(BaseModel):
    metallurgical_properties: List[MetallurgicalPropertyItem] = Field(default_factory=list)
    equivalent_specifications: List[EquivalentSpecificationItem] = Field(default_factory=list)


class ReportQualitativeSchema(BaseModel):
    scope_description: str = ""
    material_code: str = "Not specified in source document"
    colour_code: str = "—"
    equivalent_header_specs: List[EquivalentHeaderSpecItem] = Field(default_factory=list)
    composition_footnote: str = ""
    mechanical_properties: List[MechanicalPropertyItem] = Field(default_factory=list)
    metallurgical_properties: List[MetallurgicalPropertyItem] = Field(default_factory=list)
    equivalent_specifications: List[EquivalentSpecificationItem] = Field(default_factory=list)


class DocumentReportRequest(BaseModel):
    topic: Optional[str] = ""
    include_web_enrichment: bool = True


class DocxReportRequest(BaseModel):
    report_data: Dict[str, Any]


def _get_document_or_404(document_id: int) -> Dict[str, Any]:
    with engine.connect() as connection:
        row = connection.execute(
            text("""
                SELECT id, file_name, file_path, page_count, processing_status, uploaded_at
                FROM material_documents
                WHERE id = :doc_id
            """),
            {"doc_id": document_id},
        ).mappings().first()
    if not row:
        raise HTTPException(status_code=404, detail=f"Document {document_id} not found")
    return dict(row)


def _extract_excerpt(content: str, match_start: int, match_end: int, max_len: int = 250) -> str:
    if not content:
        return ""
    if len(content) <= max_len:
        return content.strip()
    half = max(0, (max_len - (match_end - match_start)) // 2)
    start = max(0, match_start - half)
    end = min(len(content), start + max_len)
    if end - start < max_len:
        start = max(0, end - max_len)
    snippet = content[start:end].strip()
    if start > 0:
        snippet = "..." + snippet
    if end < len(content):
        snippet = snippet + "..."
    return snippet[:260]


def _find_verification_match(
    candidates: List[str],
    preferred_page: int,
    chunks_by_page: Dict[int, List[Dict[str, Any]]],
    all_chunks: List[Dict[str, Any]],
) -> tuple[str, str, int]:
    tokens: List[str] = []
    for raw in candidates:
        val = str(raw or "").strip()
        if not val or val in {"-", "–", "—", "N/A", "Not specified", "Not specified in source document"}:
            continue
        # Extract numeric tokens (e.g., 0.36, 180, 850) and alphanumeric grade tokens (e.g., 817M40, 4340, EN24)
        for num in re.findall(r"\d+(?:\.\d+)?", val):
            if num not in tokens:
                tokens.append(num)
        if len(val) >= 2 and val not in tokens:
            tokens.append(val)

    ordered_pools: List[List[Dict[str, Any]]] = []
    if preferred_page and preferred_page in chunks_by_page:
        ordered_pools.append(chunks_by_page[preferred_page])
    ordered_pools.append(all_chunks)

    for pool in ordered_pools:
        for chunk in pool:
            content = chunk.get("content") or ""
            for tok in tokens:
                if len(tok) <= 3 and tok.isalpha():
                    pattern = re.compile(rf"(?<![A-Za-z]){re.escape(tok)}(?![A-Za-z])", re.IGNORECASE)
                else:
                    pattern = re.compile(re.escape(tok), re.IGNORECASE)
                m = pattern.search(content)
                if m:
                    excerpt = _extract_excerpt(content, m.start(), m.end(), max_len=250)
                    matched_page = preferred_page if preferred_page > 0 else (chunk.get("page_number") or 0)
                    return "Verified", excerpt, int(matched_page)

    if preferred_page and preferred_page in chunks_by_page and chunks_by_page[preferred_page]:
        fallback_content = chunks_by_page[preferred_page][0].get("content") or ""
        return "Check Page", fallback_content[:250].strip(), int(preferred_page)
    return "Check Page", "", int(preferred_page or 0)


def _verify_report_against_chunks(
    document_id: int,
    report_data: Dict[str, Any],
    retrieved_chunks: Optional[List[Dict[str, Any]]] = None,
) -> Dict[str, Any]:
    """Verify extracted numeric values and grades strictly against the retrieved prompt chunks."""
    if retrieved_chunks is not None:
        all_chunks = [dict(r) for r in retrieved_chunks]
    else:
        with engine.connect() as connection:
            rows = connection.execute(
                text("""
                    SELECT id, chunk_index, page_number, content
                    FROM document_chunks
                    WHERE document_id = :doc_id
                    ORDER BY page_number ASC NULLS LAST, chunk_index ASC, id ASC
                """),
                {"doc_id": document_id},
            ).mappings().all()
        all_chunks = [dict(r) for r in rows]

    chunks_by_page: Dict[int, List[Dict[str, Any]]] = {}
    for ch in all_chunks:
        pg = ch.get("page_number")
        if pg is not None:
            chunks_by_page.setdefault(int(pg), []).append(ch)

    verified = dict(report_data)

    def _sync_item_source_pages(item: Dict[str, Any], pg_val: int) -> None:
        existing = [int(p) for p in (item.get("source_pages") or []) if str(p).isdigit() and int(p) > 0]
        if pg_val > 0 and pg_val not in existing:
            existing.append(pg_val)
        item["source_pages"] = sorted(set(existing))

    for item in verified.get("chemical_composition") or []:
        status, excerpt, pg = _find_verification_match(
            [item.get("min_val"), item.get("max_val"), item.get("element")],
            int(item.get("source_page") or 0),
            chunks_by_page,
            all_chunks,
        )
        item["verification_status"] = status
        item["source_excerpt"] = excerpt
        if pg:
            item["source_page"] = pg
        _sync_item_source_pages(item, int(item.get("source_page") or 0))

    for item in verified.get("mechanical_properties") or []:
        status, excerpt, pg = _find_verification_match(
            [item.get("min_val"), item.get("max_val"), item.get("property_name")],
            int(item.get("source_page") or 0),
            chunks_by_page,
            all_chunks,
        )
        item["verification_status"] = status
        item["source_excerpt"] = excerpt
        if pg:
            item["source_page"] = pg
        _sync_item_source_pages(item, int(item.get("source_page") or 0))

    for item in verified.get("metallurgical_properties") or []:
        req_text = str(item.get("requirement") or "").strip()
        if not req_text or req_text.lower().startswith("not specified in source document"):
            item["verification_status"] = "Check Page"
            item["source_excerpt"] = ""
            item["source_page"] = 0
            item["source_pages"] = []
        else:
            status, excerpt, pg = _find_verification_match(
                [req_text, item.get("parameter")],
                int(item.get("source_page") or 0),
                chunks_by_page,
                all_chunks,
            )
            item["verification_status"] = status
            item["source_excerpt"] = excerpt
            if pg:
                item["source_page"] = pg
            _sync_item_source_pages(item, int(item.get("source_page") or 0))

    for item in verified.get("equivalent_specifications") or []:
        if str(item.get("verification_status") or "") == "Enriched (Web Reference)":
            item["source_excerpt"] = item.get("source_excerpt") or "Enriched (Web Reference)"
            item["source_page"] = 0
            item["source_pages"] = []
            continue
        status, excerpt, pg = _find_verification_match(
            [item.get("grade"), item.get("standard_body"), item.get("country")],
            int(item.get("source_page") or 0),
            chunks_by_page,
            all_chunks,
        )
        item["verification_status"] = status
        item["source_excerpt"] = excerpt
        if pg:
            item["source_page"] = pg
        _sync_item_source_pages(item, int(item.get("source_page") or 0))

    return verified


def _get_fallback_document_chunks(
    document_id: int, limit: int = 6, min_page: int = 1
) -> List[Dict[str, Any]]:
    with engine.connect() as connection:
        result = connection.execute(
            text("""
                SELECT dc.id, dc.chunk_index, dc.page_number, dc.content, md.file_name
                FROM document_chunks dc
                JOIN material_documents md ON dc.document_id = md.id
                WHERE dc.document_id = :doc_id
                  AND (dc.page_number IS NULL OR dc.page_number >= :min_page)
                ORDER BY dc.page_number ASC NULLS LAST, dc.chunk_index ASC, dc.id ASC
                LIMIT :lim
            """),
            {"doc_id": document_id, "min_page": min_page, "lim": limit},
        )
        rows = [dict(row) for row in result.mappings().all()]
    if not rows and min_page > 1:
        return _get_fallback_document_chunks(document_id, limit=limit, min_page=1)
    return rows


def _query_matches_early_alloy_code(document_id: int, query_text: str) -> bool:
    """Return True if query_text contains an alloy/grade code present on pages 1-2."""
    codes = [
        tok
        for tok in re.findall(r"[A-Za-z0-9\-]+", query_text or "")
        if any(ch.isdigit() for ch in tok) and len(tok) >= 2
    ]
    if not codes:
        return False

    like_clauses = " OR ".join([f"COALESCE(chunk_text, content) ILIKE :code_{i}" for i in range(min(len(codes), 6))])
    params: Dict[str, Any] = {"doc_id": document_id}
    for i, code in enumerate(codes[:6]):
        params[f"code_{i}"] = f"%{code}%"

    with engine.connect() as connection:
        hit = connection.execute(
            text(f"""
                SELECT 1
                FROM document_chunks
                WHERE document_id = :doc_id
                  AND page_number IS NOT NULL
                  AND page_number < 3
                  AND ({like_clauses})
                LIMIT 1
            """),
            params,
        ).scalar()
    return bool(hit)


def retrieve_adaptive_context(
    document_id: int, query_text: str, top_k: int = 6
) -> List[Dict[str, Any]]:
    """Adaptive parent-child retrieval: full pages for <=15 pp., RRF hybrid + parent expansion for >15 pp."""
    doc = _get_document_or_404(document_id)
    page_count = int(doc.get("page_count") or 0)
    file_name = doc["file_name"]

    # Small Document Mode (<= 20 pages): return ordered parent_text blocks starting from Page 1
    if page_count <= 20:
        with engine.connect() as connection:
            rows = connection.execute(
                text("""
                    SELECT dc.id, dc.chunk_index, dc.page_number,
                           COALESCE(dc.parent_text, dc.chunk_text, dc.content) AS parent_text,
                           md.file_name
                    FROM document_chunks dc
                    JOIN material_documents md ON dc.document_id = md.id
                    WHERE dc.document_id = :doc_id
                    ORDER BY dc.page_number ASC NULLS LAST, dc.chunk_index ASC, dc.id ASC
                """),
                {"doc_id": document_id},
            ).mappings().all()

        seen_pages = set()
        results: List[Dict[str, Any]] = []
        for row in rows:
            pg = row["page_number"]
            if pg is not None and pg in seen_pages:
                continue
            if pg is not None:
                seen_pages.add(pg)
            p_text = row["parent_text"] or ""
            results.append({
                "id": row["id"],
                "chunk_index": row["chunk_index"],
                "page_number": pg,
                "file_name": file_name,
                "content": p_text,
                "parent_text": p_text,
            })
        return results

    # Large Document Mode (> 15 pages): RRF (pgvector cosine + PostgreSQL websearch_to_tsquery)
    min_page = 1 if _query_matches_early_alloy_code(document_id, query_text) else 3
    cand_limit = max(top_k * 4, 20)
    clean_query = (query_text or "").strip()

    kw_rows: List[Dict[str, Any]] = []
    if clean_query:
        try:
            with engine.connect() as connection:
                kw_res = connection.execute(
                    text("""
                        SELECT dc.id, dc.chunk_index, dc.page_number,
                               COALESCE(dc.parent_text, dc.chunk_text, dc.content) AS parent_text,
                               md.file_name,
                               ts_rank_cd(
                                   to_tsvector('english', COALESCE(dc.chunk_text, dc.content)),
                                   websearch_to_tsquery('english', :q)
                               ) AS kw_score
                        FROM document_chunks dc
                        JOIN material_documents md ON dc.document_id = md.id
                        WHERE dc.document_id = :doc_id
                          AND (dc.page_number IS NULL OR dc.page_number >= :min_page)
                          AND to_tsvector('english', COALESCE(dc.chunk_text, dc.content)) @@ websearch_to_tsquery('english', :q)
                        ORDER BY kw_score DESC, dc.page_number ASC NULLS LAST, dc.chunk_index ASC
                        LIMIT :lim
                    """),
                    {"doc_id": document_id, "min_page": min_page, "q": clean_query, "lim": cand_limit},
                ).mappings().all()
                kw_rows = [dict(r) for r in kw_res]
        except Exception:
            kw_rows = []

        if not kw_rows:
            tokens = re.findall(r"[A-Za-z0-9\-]+", clean_query)
            terms = [t for t in tokens if len(t) >= 2 and t.lower() not in STOPWORDS] or tokens[:6]
            if terms:
                kw_rows = _retrieve_document_topic_chunks(
                    document_id, terms, limit=cand_limit, min_page=min_page
                )

    vec_rows: List[Dict[str, Any]] = []
    q_vecs = _embed_texts([clean_query]) if clean_query else [None]
    q_vec = q_vecs[0] if q_vecs else None
    if _HAS_PGVECTOR and q_vec is not None:
        vec_literal = f"[{','.join(f'{x:.6f}' for x in q_vec)}]"
        try:
            with engine.connect() as connection:
                vec_res = connection.execute(
                    text("""
                        SELECT dc.id, dc.chunk_index, dc.page_number,
                               COALESCE(dc.parent_text, dc.chunk_text, dc.content) AS parent_text,
                               md.file_name,
                               (dc.embedding <=> CAST(:q_vec AS vector)) AS dist
                        FROM document_chunks dc
                        JOIN material_documents md ON dc.document_id = md.id
                        WHERE dc.document_id = :doc_id
                          AND (dc.page_number IS NULL OR dc.page_number >= :min_page)
                          AND dc.embedding IS NOT NULL
                        ORDER BY dist ASC
                        LIMIT :lim
                    """),
                    {"doc_id": document_id, "min_page": min_page, "q_vec": vec_literal, "lim": cand_limit},
                ).mappings().all()
                vec_rows = [dict(r) for r in vec_res]
        except Exception:
            vec_rows = []

    # Reciprocal Rank Fusion (RRF): 1/(60 + rank_vec) + 1/(60 + rank_kw)
    candidates_by_id: Dict[int, Dict[str, Any]] = {}
    rrf_scores: Dict[int, float] = {}

    for rank_idx, row in enumerate(vec_rows, start=1):
        cid = row["id"]
        candidates_by_id[cid] = row
        rrf_scores[cid] = rrf_scores.get(cid, 0.0) + (1.0 / (60 + rank_idx))

    for rank_idx, row in enumerate(kw_rows, start=1):
        cid = row["id"]
        candidates_by_id[cid] = row
        rrf_scores[cid] = rrf_scores.get(cid, 0.0) + (1.0 / (60 + rank_idx))

    if not candidates_by_id:
        fallback = _get_fallback_document_chunks(document_id, limit=top_k, min_page=min_page)
        return [
            {
                **r,
                "parent_text": r.get("parent_text") or r["content"],
                "content": r.get("parent_text") or r["content"],
            }
            for r in fallback
        ]

    ranked_ids = sorted(rrf_scores.keys(), key=lambda cid: rrf_scores[cid], reverse=True)

    seen_pages = set()
    expanded: List[Dict[str, Any]] = []
    for cid in ranked_ids:
        row = candidates_by_id[cid]
        pg = row.get("page_number")
        if pg is not None and pg in seen_pages:
            continue
        if pg is not None:
            seen_pages.add(pg)
        p_text = row.get("parent_text") or row.get("content") or ""
        expanded.append({
            "id": cid,
            "chunk_index": row.get("chunk_index", 0),
            "page_number": pg,
            "file_name": file_name,
            "content": p_text,
            "parent_text": p_text,
        })
        if len(expanded) >= top_k:
            break

    return expanded


def _retrieve_document_topic_chunks(
    document_id: int, terms: List[str], limit: int = 3, min_page: int = 1
) -> List[Dict[str, Any]]:
    """Retrieve top relevant chunks strictly filtered by document_id."""
    clean_terms = [t for t in terms if t]
    if not clean_terms:
        return []
    or_tsquery = " | ".join(clean_terms[:12])
    like_clauses = " OR ".join([f"dc.content ILIKE :kw_{i}" for i in range(min(len(clean_terms), 10))])
    params: Dict[str, Any] = {
        "doc_id": document_id,
        "or_q": or_tsquery,
        "lim": limit,
        "min_page": min_page,
    }
    for i, term in enumerate(clean_terms[:10]):
        params[f"kw_{i}"] = f"%{term}%"

    with engine.connect() as connection:
        result = connection.execute(
            text(f"""
                SELECT dc.id, dc.chunk_index, dc.page_number, dc.content, md.file_name,
                       ts_rank_cd(
                           to_tsvector('english', dc.content),
                           to_tsquery('english', :or_q)
                       ) AS rank
                FROM document_chunks dc
                JOIN material_documents md ON dc.document_id = md.id
                WHERE dc.document_id = :doc_id
                  AND (dc.page_number IS NULL OR dc.page_number >= :min_page)
                  AND (
                      to_tsvector('english', dc.content) @@ to_tsquery('english', :or_q)
                      OR ({like_clauses})
                  )
                ORDER BY rank DESC, dc.page_number ASC NULLS LAST, dc.chunk_index ASC
                LIMIT :lim
            """),
            params,
        )
        rows = [dict(row) for row in result.mappings().all()]

    if not rows and min_page > 1:
        return _retrieve_document_topic_chunks(document_id, clean_terms, limit=limit, min_page=1)
    return rows


def _pack_chunks(chunks: List[Dict[str, Any]], max_chars: int) -> List[Dict[str, Any]]:
    selected: List[Dict[str, Any]] = []
    total_chars = 0
    for chunk in chunks:
        c_len = len(chunk["content"])
        if total_chars >= max_chars:
            break
        if selected and total_chars + c_len > max_chars:
            remaining = max_chars - total_chars
            if remaining >= 250:
                trimmed = dict(chunk)
                trimmed["content"] = chunk["content"][:remaining]
                selected.append(trimmed)
                total_chars += len(trimmed["content"])
            break
        selected.append(chunk)
        total_chars += c_len
    return selected


def _select_chunks_for_summary(
    document_id: int, page_count: Optional[int], max_chars: int = SUMMARY_MAX_CHARS
) -> List[Dict[str, Any]]:
    min_page = 3 if (page_count or 0) > 20 else 1
    summary_terms = [
        "steel", "alloy", "grade", "carbon", "tensile", "yield",
        "strength", "hardness", "heat", "treatment", "microstructure", "standard",
    ]
    by_id: Dict[int, Dict[str, Any]] = {}
    for c in _retrieve_document_topic_chunks(document_id, summary_terms, limit=6, min_page=min_page):
        by_id[c["id"]] = c

    if len(by_id) < 6:
        for c in _get_fallback_document_chunks(document_id, limit=6, min_page=min_page):
            if c["id"] not in by_id:
                by_id[c["id"]] = c
            if len(by_id) >= 6:
                break

    ordered = sorted(
        by_id.values(),
        key=lambda c: (c["page_number"] if c["page_number"] is not None else 10**9, c["chunk_index"], c["id"]),
    )
    return _pack_chunks(ordered[:6], max_chars=max_chars)


def _select_chunks_for_report(
    document_id: int,
    page_count: Optional[int],
    topic: Optional[str] = None,
    max_chars: int = REPORT_MAX_CHARS,
) -> List[Dict[str, Any]]:
    min_page = 3 if (page_count or 0) > 20 else 1
    topic_queries = [
        (["grade", "alloy", "specification", "ASTM", "AISI", "SAE", "DIN", "ISO", "standard"], 2),
        (["chemical", "composition", "carbon", "manganese", "silicon", "chromium", "nickel", "molybdenum"], 3),
        (["mechanical", "tensile", "yield", "elongation", "hardness", "impact", "modulus", "MPa", "ksi"], 3),
        (["heat", "treatment", "anneal", "quench", "temper", "normalizing", "austenitizing", "cooling"], 2),
    ]

    by_id: Dict[int, Dict[str, Any]] = {}
    topic_ids: List[int] = []
    if topic and topic.strip():
        tokens = re.findall(r"[A-Za-z0-9\-]+", topic)
        topic_terms = [t for t in tokens if len(t) >= 2 and t.lower() not in STOPWORDS] or [topic.strip()]
        for c in _retrieve_document_topic_chunks(document_id, topic_terms, limit=5, min_page=min_page):
            if c["id"] not in by_id:
                topic_ids.append(c["id"])
            by_id[c["id"]] = c

    for terms, lim in topic_queries:
        for c in _retrieve_document_topic_chunks(document_id, terms, limit=lim, min_page=min_page):
            if c["id"] not in by_id:
                by_id[c["id"]] = c

    if not by_id:
        for c in _get_fallback_document_chunks(document_id, limit=5, min_page=min_page):
            by_id[c["id"]] = c

    if topic_ids:
        topic_set = set(topic_ids)
        prioritized = sorted(
            [c for cid, c in by_id.items() if cid in topic_set],
            key=lambda c: (c["page_number"] if c["page_number"] is not None else 10**9, c["chunk_index"], c["id"]),
        )
        secondary = sorted(
            [c for cid, c in by_id.items() if cid not in topic_set],
            key=lambda c: (c["page_number"] if c["page_number"] is not None else 10**9, c["chunk_index"], c["id"]),
        )
        return _pack_chunks(prioritized + secondary, max_chars=max_chars)

    ordered = sorted(
        by_id.values(),
        key=lambda c: (c["page_number"] if c["page_number"] is not None else 10**9, c["chunk_index"], c["id"]),
    )
    return _pack_chunks(ordered, max_chars=max_chars)


def _format_chunks_context(chunks: List[Dict[str, Any]]) -> str:
    return "\n\n".join(
        f"[Page {c['page_number'] if c['page_number'] is not None else '?'} | Chunk {c['chunk_index']}]\n{c['content']}"
        for c in chunks
    )


def _call_ollama_chat(
    model: str,
    messages: List[Dict[str, str]],
    format_schema: Optional[Any] = None,
    temperature: float = 0.15,
    num_ctx: int = 2560,
    num_predict: int = 800,
    repeat_penalty: Optional[float] = None,
    top_k: Optional[int] = None,
) -> str:
    options: Dict[str, Any] = {
        "temperature": temperature,
        "num_ctx": num_ctx,
        "num_predict": num_predict,
    }
    if repeat_penalty is not None:
        options["repeat_penalty"] = repeat_penalty
    if top_k is not None:
        options["top_k"] = top_k
    payload: Dict[str, Any] = {
        "model": model,
        "messages": messages,
        "stream": False,
        "options": options,
    }
    if format_schema is not None:
        payload["format"] = format_schema

    try:
        with httpx.Client(timeout=OLLAMA_TIMEOUT_SECONDS) as client:
            resp = client.post(f"{OLLAMA_HOST}/api/chat", json=payload)
            resp.raise_for_status()
            data = resp.json()
            return data.get("message", {}).get("content", "")
    except httpx.TimeoutException as exc:
        raise HTTPException(
            status_code=504,
            detail=f"Local Ollama timed out after {int(OLLAMA_TIMEOUT_SECONDS)}s: {exc}",
        )
    except httpx.RequestError as exc:
        raise HTTPException(status_code=503, detail=f"Failed to reach local Ollama: {exc}")
    except httpx.HTTPStatusError as exc:
        raise HTTPException(
            status_code=502,
            detail=f"Ollama returned HTTP {exc.response.status_code}: {exc.response.text}",
        )
    except Exception as exc:
        raise HTTPException(status_code=500, detail=f"Ollama inference error: {exc}")


@app.get("/")
def home():
    ollama_info = get_local_ollama_status()
    return {
        "project": "AI-Based Material Specification Knowledge Retrieval",
        "mode": "100% Local Offline",
        "database_connected": test_connection(),
        "ollama_running": ollama_info["running"],
        "llm_model": ollama_info["active_model"],
        "installed_models": ollama_info["models"],
    }


@app.get("/database-test")
def database_test():
    return {"database_connected": test_connection()}


@app.post("/upload-pdf")
async def upload_pdf(file: UploadFile = File(...)):
    if not file.filename:
        raise HTTPException(400, "No filename provided")

    if Path(file.filename).suffix.lower() != ".pdf":
        raise HTTPException(400, "Only PDF files are allowed")

    file_data = await file.read()
    if len(file_data) > 50 * 1024 * 1024:
        raise HTTPException(413, "PDF must be smaller than 50 MB")

    if not file_data.startswith(b"%PDF-"):
        raise HTTPException(400, "Invalid PDF file")

    file_hash = hashlib.sha256(file_data).hexdigest()
    file_path = None

    try:
        with engine.begin() as connection:
            existing = connection.execute(
                text("SELECT id FROM material_documents WHERE file_hash = :file_hash"),
                {"file_hash": file_hash},
            ).scalar()

            if existing:
                return {"message": "This PDF is already uploaded", "document_id": existing}

        safe_name = Path(file.filename).name
        stored_name = f"{uuid.uuid4().hex}_{safe_name}"
        file_path = UPLOAD_DIR / stored_name

        with open(file_path, "wb") as output:
            output.write(file_data)

        _ensure_chunk_schema()
        pdf_data = extract_pdf_text(str(file_path))

        with engine.begin() as connection:
            document_id = connection.execute(
                text("""
                    INSERT INTO material_documents
                    (file_name, file_path, file_hash, file_size, page_count, processing_status)
                    VALUES
                    (:file_name, :file_path, :file_hash, :file_size, :page_count, :status)
                    RETURNING id
                """),
                {
                    "file_name": safe_name,
                    "file_path": str(file_path),
                    "file_hash": file_hash,
                    "file_size": len(file_data),
                    "page_count": pdf_data["total_pages"],
                    "status": "processed",
                },
            ).scalar_one()

            total_chunks = _store_document_chunks(connection, document_id, pdf_data["pages"])

        return {
            "message": "PDF uploaded and processed successfully",
            "document_id": document_id,
            "filename": safe_name,
            "total_pages": pdf_data["total_pages"],
            "total_chunks": total_chunks,
            "parser": pdf_data.get("parser", "docling"),
        }

    except Exception as error:
        traceback.print_exc()
        if file_path and file_path.exists():
            file_path.unlink()
        raise HTTPException(status_code=500, detail=str(error))


@app.get("/documents")
def get_documents():
    with engine.connect() as connection:
        result = connection.execute(
            text("""
                SELECT id, file_name, page_count, processing_status, uploaded_at
                FROM material_documents
                ORDER BY uploaded_at DESC, id DESC
            """)
        )
        documents = [dict(row) for row in result.mappings().all()]
    return {"documents": documents}


def _strip_hallucinated_references(text_val: str) -> str:
    """Strip any trailing References bibliography section if emitted by the model."""
    if not text_val:
        return ""
    cleaned = re.sub(
        r"\n+(?:#{1,4}\s*|\*{0,2})References\s*:?\*{0,2}\s*\n[\s\S]*$",
        "",
        text_val,
        flags=re.IGNORECASE,
    )
    return cleaned.strip()


@app.post("/documents/{document_id}/summarize")
def summarize_document(document_id: int):
    try:
        doc = _get_document_or_404(document_id)
        all_chunks = _fetch_all_document_chunks_ordered(document_id)
        if not all_chunks:
            raise HTTPException(status_code=404, detail="No text chunks found for this document")

        status = get_local_ollama_status()
        if not status["running"]:
            raise HTTPException(status_code=503, detail="Local Ollama is not running on 127.0.0.1:11434.")

        # (a) Page 1 Scope & Designation chunk
        p1_chunks = [c for c in all_chunks if c.get("page_number") == 1][:1]
        if not p1_chunks:
            p1_chunks = all_chunks[:1]

        # (b) Heat Treatment / General Requirements chunk (prefer Page 2 or clause prose over raw continuation tables)
        p1_ids = {c["id"] for c in p1_chunks}
        ht_keywords = ("heat treatment", "5.2", "6.2", "anneal", "1900", "1040", "surface", "6.1.7", "certification", "16.")
        ht_scored: List[tuple[int, Dict[str, Any]]] = []
        for ch in all_chunks:
            if ch["id"] in p1_ids:
                continue
            low = (ch.get("content") or "").lower()
            hits = sum(2 for kw in ht_keywords if kw in low)
            if "continued" in low and ". . ." in low:
                hits -= 4
            if hits > 0:
                ht_scored.append((hits, ch))
        ht_scored.sort(key=lambda pair: (-pair[0], pair[1].get("page_number") or 10**9, pair[1]["id"]))
        ht_chunks = [ht_scored[0][1]] if ht_scored else []

        # (c) Up to 2 clean Markdown table summaries for Chemical and Mechanical requirements
        table_md_blocks: List[str] = []
        table_pages: set[int] = set()
        pdf_path_str = str(doc.get("file_path") or "")
        if pdf_path_str and Path(pdf_path_str).is_file():
            try:
                det_specs = _extract_grade_specs_by_coords(pdf_path_str, target_grade="")
                g_label = det_specs.get("matched_grade") or "Representative Grade"
                if det_specs.get("matched_uns"):
                    g_label = f"{g_label} (UNS {det_specs['matched_uns']})"
                chem_rows = det_specs.get("chemical_composition") or []
                if chem_rows:
                    c_pg = chem_rows[0].get("source_page") or 0
                    if c_pg:
                        table_pages.add(int(c_pg))
                    lines = [
                        f"[Table 1 (Chemical Requirements) — {g_label}, Page {c_pg}]",
                        "| Element | Min (%) | Max (%) |",
                        "|---|---|---|",
                    ]
                    for r in chem_rows:
                        lines.append(f"| {r['element']} | {r['min_val']} | {r['max_val']} |")
                    table_md_blocks.append("\n".join(lines))
                mech_rows = det_specs.get("mechanical_properties") or []
                if mech_rows:
                    m_pg = mech_rows[0].get("source_page") or 0
                    if m_pg:
                        table_pages.add(int(m_pg))
                    lines = [
                        f"[Table 4 (Tensile Requirements) — {g_label}, Page {m_pg}]",
                        "| Property | Minimum | Maximum |",
                        "|---|---|---|",
                    ]
                    for r in mech_rows:
                        lines.append(f"| {r['property_name']} | {r['min_val']} | {r['max_val']} |")
                    table_md_blocks.append("\n".join(lines))
            except Exception as exc:
                print(f"[Summarize] Deterministic table summary warning: {exc}")

        selected_map: Dict[int, Dict[str, Any]] = {c["id"]: c for c in (p1_chunks + ht_chunks)}
        if not table_md_blocks:
            # Fallback to up to 2 markdown table chunks if PDF coordinate table is unavailable
            tbl_cands = [c for c in all_chunks if c["id"] not in selected_map and "|" in (c.get("content") or "")]
            for tc in tbl_cands[:2]:
                selected_map[tc["id"]] = tc
                table_md_blocks.append(f"[Page {tc.get('page_number')}]\n{tc['content'][:1400]}")
        else:
            for ch in all_chunks:
                if ch.get("page_number") in table_pages and ch["id"] not in selected_map:
                    selected_map[ch["id"]] = ch
                    break

        selected_chunks = sorted(
            selected_map.values(),
            key=lambda c: (c["page_number"] if c["page_number"] is not None else 10**9, c.get("chunk_index", 0), c["id"]),
        )

        raw_p1_ctx = _format_chunks_context(p1_chunks)
        # Strip archival repository watermarks & USDOE-NE approval footnotes from Page 1 before sending to Ollama
        cleaned_p1_lines: List[str] = []
        for ln in raw_p1_ctx.splitlines():
            low_ln = ln.lower()
            if (
                "superseded and replaced" in low_ln
                or "contact astm international" in low_ln
                or "usdoe-ne" in low_ln
            ):
                continue
            cleaned_p1_lines.append(ln)
        p1_ctx = "\n".join(cleaned_p1_lines).strip()[:1050]
        # Prefer General Requirements / Heat Treatment / Testing clauses (e.g. Pages 2, 5, 7) and skip raw Page 4 continuation tables
        clause_ctxs: List[str] = []
        for ch in [pair[1] for pair in ht_scored[:3]]:
            c_raw = ch.get("content") or ""
            c_pg = ch.get("page_number") or 0
            if "continued" in c_raw.lower() and ". . ." in c_raw.lower():
                continue
            m_ht = re.search(r"(?:5\.2|6\.2|heat\s+treatment|anneal|6\.1\.7|11\.|12\.|14\.|16\.\s*certif)", c_raw, re.IGNORECASE)
            if m_ht and len(c_raw) > 800:
                start = max(0, m_ht.start() - 80)
                clause_ctxs.append(f"[Page {c_pg}]\n{c_raw[start:start + 750]}")
            else:
                clause_ctxs.append(f"[Page {c_pg}]\n{c_raw[:750]}")
            if ch["id"] not in selected_map:
                selected_map[ch["id"]] = ch
        prose_ctx = "\n\n".join(part for part in ([p1_ctx] + clause_ctxs[:2]) if part)[:2000]
        table_ctx = "\n\n".join(table_md_blocks[:2])[:1150]
        context_text = f"{prose_ctx}\n\n{table_ctx}".strip()[:3200]

        system_prompt = (
            "Summarize ONLY facts explicitly written in the provided CONTEXT using 4 concise bullet points: "
            "(1) Standard Designation & Scope, "
            "(2) Covered Grades, Product Forms & Intended Service (explicitly extract Clause 1.1's intended service, e.g. high-temperature and general corrosive service), "
            "(3) Chemical & Mechanical Requirements Overview, and "
            "(4) Heat Treatment, Testing & Certification (name the actual tables such as Table 1 and Table 4 along with mandatory hydrostatic/nondestructive electric and flattening tests). "
            "Never invent heat-treatment states like 'as-rolled' or 'as-tempered', "
            "never guess element percentages from unaligned tables, and never emit inline '[Page X] [N]' citation tags."
        )

        messages = [
            {"role": "system", "content": system_prompt},
            {
                "role": "user",
                "content": (
                    f"Document: {doc['file_name']}\n\n"
                    f"CONTEXT:\n{context_text}\n\n"
                    "Provide the 4 concise bullet points strictly grounded in CONTEXT."
                ),
            },
        ]

        raw_summary = _call_ollama_chat(
            model=status["active_model"],
            messages=messages,
            temperature=0.0,
            num_ctx=3072,
            num_predict=500,
            repeat_penalty=1.25,
            top_k=20,
        )
        # Strip any residual bracketed index spam like [Page 4] [1] or dangling [27
        cleaned_summary = re.sub(r"\s*\[Page\s*\d+\](?:\s*\[\d+\])*|\s*\[\d+\]|\s*\[\d+$", "", raw_summary, flags=re.IGNORECASE).strip()
        summary_text = _strip_hallucinated_references(cleaned_summary)

        sources = [
            {
                "id": c["id"],
                "file_name": doc["file_name"],
                "page_number": c["page_number"],
                "content": c["content"][:850],
            }
            for c in selected_chunks
        ]

        return {
            "document_id": doc["id"],
            "file_name": doc["file_name"],
            "summary": summary_text,
            "sources": sources,
        }
    except HTTPException:
        raise
    except Exception as exc:
        traceback.print_exc()
        raise HTTPException(status_code=500, detail=f"Summarization failed: {exc}")


VALID_CHEMICAL_ELEMENTS = {
    "c", "si", "mn", "p", "s", "cr", "ni", "mo", "v", "ti", "al", "cu", "fe", "w", "co", "nb", "b", "n",
    "sn", "pb", "zn", "mg", "zr", "ta", "be", "ce", "la", "as", "sb", "bi", "se", "te", "ca", "o", "h",
    "carbon", "silicon", "manganese", "phosphorus", "phosphorous", "sulfur", "sulphur", "chromium",
    "nickel", "molybdenum", "vanadium", "titanium", "aluminum", "aluminium", "copper", "iron",
    "tungsten", "cobalt", "niobium", "columbium", "boron", "nitrogen", "tin", "lead", "zinc",
    "magnesium", "zirconium", "tantalum", "beryllium", "cerium", "lanthanum", "calcium", "oxygen", "hydrogen",
}

VALID_MECHANICAL_UNITS = {
    "mpa", "kpa", "gpa", "pa", "ksi", "psi", "n/mm2", "n/mm²",
    "hb", "hbs", "hbw", "hrc", "hrb", "hra", "hv", "hs",
    "%", "percent", "j", "kj", "ft-lb", "ft-lbs", "ft·lb",
    "w/m.k", "w/mk", "w/m·k", "w/(m·k)", "w/m-k",
    "g/cm3", "g/cm³", "kg/m3", "kg/m³", "j/kg.k", "j/kg·k",
    "10^-6/k", "µm/m·k", "um/m.k",
}

ALGEBRA_VAR_RE = re.compile(r"^(?:[a-zA-Z]_[a-zA-Z0-9]+|[a-zA-Z]\s*=.*|[tTdDqQvV])$")


def _is_valid_chemical_row(item: ChemicalCompositionItem) -> bool:
    elem = (item.element or "").strip()
    if not elem:
        return False
    tokens = re.findall(r"[A-Za-z]+", elem.lower())
    if not any(tok in VALID_CHEMICAL_ELEMENTS for tok in tokens):
        return False
    has_numeric = bool(re.search(r"\d", item.min_val or "") or re.search(r"\d", item.max_val or ""))
    return has_numeric


def _is_valid_mechanical_row(item: MechanicalPropertyItem) -> bool:
    prop = (item.property_name or "").strip()
    unit_raw = (item.unit or "").strip().lower().replace(" ", "")
    min_v = (item.min_val or "").strip()
    max_v = (item.max_val or "").strip()

    if not prop or ALGEBRA_VAR_RE.match(prop):
        return False
    if "=" in prop or "=" in min_v or "=" in max_v:
        return False
    if not (re.search(r"\d", min_v) or re.search(r"\d", max_v)):
        return False
    if unit_raw not in VALID_MECHANICAL_UNITS:
        return False
    return True


def _filter_extracted_report_tables(report_obj: ReportSchema) -> None:
    report_obj.chemical_composition = [
        row for row in report_obj.chemical_composition if _is_valid_chemical_row(row)
    ]
    report_obj.mechanical_properties = [
        row for row in report_obj.mechanical_properties if _is_valid_mechanical_row(row)
    ]


def _strip_json_fences(raw_text: str) -> str:
    clean = (raw_text or "").strip()
    if clean.startswith("```"):
        clean = re.sub(r"^```(?:json)?\s*|\s*```$", "", clean, flags=re.DOTALL).strip()
    return clean


def _repair_truncated_json(raw_str: str) -> str:
    """Repair truncated JSON from Ollama by closing unclosed strings, brackets, and braces."""
    clean = _strip_json_fences(raw_str)
    first_brace = clean.find("{")
    if first_brace > 0:
        clean = clean[first_brace:]
    if not clean:
        return "{}"

    try:
        json.loads(clean)
        return clean
    except Exception:
        pass

    # Remove dangling backslash if truncated mid-escape
    if clean.endswith("\\"):
        clean = clean[:-1]

    in_string = False
    escape = False
    stack: List[str] = []
    for ch in clean:
        if escape:
            escape = False
            continue
        if ch == "\\" and in_string:
            escape = True
            continue
        if ch == '"':
            in_string = not in_string
            continue
        if not in_string:
            if ch in "{[":
                stack.append(ch)
            elif ch == "}" and stack and stack[-1] == "{":
                stack.pop()
            elif ch == "]" and stack and stack[-1] == "[":
                stack.pop()

    repaired = clean
    if in_string:
        repaired += '"'

    # Trim trailing incomplete key or colon/comma outside strings
    repaired = re.sub(r",\s*\"[^\"]*\"\s*:\s*$", "", repaired)
    repaired = re.sub(r",\s*\"[^\"]*\"\s*$", "", repaired)
    repaired = re.sub(r"[:,]\s*$", "", repaired)

    # Re-compute open brackets/braces on the trimmed string
    in_string = False
    escape = False
    stack = []
    for ch in repaired:
        if escape:
            escape = False
            continue
        if ch == "\\" and in_string:
            escape = True
            continue
        if ch == '"':
            in_string = not in_string
            continue
        if not in_string:
            if ch in "{[":
                stack.append(ch)
            elif ch == "}" and stack and stack[-1] == "{":
                stack.pop()
            elif ch == "]" and stack and stack[-1] == "[":
                stack.pop()

    for opener in reversed(stack):
        repaired += "}" if opener == "{" else "]"

    try:
        json.loads(repaired)
        return repaired
    except Exception:
        return _extract_complete_array_json(clean) or repaired


def _extract_complete_array_json(clean: str) -> str:
    """Extract only complete JSON objects inside top-level arrays via brace matching."""
    extracted: Dict[str, Any] = {}
    for array_key in (
        "metallurgical_properties",
        "equivalent_specifications",
        "chemical_composition",
        "mechanical_properties",
        "equivalent_header_specs",
    ):
        m = re.search(rf'"{array_key}"\s*:\s*\[', clean)
        if not m:
            continue
        arr_items: List[Dict[str, Any]] = []
        pos = m.end()
        while pos < len(clean):
            obj_start = clean.find("{", pos)
            if obj_start == -1:
                break
            next_close = clean.find("]", pos)
            if next_close != -1 and next_close < obj_start:
                break
            depth = 0
            in_s = False
            esc = False
            obj_end = -1
            for idx in range(obj_start, len(clean)):
                c = clean[idx]
                if esc:
                    esc = False
                    continue
                if c == "\\" and in_s:
                    esc = True
                    continue
                if c == '"':
                    in_s = not in_s
                    continue
                if not in_s:
                    if c == "{":
                        depth += 1
                    elif c == "}":
                        depth -= 1
                        if depth == 0:
                            obj_end = idx
                            break
            if obj_end == -1:
                break
            try:
                arr_items.append(json.loads(clean[obj_start : obj_end + 1]))
            except Exception:
                pass
            pos = obj_end + 1
        if arr_items:
            extracted[array_key] = arr_items
    return json.dumps(extracted) if extracted else ""


def _validate_part_with_repair(schema_cls, raw_str: str):
    repaired = _repair_truncated_json(raw_str)
    try:
        return schema_cls.model_validate_json(repaired)
    except Exception:
        partial_json = _extract_complete_array_json(_strip_json_fences(raw_str))
        if partial_json:
            return schema_cls.model_validate_json(partial_json)
        raise


def _default_metallurgical_fallback() -> List[MetallurgicalPropertyItem]:
    defaults = [
        ("5.1", "Austenite grain size"),
        ("5.2", "Inclusion rating"),
        ("5.3", "Microstructure"),
        ("5.4", "Freedom from defects"),
        ("5.5", "Depth of decarburization"),
        ("5.6", "Heat treatment condition as supplied"),
        ("5.7", "Surface condition"),
        ("5.8", "Test certificate"),
    ]
    return [
        MetallurgicalPropertyItem(
            clause=c,
            parameter=p,
            requirement="Not specified in source document",
            source_page=0,
        )
        for c, p in defaults
    ]


def _score_chunk_keywords(chunk: Dict[str, Any], keywords: List[str], topic: str = "") -> int:
    text_low = (chunk.get("content") or "").lower()
    score = sum(2 for kw in keywords if kw in text_low)
    if "|" in text_low:
        score += 3
    if topic:
        for tok in re.findall(r"[A-Za-z0-9\-]+", topic.lower()):
            if len(tok) >= 2 and tok in text_low:
                score += 4
    return score


def _fetch_all_document_chunks_ordered(document_id: int) -> List[Dict[str, Any]]:
    with engine.connect() as connection:
        rows = connection.execute(
            text("""
                SELECT dc.id, dc.chunk_index, dc.page_number,
                       COALESCE(dc.chunk_text, dc.content) AS content,
                       COALESCE(dc.parent_text, dc.chunk_text, dc.content) AS parent_text,
                       md.file_name
                FROM document_chunks dc
                JOIN material_documents md ON dc.document_id = md.id
                WHERE dc.document_id = :doc_id
                ORDER BY dc.page_number ASC NULLS LAST, dc.id ASC
            """),
            {"doc_id": document_id},
        ).mappings().all()
    return [dict(r) for r in rows]


def _compact_table_chunk(
    chunk_text: str,
    topic: str = "",
    max_table_chars: int = 1800,
    include_elongation_footer: bool = False,
) -> str:
    """Keep table headers + topic/flagship rows (and optional elongation footers) within max_table_chars."""
    if not chunk_text or len(chunk_text) <= max_table_chars or "|" not in chunk_text:
        return chunk_text

    lines = chunk_text.splitlines()
    prefix_lines: List[str] = []
    table_lines: List[str] = []
    footer_lines: List[str] = []
    seen_table = False
    in_table = False
    for ln in lines:
        s = ln.lstrip()
        is_tbl = s.startswith("|") and "|" in s[1:]
        if is_tbl:
            seen_table = True
            in_table = True
            table_lines.append(ln)
        elif not seen_table:
            prefix_lines.append(ln)
        else:
            in_table = False
            footer_lines.append(ln)

    if len(table_lines) <= 3:
        return chunk_text[:max_table_chars]

    if len(table_lines) >= 2 and re.match(r"^\s*\|[\s:\-\|]+\|\s*$", table_lines[1]):
        header_rows = table_lines[:2]
        body_rows = table_lines[2:]
    else:
        header_rows = table_lines[:1]
        body_rows = table_lines[1:]

    selected_body: List[str] = []
    if topic and topic.strip():
        toks = [t.lower() for t in re.findall(r"[A-Za-z0-9\-]+", topic) if len(t) >= 2]
        selected_body = [r for r in body_rows if any(tok in r.lower() for tok in toks)]
    else:
        flagship_toks = ("tp304", "s30400", "tp316", "s31600")
        selected_body = [r for r in body_rows if any(tok in r.lower() for tok in flagship_toks)]

    if not selected_body:
        selected_body = body_rows[:5]
    else:
        selected_body = selected_body[:6]

    extra_rows: List[str] = []
    if include_elongation_footer:
        selected_set = set(selected_body)
        for r in body_rows:
            if "elongation" in r.lower() and r not in selected_set:
                extra_rows.append(r)
        for fl in footer_lines:
            if "elongation" in fl.lower() or "note" in fl.lower():
                extra_rows.append(fl)

    rebuilt = "\n".join(prefix_lines + header_rows + selected_body + extra_rows).strip()
    if len(rebuilt) > max_table_chars:
        return rebuilt[:max_table_chars]
    return rebuilt


def _clean_pdf_title_footnotes(text_val: str) -> str:
    """Remove trailing footnote digits glued to title words (e.g. 'Pipes1' -> 'Pipes')."""
    if not text_val:
        return ""
    cleaned = re.sub(r"\b([A-Za-z]{3,})\d+\b", r"\1", text_val)
    return " ".join(cleaned.split()).strip()


def _extract_pdf_qual_fallbacks(
    pdf_path: str,
    all_chunks: List[Dict[str, Any]],
    matched_grade: str = "",
    matched_uns: str = "",
) -> Dict[str, Any]:
    """Deterministically extract Page 1 scope/title, metallurgical clause snippets, and grounded equivalents."""
    pages_text: List[tuple[int, str]] = []
    if pdf_path and Path(pdf_path).is_file():
        try:
            with pymupdf.open(pdf_path) as doc:
                for idx in range(len(doc)):
                    pages_text.append((idx + 1, doc[idx].get_text("text") or ""))
        except Exception:
            pages_text = []

    if not pages_text:
        by_pg: Dict[int, List[str]] = {}
        for ch in all_chunks:
            pg = int(ch.get("page_number") or 1)
            by_pg.setdefault(pg, []).append(ch.get("content") or "")
        pages_text = [(pg, "\n".join(parts)) for pg, parts in sorted(by_pg.items())]

    full_text = "\n".join(t for _, t in pages_text)
    p1_text = pages_text[0][1] if pages_text else ""

    # Clean designation & scope from Page 1
    designation = ""
    m_desig = re.search(r"Designation:\s*([^\n]+)", p1_text, re.IGNORECASE)
    if m_desig:
        designation = _clean_pdf_title_footnotes(m_desig.group(1))
    scope_desc = ""
    m_scope = re.search(r"(1\.1\s+This\s+specification[^\n]*(?:\n[^\n]+){0,3})", p1_text, re.IGNORECASE)
    if m_scope:
        scope_desc = _clean_pdf_title_footnotes(m_scope.group(1))

    # Extract relevant clause snippets for Call 2 context & deterministic fallbacks
    clause_keywords = (
        "heat treatment", "annealing", "solution annealed", "grain size",
        "surface", "scale", "workmanship", "tension test", "flattening",
        "hydrostatic", "nondestructive", "certification", "test report",
        "supplementary", "asme", "sa-", "uns", "aws",
    )
    matched_snippets: List[tuple[int, str]] = []
    for pg, ptxt in pages_text:
        paras = [ " ".join(p.split()) for p in re.split(r"\n\s*\n", ptxt) if p.strip() ]
        for p in paras:
            low = p.lower()
            if any(kw in low for kw in clause_keywords):
                matched_snippets.append((pg, _clean_pdf_title_footnotes(p)))

    def _clean_clause_text(txt: str) -> str:
        t = (txt or "").replace("ﬁ", "fi").replace("ﬂ", "fl")
        t = re.sub(r"([A-Za-z]{2,})-\s+([a-z]{2,})", r"\1\2", t)
        return _clean_pdf_title_footnotes(" ".join(t.split()))

    def _clean_met_cell_text(txt: str) -> str:
        """Strip raw PDF clause headers and clipped trailing section numbers from Section 5 cells."""
        t = _clean_clause_text(txt)
        t = re.sub(
            r"^(?:\d+(?:\.\d+)*\.?\s*(?:Grain\s+Size|Heat\s+Treatment|Workmanship,\s*Finish,\s*and\s*Appearance|Certification|Materials\s+and\s+Manufacture|Mechanical\s+Tests[^:]*)\s*[:—\-]?\s*)+",
            "",
            t,
            flags=re.IGNORECASE,
        )
        t = re.sub(r"^(?:\d+\.\d+(?:\.\d+)?\s+)+", "", t)
        t = re.sub(r"\s+\d+\.$", "", t)
        return " ".join(t.split()).strip()

    def _find_clause_snippet(patterns: List[str], max_len: int = 340) -> tuple[str, int]:
        for pat in patterns:
            for pg, ptxt in pages_text:
                clean_p = _clean_clause_text(ptxt)
                m = re.search(pat, clean_p, re.IGNORECASE)
                if m:
                    end_idx = min(len(clean_p), max(m.end() + 80, m.start() + max_len))
                    snip = clean_p[m.start():end_idx].strip()
                    last_dot = snip.rfind(". ")
                    if last_dot >= max(80, m.end() - m.start()):
                        snip = snip[:last_dot + 1]
                    snip = _clean_met_cell_text(snip)
                    if len(snip) >= 12:
                        return snip, pg
        return "", 0

    def _has_in_pdf(pat: str) -> int:
        for pg, ptxt in pages_text:
            if re.search(pat, _clean_clause_text(ptxt), re.IGNORECASE):
                return pg
        return 0

    clause_pages_found: set[int] = set()
    clause_fallbacks: Dict[str, tuple[str, int]] = {}

    # 5.1 Austenite grain size
    pg_gs = _has_in_pdf(r"(?:6\.3|11\.3)\s+Grain\s+Size") or _has_in_pdf(r"ASTM\s*E\s*112|Test\s+Methods\s+E\s*112")
    if pg_gs:
        clause_pages_found.add(pg_gs)
        is_h_grade = bool(matched_grade and re.search(r"H\b|S32615", matched_grade, re.IGNORECASE))
        if not is_h_grade and _has_in_pdf(r"304H.*316H|TP309H.*TP310H|S32615"):
            g_label = matched_grade or "the selected grade"
            clause_fallbacks["5.1"] = (
                f"Not mandated for standard Grade {g_label}. Per Clause 6.3 (ASTM E 112), grain size No. 7 or coarser "
                "applies to H-grades (304H, 316H, 321H, 347H, 348H); No. 6 or coarser to TP309H/TP310H; No. 3 or finer to UNS S32615.",
                pg_gs,
            )
        else:
            clause_fallbacks["5.1"] = _find_clause_snippet([
                r"(?:6\.3|11\.3)\s+Grain\s+Size.{0,220}?(?:E\s*112|No\.\s*\d+|tubes|pipes)",
                r"grain\s+size.{0,180}?(?:ASTM|E\s*112|No\.\s*\d+)",
            ])

    # 5.3 Microstructure (only for austenitic stainless steel standards with Heat Treatment clause, or explicit Microstructure clause)
    pg_ht = _has_in_pdf(r"(?:5\.2|6\.2)\s+Heat\s+Treatment") or _has_in_pdf(r"1900\s*°?\s*F\s*\[?\s*1040\s*°?\s*C")
    if pg_ht:
        clause_pages_found.add(pg_ht)
    if re.search(r"austenitic\s+stainless\s+steel", p1_text, re.IGNORECASE) and pg_ht:
        clause_fallbacks["5.3"] = (
            "Austenitic stainless steel microstructure; solution annealed and quenched/rapidly cooled at a rate sufficient to prevent reprecipitation of carbides.",
            pg_ht,
        )
    else:
        ms_snip, ms_pg = _find_clause_snippet([r"(?:microstructure|metallography)\s*[:—\-].{15,220}"])
        if ms_snip:
            clause_fallbacks["5.3"] = (ms_snip, ms_pg)

    # 5.4 Freedom from defects (11.1 tension, 11.2 flattening/guided bend, 12.1 hydrostatic/nondestructive)
    pg_11 = _has_in_pdf(r"11\.1\b.{0,40}tension|11\.2\s+Flattening")
    pg_12 = _has_in_pdf(r"12\.1\s+Each\s+pipe\s+shall\s+be\s+subjected")
    if pg_11:
        clause_pages_found.add(pg_11)
    if pg_12:
        clause_pages_found.add(pg_12)
    if pg_11 or pg_12:
        defect_parts: List[str] = []
        if _has_in_pdf(r"11\.1\b.{0,40}tension"):
            defect_parts.append("tension test (Clause 11.1)")
        if _has_in_pdf(r"11\.2\s+Flattening|transverse-guided\s+bend"):
            defect_parts.append("flattening or transverse-guided bend test (Clause 11.2)")
        if pg_12:
            defect_parts.append("100% hydrostatic or nondestructive electric test per Specification A 999/A 999M (Clause 12.1)")
        if defect_parts:
            clause_fallbacks["5.4"] = (
                "Subjected to " + ", ".join(defect_parts[:-1]) + (", and " if len(defect_parts) > 1 else "") + defect_parts[-1] + ".",
                pg_12 or pg_11,
            )

    # 5.6 Heat treatment condition as supplied
    if pg_ht and _has_in_pdf(r"1900\s*°?\s*F\s*\[?\s*1040\s*°?\s*C"):
        clause_fallbacks["5.6"] = (
            "Furnished in the heat-treated condition: heated to a minimum temperature of 1900°F [1040°C] and quenched in water or rapidly cooled by other means (Clause 5.2.1 & Table 2).",
            pg_ht,
        )
    else:
        clause_fallbacks["5.6"] = _find_clause_snippet([
            r"(?:5\.2|6\.2)\s+Heat\s+Treatment.{0,380}?(?:1900|1040|anneal|quench|cool)",
            r"solution\s+annealed.{0,160}",
        ], max_len=380)

    # 5.7 Surface condition as supplied (Clause 6.1.7 cleanliness + Clause 14.1 workmanship/grinding)
    pg_surf = _has_in_pdf(r"6\.1\.7\s+The\s+pipe\s+shall\s+be\s+free\s+of\s+scale")
    pg_work = _has_in_pdf(r"14\.\s*Workmanship,\s*Finish,\s*and\s*Appearance")
    if pg_surf:
        clause_pages_found.add(pg_surf)
    if pg_work:
        clause_pages_found.add(pg_work)
    if pg_surf or pg_work:
        surf_parts: List[str] = []
        if pg_surf:
            surf_parts.append(
                "Free of scale and contaminating exogenous iron particles; pickling, blasting, or surface finishing is not mandatory when bright annealed, and passivation may be specified (Clause 6.1.7)."
            )
        if pg_work:
            surf_parts.append(
                "Reasonably straight with a workmanlike finish; imperfections may be removed by grinding provided wall thickness remains within Section 9 of A 999/A 999M (Clause 14.1)."
            )
        clause_fallbacks["5.7"] = (" ".join(surf_parts), pg_surf or pg_work)

    # 5.8 Test Certificate (Clauses 4.1.9 & 16.1)
    pg_cert = _has_in_pdf(r"16\.\s*Certif\w*")
    if pg_cert:
        clause_pages_found.add(pg_cert)
        if _has_in_pdf(r"A\s*999/A\s*999M") and _has_in_pdf(r"hydrostatically\s+tested"):
            c_ref = "Clauses 4.1.9 & 16.1" if _has_in_pdf(r"4\.1\.9") else "Clause 16.1"
            clause_fallbacks["5.8"] = (
                f"Test report / certification required per Specification A 999/A 999M, stating whether hydrostatic or nondestructive electric testing was performed ({c_ref}).",
                pg_cert,
            )
    if "5.8" not in clause_fallbacks:
        clause_fallbacks["5.8"] = _find_clause_snippet([
            r"16\.\s*Certif\w*.{0,220}?A\s*999/A\s*999M",
            r"(?:4\.1\.9|certification).{0,180}?A\s*999/A\s*999M",
        ])

    # Grounded equivalents from PDF cross-references
    grounded_eqs: List[Dict[str, Any]] = []
    m_asme = re.search(r"ASME\s+Boiler[^\n]*?(SA-\d+)", full_text, re.IGNORECASE) or re.search(r"\b(SA-\d{2,4})\b", full_text)
    if m_asme:
        grounded_eqs.append({
            "country": "USA",
            "standard_body": "ASME",
            "grade": m_asme.group(1).upper(),
            "source_page": 1,
        })
    if matched_uns:
        grounded_eqs.append({
            "country": "USA",
            "standard_body": "UNS",
            "grade": matched_uns.upper(),
            "source_page": 3 if any(pg == 3 for pg, _ in pages_text) else 1,
        })
    m_aws = re.search(r"\bAWS\s+(A5\.\d+)\s*[,:]?\s*(E[A-Z0-9\-]+)", full_text)
    if m_aws:
        grounded_eqs.append({
            "country": "USA",
            "standard_body": f"AWS {m_aws.group(1)}",
            "grade": m_aws.group(2),
            "source_page": 1,
        })

    # Pack focused <= 3,800 char context for Call 2
    ctx_parts: List[str] = []
    used_pages: set[int] = set()
    total_len = 0
    if p1_text:
        p1_snip = _clean_pdf_title_footnotes(p1_text[:950])
        ctx_parts.append(f"[Page 1 | Scope & Designation]\n{p1_snip}")
        used_pages.add(1)
        total_len += len(ctx_parts[-1])

    for pg, snip in matched_snippets:
        if pg == 1 and snip[:60] in (ctx_parts[0] if ctx_parts else ""):
            continue
        block = f"[Page {pg}]\n{snip[:480]}"
        if total_len + len(block) + 2 > 3800:
            break
        ctx_parts.append(block)
        used_pages.add(pg)
        total_len += len(block) + 2

    return {
        "designation": designation,
        "scope_desc": scope_desc,
        "clause_fallbacks": clause_fallbacks,
        "grounded_eqs": grounded_eqs,
        "ctx_qual": "\n\n".join(ctx_parts)[:3800],
        "used_pages": used_pages | clause_pages_found,
    }


def _is_plausible_equivalent(target_grade: str, sb: str, eq_g: str) -> bool:
    """Reject duplex/garbled codes and obvious cross-grade mismatches (e.g. 1.4301 on TP348)."""
    tg = (target_grade or "").upper()
    eg = (eq_g or "").strip()
    if not eg or re.match(r"^S\s+\d{3}$", eg, re.IGNORECASE):
        return False
    # Reject duplex/super-duplex codes unless target itself is duplex
    is_duplex_target = bool(re.search(r"2205|2505|2507|32205|32750|DUPLEX", tg))
    if not is_duplex_target and re.search(r"\b(?:1\.4410|1\.4460|1\.4462|1\.4501|2505|X2CrNiMoCuN25)\b", eg, re.IGNORECASE):
        return False
    # Cross-family mismatch guards for common 300-series austenitic grades
    family_mismatches = [
        ("304", r"\b(?:1\.4301|1\.4306|1\.4307|X5CrNi18-10|SUS\s*304|304S\d{2})\b"),
        ("316", r"\b(?:1\.4401|1\.4404|SUS\s*316|316S\d{2})\b"),
        ("321", r"\b(?:1\.4541|SUS\s*321|321S\d{2})\b"),
        ("347", r"\b(?:1\.4550|SUS\s*347|347S\d{2})\b"),
    ]
    for fam, pat in family_mismatches:
        if fam not in tg and re.search(pat, eg, re.IGNORECASE):
            # Only reject if target is another known 300-series grade
            if re.search(r"(?:TP|S)?3(?:0[49]|1[067]|21|47|48)", tg):
                return False
    return True


def _fetch_missing_equivalents_from_web(
    standard_code: str,
    grade: str,
    model: Optional[str] = None,
) -> List[Dict[str, Any]]:
    """Query DuckDuckGo via ddgs (8s timeout, 2-query fallback) and parse equivalents via Ollama JSON."""
    g_clean = (grade or standard_code or "").strip()
    if not g_clean:
        return []
    queries = [
        f"{g_clean} stainless steel equivalent grades DIN EN JIS IS BS UNS ASME",
        f'"{g_clean}" equivalent material DIN 1.4301 JIS SUS304 BS 304S31',
    ]

    results: List[Dict[str, Any]] = []
    try:
        from ddgs import DDGS
        with DDGS(timeout=8) as ddgs:
            for q in queries:
                batch = list(ddgs.text(q, max_results=6))
                if batch:
                    results.extend(batch)
                    break
    except Exception as exc:
        print(f"[WebEnrich] ddgs lookup skipped ({exc})")
        return []

    print(f"[WebEnrich] grade={g_clean} hits={len(results)}")
    snippets: List[str] = []
    for res in results:
        title = str(res.get("title") or "").strip()
        body = str(res.get("body") or "").strip()
        if title or body:
            snippets.append(f"- {title}: {body}")

    if not snippets:
        return []

    resolved_model = model
    if not resolved_model:
        try:
            st = get_local_ollama_status()
            if st.get("running") and st.get("active_model"):
                resolved_model = st["active_model"]
        except Exception:
            resolved_model = None
    if not resolved_model:
        return []

    prompt_text = "\n".join(snippets)[:2400]
    sys_msg = (
        "You are a Metallurgical Standards Engineer. Extract international equivalent steel grades "
        "from the web search snippets into strict JSON:\n"
        '{"equivalents": [{"country": "Germany / Europe", "standard_body": "DIN / EN / Werkstoff", "equivalent_grade": "1.4301 / X5CrNi18-10"}]}\n'
        "Rules:\n"
        "- Output COMPLETE official grade designations (e.g. '304S31' for BS, '04Cr18Ni10' for IS, 'SUS 304' for JIS, '1.4301 / X5CrNi18-10' for DIN / EN / Werkstoff). NEVER output truncated codes like '304S'.\n"
        "- Combine DIN, EN, and Werkstoff (e.g. 1.4301 / X5CrNi18-10) into ONE entry instead of repeating 1.4301.\n"
        f"- NEVER include the primary source standard/grade itself (do NOT list {grade} or {standard_code}).\n"
        "- Omit any entry with missing or '—' values."
    )
    try:
        raw_out = _call_ollama_chat(
            model=resolved_model,
            messages=[
                {"role": "system", "content": sys_msg},
                {"role": "user", "content": f"TARGET: {grade} ({standard_code})\n\nSNIPPETS:\n{prompt_text}"},
            ],
            format_schema="json",
            temperature=0.0,
            num_ctx=2048,
            num_predict=600,
        )
        parsed = json.loads(_repair_truncated_json(raw_out))
        raw_eqs = parsed.get("equivalents") or []
    except Exception as exc:
        print(f"[WebEnrich] Ollama parse skipped ({exc})")
        return []

    primary_grade_low = (grade or "").strip().lower()
    cleaned: List[Dict[str, Any]] = []
    seen: set[tuple[str, str]] = set()
    seen_core_grades: set[str] = set()
    for item in raw_eqs:
        if not isinstance(item, dict):
            continue
        country = str(item.get("country") or "").strip()
        sb = str(item.get("standard_body") or "").strip()
        eq_g = str(item.get("equivalent_grade") or item.get("grade") or "").strip()
        if not country or not sb or not eq_g:
            continue
        if any(v in {"-", "—", "–", "...", "N/A", "n/a"} for v in (country, sb, eq_g)):
            continue
        # Reject truncated BS/grade codes like '304S' (digits followed only by trailing 'S')
        if re.match(r"^\d{3,4}S$", eq_g, re.IGNORECASE):
            continue
        # Collapse duplicated prefixes like 'SUS SUS 348' -> 'SUS 348' or 'JIS SUS 348' -> 'SUS 348'
        eq_g = re.sub(r"\b([A-Z]{2,5})\s+\1\b", r"\1", eq_g, flags=re.IGNORECASE).strip()
        if sb and eq_g.upper().startswith(f"{sb.upper()} "):
            eq_g = eq_g[len(sb):].strip()
        # Reject mismatched/duplex/garbled equivalents for the target grade
        if not _is_plausible_equivalent(grade, sb, eq_g):
            continue
        # Never list the primary PDF standard/grade as an external web equivalent
        if "astm" in sb.lower() and (eq_g.lower() == primary_grade_low or "a 312" in eq_g.lower() or "a312" in eq_g.lower()):
            continue
        # Classify BS grades (e.g. 304S31, 316S31, 316S11) strictly as UK / BS; combine DIN / EN / Werkstoff
        if re.search(r"\b\d{3}S\d{2}\b", eq_g, re.IGNORECASE):
            country = "UK"
            sb = "BS"
        elif sb.upper() == "JIS":
            country = "Japan"
        elif any(tok in sb.upper() for tok in ("DIN", "WERKSTOFF")) or re.match(
            r"^(?:EN(?:\s*\d*)?|EN\s*/\s*DIN|DIN\s*/\s*EN)$", sb.strip(), re.IGNORECASE
        ):
            sb = "DIN / EN / Werkstoff"
            country = country or "Germany / Europe"
        core_tok = eq_g.split("/")[0].strip().lower()
        if core_tok in seen_core_grades:
            continue
        key = (sb.lower(), eq_g.lower())
        if key in seen:
            continue
        seen.add(key)
        seen_core_grades.add(core_tok)
        cleaned.append({
            "country": country,
            "standard_body": sb,
            "grade": eq_g,
            "source_page": 0,
            "verification_status": "Enriched (Web Reference)",
        })
    return cleaned


@app.post("/documents/{document_id}/report")
def generate_document_report(
    document_id: int,
    payload: Optional[DocumentReportRequest] = Body(default=None),
):
    try:
        status = get_local_ollama_status()
        if not status["running"]:
            raise HTTPException(status_code=503, detail="Local Ollama is not running on 127.0.0.1:11434.")

        doc = _get_document_or_404(document_id)
        topic = payload.topic.strip() if payload and payload.topic else ""

        all_chunks = _fetch_all_document_chunks_ordered(document_id)
        if not all_chunks:
            raise HTTPException(status_code=404, detail="No text chunks found for this document")

        # --- 1. Deterministic Table Extraction (2. SPECIFICATIONS & 4. MECHANICAL PROPERTIES) ---
        det_tables: Dict[str, Any] = {
            "matched_grade": "",
            "other_grades": [],
            "chemical_composition": [],
            "mechanical_properties": [],
        }
        pdf_path_str = str(doc.get("file_path") or "")
        if pdf_path_str and Path(pdf_path_str).is_file():
            try:
                t_det = time.perf_counter()
                det_tables = _extract_grade_specs_by_coords(pdf_path_str, target_grade=topic)
                print(
                    f"[Report] Deterministic table parse finished in {time.perf_counter() - t_det:.2f}s "
                    f"(grade={det_tables['matched_grade'] or 'default'}, "
                    f"chem={len(det_tables['chemical_composition'])}, mech={len(det_tables['mechanical_properties'])})"
                )
            except Exception as exc:
                print(f"[Report] Deterministic table extraction warning: {exc}")

        # Out-of-document grade guard: never fabricate limits or pull unrelated equivalents if grade is absent
        if topic and not det_tables.get("matched_grade") and not det_tables.get("mechanical_properties") and not det_tables.get("chemical_composition"):
            t_pats = _build_grade_patterns(_expand_grade_hint(topic))
            found_in_chunks = any(
                p.search(c.get("content") or "")
                for c in all_chunks
                for p in t_pats
            )
            if t_pats and not found_in_chunks:
                not_found_report = {
                    "scope_description": f"Requested grade '{topic}' was not found in {doc['file_name']}.",
                    "material_code": f"{topic} (Not found in source document)",
                    "colour_code": "—",
                    "equivalent_header_specs": [],
                    "chemical_composition": [],
                    "composition_footnote": "",
                    "mechanical_properties": [],
                    "metallurgical_properties": [
                        {
                            "clause": c,
                            "parameter": p,
                            "requirement": "Not specified in source document.",
                            "source_page": 0,
                            "verification_status": "Check Page",
                            "source_excerpt": "",
                        }
                        for c, p in [
                            ("5.1", "Austenite grain size"),
                            ("5.2", "Inclusion Rating"),
                            ("5.3", "Microstructure"),
                            ("5.4", "Freedom from defects"),
                            ("5.5", "Depth of decarburization"),
                            ("5.6", "Heat treatment condition as supplied"),
                            ("5.7", "Surface condition as supplied"),
                            ("5.8", "Test Certificate"),
                        ]
                    ],
                    "equivalent_specifications": [],
                    "pages_analyzed": [],
                }
                return {
                    "document_id": doc["id"],
                    "file_name": doc["file_name"],
                    "page_count": doc["page_count"],
                    "topic": topic,
                    "generated_at": datetime.now(timezone.utc).isoformat(),
                    "report": not_found_report,
                    "sources": [],
                }

        # --- 2. Diverse Chunk Retrieval (top-8, max 2/page) + Deterministic Clause Guardrails ---
        p1_chunks = [c for c in all_chunks if c.get("page_number") == 1][:2]
        search_q = topic or "scope chemical composition tensile yield strength elongation charpy heat treatment certification"
        try:
            raw_ret = retrieve_adaptive_context(document_id, search_q, top_k=16)
        except Exception:
            raw_ret = []
        diverse_chunks: List[Dict[str, Any]] = []
        div_pg_counts: Dict[int, int] = {}
        for ch in raw_ret:
            pg = int(ch.get("page_number") or 0)
            if div_pg_counts.get(pg, 0) >= 2:
                continue
            div_pg_counts[pg] = div_pg_counts.get(pg, 0) + 1
            diverse_chunks.append(ch)
            if len(diverse_chunks) >= 8:
                break

        qual_meta = _extract_pdf_qual_fallbacks(
            pdf_path_str,
            all_chunks,
            matched_grade=det_tables.get("matched_grade") or topic or "",
            matched_uns=det_tables.get("matched_uns") or "",
        )
        qual_keywords = (
            "scope", "1.1", "asme", "sa-", "heat treatment", "anneal", "quenching",
            "grain size", "6.3", "austenite", "tension test", "flattening", "hydrostatic",
            "nondestructive", "11.", "12.", "surface", "scale", "workmanship", "14.", "15.", "16.",
            "certification", "test report", "supplementary", "s7", "s9", "decarburization", "aws", "uns",
        )
        qual_scored: List[tuple[int, Dict[str, Any]]] = []
        p1_ids = {c["id"] for c in p1_chunks}
        for ch in all_chunks:
            if ch["id"] in p1_ids:
                continue
            low = (ch.get("content") or "").lower()
            hits = sum(2 for kw in qual_keywords if kw in low)
            if "grain size" in low or "6.3" in low:
                hits += 4
            if "heat treatment" in low or "anneal" in low:
                hits += 3
            if "certification" in low or "16." in low or "4.1.9" in low:
                hits += 3
            if hits > 0:
                qual_scored.append((hits, ch))

        qual_scored.sort(key=lambda pair: (-pair[0], pair[1].get("page_number") or 10**9, pair[1]["id"]))
        qual_candidates = p1_chunks + [pair[1] for pair in qual_scored]
        if not qual_candidates:
            qual_candidates = all_chunks[:4]

        qual_chunks = sorted(
            _pack_chunks(qual_candidates, max_chars=3800),
            key=lambda c: (c["page_number"] if c["page_number"] is not None else 10**9, c.get("chunk_index", 0), c["id"]),
        )

        # Include table source pages & qual pages in selected_chunks for verification & pages_analyzed
        det_pages = {
            int(r["source_page"])
            for r in (det_tables["chemical_composition"] + det_tables["mechanical_properties"])
            if int(r.get("source_page") or 0) > 0
        }
        selected_map: Dict[int, Dict[str, Any]] = {ch["id"]: ch for ch in (qual_chunks + diverse_chunks)}
        for ch in all_chunks:
            if ch.get("page_number") in (det_pages | qual_meta["used_pages"]) and ch["id"] not in selected_map:
                selected_map[ch["id"]] = ch
        selected_chunks = sorted(
            selected_map.values(),
            key=lambda c: (c["page_number"] if c["page_number"] is not None else 10**9, c.get("chunk_index", 0), c["id"]),
        )

        grade_label = det_tables.get("matched_grade") or topic
        if det_tables.get("matched_uns") and det_tables["matched_uns"] not in grade_label:
            grade_label = f"{grade_label} (UNS {det_tables['matched_uns']})".strip()
        topic_line = f"FOCUS TOPIC / GRADE: {grade_label}\n" if grade_label else ""
        if qual_meta["ctx_qual"] and len(qual_meta["ctx_qual"]) >= 800 and not topic:
            ctx_qual = qual_meta["ctx_qual"][:3800]
        elif diverse_chunks and not qual_meta["designation"]:
            ctx_qual = _format_chunks_context(p1_chunks + diverse_chunks)[:3800]
        else:
            ctx_qual = qual_meta["ctx_qual"] or _format_chunks_context(qual_chunks + diverse_chunks)[:3800]

        mech_prompt_hint = (
            ""
            if det_tables["mechanical_properties"]
            else '  "mechanical_properties": [{"property_name": "Yield Strength", "min_val": "36 ksi", "max_val": "—", "unit": "", "source_page": 1}],\n'
        )
        sys_prompt_qual = (
            "You are a Senior Metallurgical Specification Engineer. "
            "Extract ONLY factual Scope (1. Scope), Metallurgical Properties (5.1-5.8), and Equivalent Specifications (6. Equivalent Specifications) "
            "strictly from the provided PDF excerpts. Return ONLY valid JSON with NO extra commentary and NEVER output literal '...' placeholders.\n"
            "REQUIRED JSON KEYS:\n"
            "{\n"
            '  "standard_code": "exact grade, UNS code, and standard designation from PDF, e.g. TP304 (UNS S30400) - ASTM A 312/A 312M - 01a",\n'
            '  "scope_description": "actual scope sentence from Section 1.1 on Page 1",\n'
            '  "colour": "—",\n'
            '  "header_equivalents": [{"spec": "grade or spec", "standard": "standard body"}],\n'
            '  "composition_footnote": "",\n'
            + mech_prompt_hint +
            '  "metallurgical_properties": [{"clause": "5.1", "parameter": "Austenite grain size", "requirement": "concise factual requirement from PDF or Not specified in source document.", "source_page": 0}],\n'
            '  "equivalent_specifications": [{"country": "USA", "standard_body": "ASME", "equivalent_grade": "SA-312", "source_page": 1}]\n'
            "}\n"
            "STRICT PDF-ONLY RULES:\n"
            "- NEVER invent clause numbers or output literal '...' in any field.\n"
            "- NEVER output generic filler in scope_description; use the actual Section 1.1 scope sentence from Page 1.\n"
            "- Populate metallurgical_properties strictly for clauses '5.1' through '5.8':\n"
            "  5.1 Austenite grain size, 5.2 Inclusion Rating, 5.3 Microstructure, "
            "5.4 Freedom from defects, 5.5 Depth of decarburization, "
            "5.6 Heat treatment condition as supplied, 5.7 Surface condition as supplied, "
            "5.8 Test Certificate.\n"
            "  Use 'Not specified in source document.' (source_page: 0) ONLY when no clause exists in the PDF.\n"
            "- equivalent_specifications: Include ONLY genuine metallurgical standards (ASME, UNS, DIN/EN, JIS, IS, BS, GB, AFNOR) printed in the PDF—NEVER report titles like NIST NCSTAR or single-letter codes."
        )
        msg_qual = [
            {"role": "system", "content": sys_prompt_qual},
            {
                "role": "user",
                "content": f"DOCUMENT: {doc['file_name']} ({doc['page_count']} pages)\n{topic_line}\nEXCERPTS:\n{ctx_qual}\n\nExtract JSON.",
            },
        ]

        print(f"[Report] Qualitative LLM call starting (context={len(ctx_qual)} chars)...")
        t_llm = time.perf_counter()
        raw_qual = _call_ollama_chat(
            model=status["active_model"],
            messages=msg_qual,
            format_schema="json",
            temperature=0.0,
            num_ctx=3072,
            num_predict=1600,
        )
        print(f"[Report] Qualitative LLM call finished in {time.perf_counter() - t_llm:.1f}s")

        def _extract_p1_scope() -> str:
            if not p1_chunks:
                return ""
            p1_raw = re.sub(r"\[Page \d+ \| Heading: [^\]]+\]\s*", "", p1_chunks[0].get("content") or "").strip()
            p1_lines = [ln.strip() for ln in p1_raw.splitlines() if ln.strip() and not ln.strip().startswith("|")]
            return " ".join(p1_lines[:4])[:450].strip()

        def _normalize_qual_dict(raw_dict: Dict[str, Any]) -> ReportQualitativeSchema:
            hdrs_raw = raw_dict.get("header_equivalents") or raw_dict.get("equivalent_header_specs") or []
            norm_hdrs = []
            for h in hdrs_raw[:5]:
                if isinstance(h, dict):
                    norm_hdrs.append(
                        EquivalentHeaderSpecItem(
                            spec_code=str(h.get("spec_code") or h.get("spec") or "").strip(),
                            standard=str(h.get("standard") or "").strip(),
                        )
                    )
            met_raw = raw_dict.get("metallurgical_properties") or []
            norm_met_by_clause: Dict[str, MetallurgicalPropertyItem] = {}

            def _add_met_entry(c_raw: str, p_raw: str, r_raw: str, sp_raw: int) -> None:
                m_c = re.match(r"^(5\.[1-8])(?:\b|[:.\-])", c_raw.strip()) or re.match(
                    r"^(5\.[1-8])(?:\b|[:.\-])", p_raw.strip()
                )
                if not m_c:
                    return
                ckey = m_c.group(1)
                req_clean = (r_raw or "").strip() or "Not specified in source document."
                existing = norm_met_by_clause.get(ckey)
                if existing is None or (
                    existing.requirement.lower().startswith("not specified")
                    and not req_clean.lower().startswith("not specified")
                ):
                    norm_met_by_clause[ckey] = MetallurgicalPropertyItem(
                        clause=ckey,
                        parameter=p_raw.strip(),
                        requirement=req_clean,
                        source_page=int(sp_raw or 0),
                    )

            if isinstance(met_raw, dict):
                for ck, rv in met_raw.items():
                    if isinstance(rv, dict):
                        _add_met_entry(str(ck), str(rv.get("parameter") or ""), str(rv.get("requirement") or ""), int(rv.get("source_page") or 0))
                    else:
                        _add_met_entry(str(ck), "", str(rv or ""), 0)
            elif isinstance(met_raw, list):
                for m in met_raw:
                    if isinstance(m, dict):
                        _add_met_entry(
                            str(m.get("clause") or ""),
                            str(m.get("parameter") or ""),
                            str(m.get("requirement") or ""),
                            int(m.get("source_page") or 0),
                        )

            norm_met = [norm_met_by_clause[k] for k in sorted(norm_met_by_clause.keys())]

            eq_raw = raw_dict.get("equivalent_specifications") or []
            norm_eq = []
            for eq in eq_raw:
                if isinstance(eq, dict):
                    g_val = str(eq.get("equivalent_grade") or eq.get("grade") or "").strip()
                    sb_val = str(eq.get("standard_body") or "—").strip()
                    if (
                        not g_val
                        or g_val in {"-", "—", "–", "N/A", "n/a"}
                        or not _is_valid_grade_code(g_val)
                        or re.search(r"\b(?:NIST|NCSTAR)\b", f"{sb_val} {g_val}", re.IGNORECASE)
                    ):
                        continue
                    norm_eq.append(
                        EquivalentSpecificationItem(
                            country=str(eq.get("country") or "—").strip(),
                            standard_body=sb_val,
                            grade=g_val,
                            source_page=int(eq.get("source_page") or 0),
                        )
                    )
            mech_raw = raw_dict.get("mechanical_properties") or []
            norm_mech: List[MechanicalPropertyItem] = []
            if isinstance(mech_raw, list):
                for m_item in mech_raw:
                    if isinstance(m_item, dict) and str(m_item.get("property_name") or "").strip():
                        mn_v = str(m_item.get("min_val") or "—").strip() or "—"
                        mx_v = str(m_item.get("max_val") or "—").strip() or "—"
                        if mn_v == "—" and mx_v == "—":
                            continue
                        norm_mech.append(
                            MechanicalPropertyItem(
                                property_name=str(m_item.get("property_name")).strip(),
                                min_val=mn_v,
                                max_val=mx_v,
                                unit=str(m_item.get("unit") or "").strip(),
                                source_page=int(m_item.get("source_page") or 0),
                            )
                        )
            return ReportQualitativeSchema(
                scope_description=str(raw_dict.get("scope_description") or ""),
                material_code=str(raw_dict.get("standard_code") or raw_dict.get("material_code") or "Not specified in source document"),
                colour_code=str(raw_dict.get("colour") or raw_dict.get("colour_code") or "—"),
                equivalent_header_specs=norm_hdrs,
                composition_footnote=str(raw_dict.get("composition_footnote") or ""),
                mechanical_properties=norm_mech,
                metallurgical_properties=norm_met,
                equivalent_specifications=norm_eq,
            )

        try:
            repaired_qual = _repair_truncated_json(raw_qual)
            qual_obj = _normalize_qual_dict(json.loads(repaired_qual))
        except Exception as exc:
            print(f"[Report] Warning: Qualitative JSON validation failed after repair ({exc}); using Page 1 scope & defaults.")
            qual_obj = ReportQualitativeSchema(
                scope_description=_extract_p1_scope(),
                material_code=det_tables["matched_grade"] or "Not specified in source document",
                metallurgical_properties=_default_metallurgical_fallback(),
            )

        # Merge deterministic Chemical & Mechanical tables with qualitative LLM / prose fallback
        chem_items = [ChemicalCompositionItem(**c) for c in det_tables["chemical_composition"]]
        mech_items = [MechanicalPropertyItem(**m) for m in det_tables["mechanical_properties"]]
        if not mech_items and qual_obj.mechanical_properties:
            mech_items = qual_obj.mechanical_properties
        if not mech_items:
            # Topic-grounded prose fallback across diverse_chunks + topic-matched body chunks
            topic_pats = _build_grade_patterns(_expand_grade_hint(topic)) if topic else []
            extra_topic_chunks: List[Dict[str, Any]] = []
            if topic_pats:
                scored_t: List[tuple[int, Dict[str, Any]]] = []
                for ch in all_chunks:
                    c_txt = ch.get("content") or ""
                    if any(p.search(c_txt) for p in topic_pats) and re.search(r"\b(?:ksi|mpa|lbf|ft[\s·\-]*lbf|hb|hrc)\b", c_txt, re.I):
                        sc = len(re.findall(r"\b(?:ksi|mpa|lbf|ft[\s·\-]*lbf)\b", c_txt, re.I))
                        if "figure " in c_txt.lower()[:300]:
                            sc -= 2
                        scored_t.append((sc, ch))
                scored_t.sort(key=lambda pair: (-pair[0], pair[1].get("page_number") or 10**9))
                extra_topic_chunks = [pair[1] for pair in scored_t[:6]]

            seen_scan_ids = {x["id"] for x in extra_topic_chunks}
            scan_chunks = extra_topic_chunks + [c for c in (diverse_chunks or selected_chunks or all_chunks[:8]) if c["id"] not in seen_scan_ids]
            seen_props: set[str] = set()
            prose_patterns = [
                ("Yield Strength", r"(?:Fy\s*=\s*|YP\s*[>=]\s*|yield\s+(?:strength|point)[^.\n]{0,45}?)(\d[\d,]*(?:\.\d+)?(?:\s*(?:to|-|–)\s*\d[\d,]*(?:\.\d+)?)?\s*(?:ksi|MPa))"),
                ("Tensile Strength", r"(?:tensile\s+strength|TS\s*=)[^.\n]{0,45}?(\(?\d[\d,]*(?:\.\d+)?(?:\s*[±\-–]+\s*\d[\d,]*(?:\.\d+)?)?\)?\s*(?:ksi|MPa|lbf|kips))"),
                ("Elongation", r"(?:elongation[^.\n]{0,40}?)(\d+(?:\.\d+)?(?:\s*(?:to|-|–)\s*\d+(?:\.\d+)?)?\s*%)"),
                ("Impact Energy (Charpy V-Notch)", r"(?:Charpy\s+V-notch|absorbed\s+energy).{0,75}?(\(?\d+(?:\.\d+)?(?:\s*[±\-–]+\s*\d+(?:\.\d+)?)?\)?\s*(?:ft[\s·\-]*lbf|J))"),
            ]
            for ch in scan_chunks:
                txt = " ".join((ch.get("content") or "").split())
                pg = int(ch.get("page_number") or 0)
                for p_name, pat in prose_patterns:
                    if p_name in seen_props:
                        continue
                    for m_p in re.finditer(pat, txt, re.IGNORECASE):
                        if topic_pats:
                            win = txt[max(0, m_p.start() - 200):min(len(txt), m_p.end() + 200)]
                            if not any(tp.search(win) for tp in topic_pats):
                                continue
                        seen_props.add(p_name)
                        mech_items.append(
                            MechanicalPropertyItem(
                                property_name=p_name,
                                min_val=m_p.group(1).strip(),
                                max_val="—",
                                unit="",
                                source_page=pg,
                            )
                        )
                        break

        header_specs = qual_obj.equivalent_header_specs[:5]
        if not header_specs and det_tables["other_grades"]:
            desig_label = qual_meta["designation"] or doc["file_name"].replace(".pdf", "")
            header_specs = [
                EquivalentHeaderSpecItem(spec_code=g, standard=desig_label)
                for g in det_tables["other_grades"][:5]
            ]

        m_grade = (det_tables.get("matched_grade") or "").strip()
        m_uns = (det_tables.get("matched_uns") or "").strip()
        resolved_code = _clean_pdf_title_footnotes((qual_obj.material_code or "").replace("|", " ").strip())
        if (not resolved_code or resolved_code.lower().startswith("not specified")) and m_grade:
            resolved_code = m_grade
        if m_grade:
            grade_re = re.compile(rf"(?<![A-Za-z0-9]){re.escape(m_grade)}(?![A-Za-z0-9])", re.IGNORECASE)
            if not grade_re.search(resolved_code):
                resolved_code = f"{m_grade} — {resolved_code}" if resolved_code and not resolved_code.lower().startswith("not specified") else m_grade
        elif topic and topic.lower() not in resolved_code.lower():
            resolved_code = f"{topic} — {resolved_code}" if resolved_code and not resolved_code.lower().startswith("not specified") else topic
        if m_uns and m_uns.upper() not in resolved_code.upper():
            resolved_code = f"{resolved_code} (UNS {m_uns})" if resolved_code else f"UNS {m_uns}"
        if qual_meta["designation"] and qual_meta["designation"] not in resolved_code and "astm" not in resolved_code.lower():
            resolved_code = f"{resolved_code} — ASTM {qual_meta['designation']}"
        resolved_code = " ".join(resolved_code.replace("|", " ").split()).strip()
        # Collapse consecutive duplicate edition tokens (e.g. "01a 01a" -> "01a")
        resolved_code = re.sub(r"\b(\d{2,4}[a-z]?)(?:\s+\1)+\b", r"\1", resolved_code, flags=re.IGNORECASE)
        # Deduplicate repeated '—'-separated segments (e.g. duplicate standard designations like "A 312/A 312M - 01a")
        _seen_seg_cores: List[str] = []
        _dedup_segs: List[str] = []
        for _seg in [s.strip() for s in re.split(r"\s*[—–]\s*", resolved_code) if s.strip()]:
            _seg_no_astm = re.sub(r"\bASTM\b", "", _seg, flags=re.IGNORECASE)
            _core = re.sub(r"[^a-z0-9]+", "", _seg_no_astm.lower())
            if _core and any(_core == prev or _core in prev for prev in _seen_seg_cores):
                continue
            # Also strip a trailing duplicate standard/edition inside the same segment (e.g. "- A 312/A 312M - 01a - ASTM A 312/A 312M - 01a")
            _seg_clean = re.sub(
                r"\s*[-–—]\s*(?:ASTM\s+)?([A-Z]\s*\d+(?:/[A-Z]\s*\d+M?)?)\s*[-–—]\s*(\d{2,4}[a-z]?)\s*[-–—]\s*(?:ASTM\s+)?\1\s*[-–—]\s*\2",
                r" - \1 - \2",
                _seg,
                flags=re.IGNORECASE,
            )
            _seen_seg_cores.append(_core)
            _dedup_segs.append(_seg_clean)
        if _dedup_segs:
            resolved_code = " — ".join(_dedup_segs)

        # Post-Validation Guardrail for Metallurgical Properties (5.1-5.8): ban "...", "", < 4 chars
        canonical_met_labels = {
            "5.1": "Austenite grain size",
            "5.2": "Inclusion Rating",
            "5.3": "Microstructure",
            "5.4": "Freedom from defects",
            "5.5": "Depth of decarburization",
            "5.6": "Heat treatment condition as supplied",
            "5.7": "Surface condition as supplied",
            "5.8": "Test Certificate",
        }
        met_by_clause: Dict[str, MetallurgicalPropertyItem] = {}
        # Prefer deterministic PDF-grounded clause mappings for 5.1, 5.3, 5.4, 5.6, 5.7, 5.8 when available
        # so heading-to-body alignment is exact and free of raw PDF clause headers/trailing numbers.
        for mp in qual_obj.metallurgical_properties:
            c_m = re.match(r"^(5\.[1-8])(?:\b|[:.\-])", (mp.clause or "").strip())
            if not c_m:
                continue
            ckey = c_m.group(1)
            fb_txt, fb_pg = qual_meta["clause_fallbacks"].get(ckey, ("", 0))
            if fb_txt:
                req, sp = fb_txt, fb_pg
            else:
                req = _clean_pdf_title_footnotes((mp.requirement or "").strip())
                req = re.sub(r"^(?:\d+(?:\.\d+)*\.?\s*(?:Grain\s+Size|Heat\s+Treatment|Workmanship[^:]*|Certification)\s*[:—\-]?\s*)+", "", req, flags=re.IGNORECASE)
                req = re.sub(r"\s+\d+\.$", "", req).strip()
                is_bad = (not req) or len(req) < 4 or ("..." in req) or (req in {"-", "—", "–"})
                if is_bad:
                    req, sp = "Not specified in source document.", 0
                else:
                    sp = int(mp.source_page or 0)
            met_by_clause[ckey] = MetallurgicalPropertyItem(
                clause=ckey,
                parameter=canonical_met_labels[ckey],
                requirement=req,
                source_page=sp,
            )

        for ckey, cparam in canonical_met_labels.items():
            if ckey not in met_by_clause:
                fb_txt, fb_pg = qual_meta["clause_fallbacks"].get(ckey, ("", 0))
                met_by_clause[ckey] = MetallurgicalPropertyItem(
                    clause=ckey,
                    parameter=cparam,
                    requirement=fb_txt if fb_txt else "Not specified in source document.",
                    source_page=fb_pg if fb_txt else 0,
                )

        final_met = [met_by_clause[k] for k in sorted(met_by_clause.keys())]

        # Clean & merge Equivalent Specifications (PDF-extracted first, then optional web enrichment)
        final_eq: List[EquivalentSpecificationItem] = []
        seen_eq: set[tuple[str, str]] = set()
        seen_eq_cores: set[str] = set()
        primary_grade_low = (m_grade or topic or "").strip().lower()

        def _is_primary_pdf_eq(sb_val: str, gr_val: str) -> bool:
            if "astm" in sb_val.lower() and (
                (primary_grade_low and gr_val.lower() == primary_grade_low)
                or "a 312" in gr_val.lower()
                or "a312" in gr_val.lower()
            ):
                return True
            return False

        for eq in qual_obj.equivalent_specifications:
            sb = (eq.standard_body or "").strip()
            gr = (eq.grade or "").strip()
            if not gr or "..." in gr or gr in {"-", "—", "–"}:
                continue
            if sb.upper() == "ASTM" and gr.upper().startswith("ASME"):
                gr = re.sub(r"^ASME\s+", "", gr, flags=re.IGNORECASE).strip()
                sb = "ASME"
            if _is_primary_pdf_eq(sb, gr):
                continue
            core_tok = gr.split("/")[0].strip().lower()
            key = (sb.lower(), gr.lower())
            if key not in seen_eq and core_tok not in seen_eq_cores:
                seen_eq.add(key)
                seen_eq_cores.add(core_tok)
                final_eq.append(EquivalentSpecificationItem(country=eq.country, standard_body=sb, grade=gr, source_page=eq.source_page))
        for geq in qual_meta["grounded_eqs"]:
            core_tok = geq["grade"].split("/")[0].strip().lower()
            key = (geq["standard_body"].lower(), geq["grade"].lower())
            if key not in seen_eq and core_tok not in seen_eq_cores:
                seen_eq.add(key)
                seen_eq_cores.add(core_tok)
                final_eq.append(EquivalentSpecificationItem(**geq))

        # Keep Section 6 strictly grounded in PDF-extracted equivalents (exclude unverified web-enriched rows)

        # Fill all 5 columns of Section 1 header bar (Equivalent Spec. / As Per Standard) with 5 distinct standards
        std_short = f"ASTM {qual_meta['designation'].split('–')[0].split('-')[0].strip()}" if qual_meta["designation"] else doc["file_name"].replace(".pdf", "")
        merged_hdrs: List[EquivalentHeaderSpecItem] = []
        seen_hdr_grades: set[str] = set()
        if m_grade or topic:
            primary_g = (m_grade or topic).strip()
            merged_hdrs.append(EquivalentHeaderSpecItem(spec_code=primary_g, standard=std_short))
            seen_hdr_grades.add(primary_g.lower())
        for eq_item in final_eq:
            if len(merged_hdrs) >= 5:
                break
            short_g = eq_item.grade.split("/")[0].strip()
            if short_g.lower() in seen_hdr_grades:
                continue
            if "DIN" in eq_item.standard_body.upper() or "WERKSTOFF" in eq_item.standard_body.upper():
                short_sb = "DIN / EN"
            else:
                short_sb = eq_item.standard_body.split("/")[0].strip()
            seen_hdr_grades.add(short_g.lower())
            merged_hdrs.append(EquivalentHeaderSpecItem(spec_code=short_g, standard=short_sb))
        for h in header_specs:
            if len(merged_hdrs) >= 5:
                break
            if h.spec_code and h.spec_code.lower() not in seen_hdr_grades:
                seen_hdr_grades.add(h.spec_code.lower())
                merged_hdrs.append(h)
        header_specs = merged_hdrs[:5]

        clean_scope = _clean_pdf_title_footnotes(qual_obj.scope_description)
        if (not clean_scope or "..." in clean_scope or len(clean_scope) < 15) and qual_meta["scope_desc"]:
            clean_scope = qual_meta["scope_desc"]
        # Format scope_description cleanly in specification prose when Page 1 designation/scope is known
        raw_scope_body = re.sub(r"^(?:1\.1\s+)?This\s+specification\s+covers\s+", "", clean_scope, flags=re.IGNORECASE).strip().rstrip(".")
        if qual_meta["designation"] and raw_scope_body and not clean_scope.lower().startswith("this standard ("):
            std_full = f"ASTM {qual_meta['designation']}" if "astm" not in qual_meta["designation"].lower() else qual_meta["designation"]
            grade_tag = f"Grade {m_grade} / UNS {m_uns}" if (m_grade and m_uns) else (f"Grade {m_grade}" if m_grade else "")
            m_int = re.search(r"\s+(intended\s+for\s+.+)$", raw_scope_body, re.IGNORECASE)
            if m_int and grade_tag:
                prod_form = raw_scope_body[:m_int.start()].strip()
                intended_part = m_int.group(1).strip()
                clean_scope = f"This standard ({std_full}) prescribes the specifications and technical supply conditions for {prod_form} ({grade_tag}) {intended_part}."
            elif grade_tag:
                clean_scope = f"This standard ({std_full}) prescribes the specifications and technical supply conditions for {raw_scope_body} ({grade_tag})."
            else:
                clean_scope = f"This standard ({std_full}) prescribes the specifications and technical supply conditions for {raw_scope_body}."

        scope_pages = sorted({
            int(c["page_number"])
            for c in p1_chunks
            if c.get("page_number") is not None and int(c["page_number"]) > 0
        })
        report_obj = ReportSchema(
            scope_description=clean_scope,
            scope_source_pages=scope_pages,
            source_pages=scope_pages,
            material_code=resolved_code or "Not specified in source document",
            colour_code=qual_obj.colour_code,
            equivalent_header_specs=header_specs,
            chemical_composition=chem_items,
            composition_footnote=qual_obj.composition_footnote,
            mechanical_properties=mech_items,
            metallurgical_properties=final_met,
            equivalent_specifications=final_eq,
        )

        all_pdf_text = "\n".join(c.get("content") or "" for c in all_chunks)

        def _strip_unverified_clauses(text_val: str) -> str:
            if not text_val:
                return ""
            # Remove hallucinated multi-dot clause citations like "See 6.1.1.1" if not in PDF text
            def _check_clause(m):
                c_num = m.group(1)
                return m.group(0) if c_num in all_pdf_text else ""

            cleaned = re.sub(r"(?:See\s+)?(?:Clause\s+)?(\d+(?:\.\d+){2,})", _check_clause, text_val, flags=re.IGNORECASE)
            if cleaned == text_val:
                return " ".join(cleaned.split()).strip()
            return " ".join(cleaned.split()).strip(" ;,")

        scope_clean = (report_obj.scope_description or "").strip()
        is_generic_scope = (
            not scope_clean
            or scope_clean.lower().startswith("this specification summarizes")
            or scope_clean.lower().rstrip(".") in {
                "formal supply condition summary",
                "formal supply condition summary based only on the excerpts",
            }
        )
        if is_generic_scope and p1_chunks:
            p1_raw = re.sub(r"\[Page \d+ \| Heading: [^\]]+\]\s*", "", p1_chunks[0].get("content") or "").strip()
            p1_lines = [ln.strip() for ln in p1_raw.splitlines() if ln.strip() and not ln.strip().startswith("|")]
            extracted_scope = " ".join(p1_lines[:4])[:450].strip()
            report_obj.scope_description = (
                extracted_scope
                or f"Technical supply specification extracted from {doc['file_name']}."
            )
        elif not scope_clean:
            report_obj.scope_description = f"Technical supply specification extracted from {doc['file_name']}."
        else:
            report_obj.scope_description = _strip_unverified_clauses(scope_clean)

        report_obj.composition_footnote = _strip_unverified_clauses(report_obj.composition_footnote)
        report_obj.material_code = report_obj.material_code.strip() or "Not specified in source document"
        report_obj.colour_code = report_obj.colour_code.strip() or "—"
        report_obj.equivalent_header_specs = report_obj.equivalent_header_specs[:5]
        for mp in report_obj.metallurgical_properties:
            c_match = re.match(r"^(5\.[1-8])(?:\b|[:.\-])", (mp.clause or "").strip()) or re.match(
                r"^(5\.[1-8])(?:\b|[:.\-])", (mp.parameter or "").strip()
            )
            if c_match:
                mp.clause = c_match.group(1)
            mp.requirement = _strip_unverified_clauses(mp.requirement) or "Not specified in source document"

        verified_report = _verify_report_against_chunks(
            document_id,
            report_obj.model_dump(),
            retrieved_chunks=selected_chunks,
        )

        verified_pages = {
            int(c["page_number"])
            for c in selected_chunks
            if c.get("page_number") is not None
        } | det_pages | qual_meta["used_pages"]
        for section_key in (
            "chemical_composition",
            "mechanical_properties",
            "metallurgical_properties",
            "equivalent_specifications",
        ):
            for item in verified_report.get(section_key) or []:
                sp = int(item.get("source_page") or 0)
                if sp > 0:
                    verified_pages.add(sp)
        verified_report["pages_analyzed"] = sorted(verified_pages)

        sources = [
            {
                "id": c["id"],
                "file_name": doc["file_name"],
                "page_number": c["page_number"],
            }
            for c in selected_chunks
        ]

        return {
            "document_id": doc["id"],
            "file_name": doc["file_name"],
            "page_count": doc["page_count"],
            "topic": topic,
            "generated_at": datetime.now(timezone.utc).isoformat(),
            "report": verified_report,
            "sources": sources,
        }
    except HTTPException:
        raise
    except Exception as exc:
        traceback.print_exc()
        raise HTTPException(status_code=500, detail=f"Report generation failed: {exc}")


@app.get("/documents/{document_id}/file")
def get_document_file(document_id: int):
    doc = _get_document_or_404(document_id)
    file_path = Path(doc.get("file_path") or "")
    if not file_path.is_file():
        raise HTTPException(status_code=404, detail="Stored PDF file not found on disk")
    return FileResponse(
        path=str(file_path),
        media_type="application/pdf",
        filename=doc["file_name"],
        content_disposition_type="inline",
    )


@app.post("/documents/{document_id}/reindex")
def reindex_document(document_id: int):
    try:
        t_start = time.perf_counter()
        doc = _get_document_or_404(document_id)
        file_path = Path(doc.get("file_path") or "")
        if not file_path.is_file():
            raise HTTPException(status_code=404, detail="Stored PDF file not found on disk")

        _ensure_chunk_schema()
        t_parse_start = time.perf_counter()
        pdf_data = extract_pdf_text(str(file_path))
        parse_elapsed = time.perf_counter() - t_parse_start
        print(f"[Reindex] Parsed {pdf_data['total_pages']} pages in {parse_elapsed:.2f}s ({pdf_data.get('parser', 'pymupdf')})")

        t_store_start = time.perf_counter()
        with engine.begin() as connection:
            connection.execute(
                text("DELETE FROM document_chunks WHERE document_id = :doc_id"),
                {"doc_id": document_id},
            )

            total_chunks = _store_document_chunks(connection, document_id, pdf_data["pages"])

            connection.execute(
                text("""
                    UPDATE material_documents
                    SET page_count = :page_count,
                        processing_status = :status
                    WHERE id = :doc_id
                """),
                {
                    "page_count": pdf_data["total_pages"],
                    "status": "processed",
                    "doc_id": document_id,
                },
            )
        store_elapsed = time.perf_counter() - t_store_start
        total_elapsed = time.perf_counter() - t_start
        print(f"[Reindex] Stored {total_chunks} chunks (+embeddings) in {store_elapsed:.2f}s (total {total_elapsed:.2f}s)")

        return {
            "message": "Document re-indexed successfully",
            "document_id": document_id,
            "file_name": doc["file_name"],
            "total_pages": pdf_data["total_pages"],
            "total_chunks": total_chunks,
            "parser": pdf_data.get("parser", "pymupdf"),
            "elapsed_seconds": round(total_elapsed, 2),
        }
    except HTTPException:
        raise
    except Exception as exc:
        traceback.print_exc()
        raise HTTPException(status_code=500, detail=f"Re-indexing failed: {exc}")


@app.post("/documents/{document_id}/report/docx")
def export_document_report_docx(document_id: int, payload: DocxReportRequest):
    try:
        doc = _get_document_or_404(document_id)
        file_name = doc["file_name"]
        page_count = doc.get("page_count")

        docx_stream = build_cmti_spec_docx(
            file_name=file_name,
            document_id=document_id,
            page_count=page_count,
            report_data=payload.report_data,
        )

        clean_stem = re.sub(r"[^A-Za-z0-9_.\-]+", "_", Path(file_name).stem).strip("_") or f"document_{document_id}"
        download_name = f"{clean_stem}_Specification_Report.docx"

        return StreamingResponse(
            docx_stream,
            media_type="application/vnd.openxmlformats-officedocument.wordprocessingml.document",
            headers={
                "Content-Disposition": f'attachment; filename="{download_name}"',
            },
        )
    except HTTPException:
        raise
    except Exception as exc:
        traceback.print_exc()
        raise HTTPException(status_code=500, detail=f"DOCX export failed: {exc}")


_CHAT_NON_GRADE_PREFIXES = {
    "page", "pages", "pg", "table", "tbl", "fig", "figure", "sec", "section",
    "clause", "part", "item", "no", "num", "ref", "in", "to", "of", "for",
    "on", "at", "by", "as", "is", "or", "an", "be", "up", "vs", "vol", "ed",
    "yr", "ksi", "mpa", "psi", "deg", "hr", "hrs", "min", "max",
}

_CHAT_PROPERTY_KEYWORDS = (
    "tensile", "yield", "elongation", "hardness", "strength", "impact",
    "charpy", "ksi", "mpa", "chemical", "composition", "carbon", "manganese",
    "chromium", "nickel", "silicon", "heat treatment", "anneal", "grain",
    "reduction", "area", "modulus", "toughness", "properties", "table",
)


def _extract_chat_grade_variants(query_text: str) -> List[str]:
    """Extract normalized grade/standard tokens (e.g. A36 -> A36, A 36, A-36; TP348 -> TP348, S34800)."""
    if not query_text:
        return []
    variants: List[str] = []
    seen: set[str] = set()

    def _add(val: str) -> None:
        clean = val.strip()
        if not clean:
            return
        low = clean.lower()
        if low not in seen:
            seen.add(low)
            variants.append(clean)

    for m in re.finditer(r"(?<![A-Za-z0-9])([A-Za-z]{1,4})[\s\-]?(\d{2,5}[A-Za-z]{0,2})(?![A-Za-z0-9])", query_text):
        prefix, num = m.group(1), m.group(2)
        if prefix.lower() in _CHAT_NON_GRADE_PREFIXES:
            continue
        compact = f"{prefix}{num}"
        _add(compact)
        _add(f"{prefix} {num}")
        _add(f"{prefix}-{num}")
        alias = _GRADE_ALIAS_MAP.get(compact.lower())
        if alias:
            for tok in re.findall(r"[A-Za-z0-9]+", alias):
                if len(tok) >= 3:
                    _add(tok)
    return variants[:12]


def _fetch_grade_boosted_chat_chunks(
    query_text: str,
    document_id: Optional[int] = None,
    limit: int = 8,
) -> List[Dict[str, Any]]:
    """Fetch chunks matching explicit grade/standard identifiers (e.g. A36, A 36, A325, TP348, TP304)."""
    variants = _extract_chat_grade_variants(query_text)
    if not variants:
        return []

    q_low = (query_text or "").lower()
    active_props = [kw for kw in _CHAT_PROPERTY_KEYWORDS if kw in q_low]
    if any(k in q_low for k in ("mechanical", "property", "properties", "strength")):
        for extra in ("tensile", "yield", "elongation", "ksi", "mpa"):
            if extra not in active_props:
                active_props.append(extra)

    like_clauses = " OR ".join([f"COALESCE(dc.parent_text, dc.chunk_text, dc.content) ILIKE :gv_{i}" for i in range(len(variants))])
    params: Dict[str, Any] = {"lim": max(limit * 4, 24)}
    for i, v in enumerate(variants):
        params[f"gv_{i}"] = f"%{v}%"

    doc_filter = ""
    if document_id is not None:
        doc_filter = "AND dc.document_id = :doc_id"
        params["doc_id"] = document_id

    try:
        with engine.connect() as connection:
            rows = connection.execute(
                text(f"""
                    SELECT dc.id, dc.document_id, dc.chunk_index, dc.page_number,
                           LEFT(COALESCE(dc.parent_text, dc.chunk_text, dc.content), 950) AS content,
                           md.file_name
                    FROM document_chunks dc
                    JOIN material_documents md ON dc.document_id = md.id
                    WHERE ({like_clauses}) {doc_filter}
                    ORDER BY dc.document_id ASC, dc.page_number ASC NULLS LAST, dc.chunk_index ASC
                    LIMIT :lim
                """),
                params,
            ).mappings().all()
    except Exception:
        return []

    grade_pats = _build_grade_patterns(" ".join(variants))
    scored: List[tuple[int, int, Dict[str, Any]]] = []
    for r in rows:
        row = dict(r)
        txt = row.get("content") or ""
        # Require strict word-boundary match so e.g. A36 doesn't falsely match A360
        if grade_pats and not any(p.search(txt) for p in grade_pats):
            continue
        txt_low = txt.lower()
        prop_hits = sum(1 for kw in active_props if kw in txt_low)
        has_table = 1 if "|" in txt else 0
        grade_hits = sum(len(p.findall(txt)) for p in grade_pats)
        score = (prop_hits * 4) + (has_table * 2) + min(grade_hits, 4)
        # Prefer pages with concrete property values/tables over bare title/toc mentions
        pg = int(row.get("page_number") or 0)
        scored.append((score, pg, row))

    scored.sort(key=lambda item: (item[0], item[1]), reverse=True)
    return [item[2] for item in scored[:limit]]


def retrieve_cross_document_context(
    query_text: str, top_k: int = 12
) -> List[Dict[str, Any]]:
    """Cross-document RRF hybrid retrieval (pgvector cosine + PostgreSQL FTS) across all indexed PDFs."""
    clean_query = (query_text or "").strip()
    cand_limit = max(top_k * 3, 24)

    grade_rows = _fetch_grade_boosted_chat_chunks(clean_query, document_id=None, limit=top_k)

    kw_rows: List[Dict[str, Any]] = []
    if clean_query:
        try:
            with engine.connect() as connection:
                kw_res = connection.execute(
                    text("""
                        SELECT dc.id, dc.document_id, dc.chunk_index, dc.page_number,
                               LEFT(COALESCE(dc.parent_text, dc.chunk_text, dc.content), 950) AS content,
                               md.file_name,
                               ts_rank_cd(
                                   to_tsvector('english', COALESCE(dc.chunk_text, dc.content)),
                                   websearch_to_tsquery('english', :q)
                               ) AS kw_score
                        FROM document_chunks dc
                        JOIN material_documents md ON dc.document_id = md.id
                        WHERE to_tsvector('english', COALESCE(dc.chunk_text, dc.content)) @@ websearch_to_tsquery('english', :q)
                        ORDER BY kw_score DESC, dc.document_id ASC, dc.page_number ASC NULLS LAST, dc.chunk_index ASC
                        LIMIT :lim
                    """),
                    {"q": clean_query, "lim": cand_limit},
                ).mappings().all()
                kw_rows = [dict(r) for r in kw_res]
        except Exception:
            kw_rows = []

    vec_rows: List[Dict[str, Any]] = []
    q_vecs = _embed_texts([clean_query]) if clean_query else [None]
    q_vec = q_vecs[0] if q_vecs else None
    if _HAS_PGVECTOR and q_vec is not None:
        vec_literal = f"[{','.join(f'{x:.6f}' for x in q_vec)}]"
        try:
            with engine.connect() as connection:
                vec_res = connection.execute(
                    text("""
                        SELECT dc.id, dc.document_id, dc.chunk_index, dc.page_number,
                               LEFT(COALESCE(dc.parent_text, dc.chunk_text, dc.content), 950) AS content,
                               md.file_name,
                               (dc.embedding <=> CAST(:q_vec AS vector)) AS dist
                        FROM document_chunks dc
                        JOIN material_documents md ON dc.document_id = md.id
                        WHERE dc.embedding IS NOT NULL
                        ORDER BY dist ASC
                        LIMIT :lim
                    """),
                    {"q_vec": vec_literal, "lim": cand_limit},
                ).mappings().all()
                vec_rows = [dict(r) for r in vec_res]
        except Exception:
            vec_rows = []

    candidates_by_id: Dict[int, Dict[str, Any]] = {}
    rrf_scores: Dict[int, float] = {}

    for rank_idx, row in enumerate(grade_rows, start=1):
        cid = row["id"]
        candidates_by_id[cid] = row
        rrf_scores[cid] = rrf_scores.get(cid, 0.0) + (2.0 / (40 + rank_idx))

    for rank_idx, row in enumerate(vec_rows, start=1):
        cid = row["id"]
        candidates_by_id[cid] = row
        rrf_scores[cid] = rrf_scores.get(cid, 0.0) + (1.0 / (60 + rank_idx))

    for rank_idx, row in enumerate(kw_rows, start=1):
        cid = row["id"]
        candidates_by_id[cid] = row
        rrf_scores[cid] = rrf_scores.get(cid, 0.0) + (1.0 / (60 + rank_idx))

    if not candidates_by_id:
        return retrieve_relevant_chunks(clean_query, limit=top_k)

    ranked_ids = sorted(rrf_scores.keys(), key=lambda cid: rrf_scores[cid], reverse=True)
    page_counts: Dict[tuple[Any, Any], int] = {}
    results: List[Dict[str, Any]] = []
    for cid in ranked_ids:
        row = candidates_by_id[cid]
        pk = (row.get("document_id") or row.get("file_name"), row.get("page_number"))
        if page_counts.get(pk, 0) >= 2:
            continue
        page_counts[pk] = page_counts.get(pk, 0) + 1
        results.append(row)
        if len(results) >= top_k:
            break
    return results


@app.post("/chat-stream")
def chat_or_report_stream(payload: ChatRequest):
    question = payload.question.strip()
    if not question:
        raise HTTPException(400, "Question cannot be empty")

    chunk_limit = 6
    fetch_k = 12
    is_search_all = (
        bool(payload.search_all_documents)
        or payload.document_id is None
        or (isinstance(payload.document_id, str) and payload.document_id.strip().lower() in ("", "all"))
    )
    resolved_doc_id: Optional[int] = None
    if is_search_all:
        raw_matches = retrieve_cross_document_context(question, top_k=fetch_k)
    else:
        try:
            resolved_doc_id = int(payload.document_id)  # type: ignore[arg-type]
        except (TypeError, ValueError):
            raise HTTPException(400, f"Invalid document_id: {payload.document_id}")
        base_matches = retrieve_adaptive_context(resolved_doc_id, question, top_k=fetch_k)
        boosted_matches = _fetch_grade_boosted_chat_chunks(question, document_id=resolved_doc_id, limit=chunk_limit)
        if boosted_matches:
            seen_ids: set[Any] = set()
            merged: List[Dict[str, Any]] = []
            for item in boosted_matches + base_matches:
                cid = item.get("id")
                key = cid if cid is not None else (item.get("page_number"), (item.get("content") or "")[:64])
                if key in seen_ids:
                    continue
                seen_ids.add(key)
                merged.append(item)
            raw_matches = merged
        else:
            raw_matches = base_matches

    def _normalize_chat_page(pg_val: Any) -> Optional[int]:
        if pg_val is None or isinstance(pg_val, bool):
            return None
        s_pg = str(pg_val).strip()
        if s_pg.isdigit():
            n_pg = int(s_pg)
            return n_pg if n_pg > 0 else None
        return None

    def _clean_chunk_body(raw_text: str) -> str:
        """Strip conflicting inner [Page ...] / [PDF: ...] tags and placeholder page tokens."""
        txt = raw_text or ""
        txt = re.sub(r"\[(?:PDF:\s*[^|\]]+\|\s*)?Page\s*[:#]?\s*(?:\d+|\?|X|unknown)\s*\]", "", txt, flags=re.IGNORECASE)
        txt = re.sub(r"\bPage\s*(?:\?|X(?![A-Za-z0-9]))", "", txt, flags=re.IGNORECASE)
        txt = re.sub(r"[ \t]{2,}", " ", txt)
        txt = re.sub(r"\n{3,}", "\n\n", txt)
        return txt.strip()

    def _is_header_only_chunk(raw_text: str) -> bool:
        """Skip chunks that contain only Markdown table headers/separators or bare TABLE titles with no data rows."""
        lines = [ln.strip() for ln in (raw_text or "").splitlines() if ln.strip()]
        if not lines:
            return True
        non_sep_lines = [ln for ln in lines if not re.fullmatch(r"[\|\s:\-=]+", ln)]
        if not non_sep_lines:
            return True
        # Ignore bare table titles like "TABLE 4 Tensile Requirements" or "TABLE4 TensileRequirements"
        content_lines = [
            ln for ln in non_sep_lines
            if not re.match(r"^(?:TABLE\s*\d*[A-Za-z]?)\s+[A-Za-z][A-Za-z\s,/\-()]*$", ln, flags=re.IGNORECASE)
            and not re.fullmatch(r"(?:TABLE\s*\d*[A-Za-z]?)", ln, flags=re.IGNORECASE)
        ]
        if not content_lines:
            return True
        pipe_lines = [ln for ln in content_lines if "|" in ln]
        other_lines = [ln for ln in content_lines if "|" not in ln]
        if pipe_lines and not other_lines:
            # If only a single pipe header row remains and it contains no data digits/ranges, skip it
            if len(pipe_lines) == 1 and not re.search(r"\d", pipe_lines[0]):
                return True
        return False

    def _is_near_duplicate_chunk(norm_text: str, tok_set: set[str], kept: List[tuple[str, set[str]]]) -> bool:
        if not norm_text:
            return True
        for prev_text, prev_toks in kept:
            if norm_text == prev_text:
                return True
            short_len = min(len(norm_text), len(prev_text))
            if short_len >= 120 and (norm_text in prev_text or prev_text in norm_text):
                return True
            if len(tok_set) >= 10 and len(prev_toks) >= 10:
                inter = len(tok_set & prev_toks)
                union = len(tok_set | prev_toks)
                if union > 0 and (inter / union) >= 0.82:
                    return True
        return False

    # Diversity + header-only + punctuation-insensitive dedupe filter (max 2 per page, 6 chunks total)
    page_counts: Dict[tuple[Any, Any], int] = {}
    kept_sigs: List[tuple[str, set[str]]] = []
    matches: List[Dict[str, Any]] = []
    for m in raw_matches:
        raw_content = m.get("content") or ""
        cleaned_content = _clean_chunk_body(raw_content)
        if _is_header_only_chunk(cleaned_content):
            continue
        norm_txt = re.sub(r"[^a-z0-9]+", " ", cleaned_content.lower()).strip()
        toks = set(norm_txt.split())
        if _is_near_duplicate_chunk(norm_txt, toks, kept_sigs):
            continue
        clean_pg = _normalize_chat_page(m.get("page_number"))
        clean_fname = str(m.get("file_name") or "Document").strip()
        d_key = m.get("document_id") if m.get("document_id") is not None else (resolved_doc_id if resolved_doc_id is not None else clean_fname)
        pk = (d_key, clean_pg)
        if page_counts.get(pk, 0) >= 2:
            continue
        page_counts[pk] = page_counts.get(pk, 0) + 1
        kept_sigs.append((norm_txt, toks))
        clean_m = dict(m)
        clean_m["file_name"] = clean_fname
        clean_m["page_number"] = clean_pg
        clean_m["content"] = cleaned_content
        matches.append(clean_m)
        if len(matches) >= chunk_limit:
            break

    # Deduplicate UI Page References by (document_id, page_number)
    seen_source_pages: set[tuple[Any, Any]] = set()
    deduped_sources: List[Dict[str, Any]] = []
    for m in matches:
        d_key = m.get("document_id") if m.get("document_id") is not None else (resolved_doc_id if resolved_doc_id is not None else m.get("file_name"))
        sk = (d_key, m.get("page_number"))
        if sk not in seen_source_pages:
            seen_source_pages.add(sk)
            deduped_sources.append(m)

    status = get_local_ollama_status()
    if not status["running"]:
        raise HTTPException(503, "Local Ollama is not running on 127.0.0.1:11434.")

    matched_files = sorted(list({m["file_name"] for m in matches}))

    def _fmt_chunk_header(chunk: Dict[str, Any]) -> str:
        fname = str(chunk.get("file_name") or "Document").strip()
        pg_num = _normalize_chat_page(chunk.get("page_number"))
        if pg_num is not None:
            return f"[{fname} — Page {pg_num}]"
        return f"[{fname}]"

    context_blocks = "\n\n".join([
        f"{_fmt_chunk_header(m)}\nSource File: {m['file_name']}\n{m['content']}"
        for m in matches
    ]) if matches else "No matching passages found."

    real_cite_hint = _fmt_chunk_header(matches[0]) if matches else "the exact bracketed document and numeric page header"
    strict_grounding_rules = (
        f"Every excerpt header gives the exact document filename and an integer numeric page (for example, {real_cite_hint}). "
        "Inside 'Page ...', write ONLY that exact integer digit string from the chunk header—NEVER put UNS codes, grade numbers, "
        "standard numbers, or placeholder letters like 'Page X', 'filename.pdf', or 'SOURCE 1', and NEVER invent page numbers. "
        "Always attribute each fact to the exact Source File name shown above that excerpt; "
        "NEVER rename or relabel a PDF (such as calling a structural steel PDF by an unrelated standard name). "
        "Rely STRICTLY on the retrieved CONTEXT text: NEVER infer or fill in 'typical values' from general knowledge when a grade's data is absent, "
        "and NEVER output UNS codes, grade designations, test methods, or standard names that do not appear verbatim in CONTEXT. "
        "NEVER claim or imply that a standard or document is 'superseded', 'replaced', 'obsolete', or 'outdated' unless that exact statement explicitly appears in the retrieved excerpts. "
        "When a retrieved excerpt contains unusually high/mismatched figures or fragmented/shifted table columns "
        "(such as 200,000+ psi tensile values or garbled tokens like 'Under 2 × 400'), "
        "explicitly flag the exact table/column context or state that the excerpt is ambiguous/fragmented rather than presenting it uncritically as a confirmed grade value. "
        "Synthesize ONE clear, cohesive answer directly from the retrieved excerpts. "
        "When retrieved excerpts show different or competing numbers for the same grade or property "
        "(such as differing tensile or yield figures across rows, units, wall thicknesses, test conditions, or tables), "
        "explicitly report both figures together with their exact numeric page citation and surrounding context/conditions instead of listing conflicting numbers as standalone answers. "
        "Do NOT review passages chunk-by-chunk, and do NOT add textbook definitions or general background filler. "
        "Use ONLY the exact base-metal family, standard title, and grade names explicitly written in CONTEXT "
        "(never swap alloy families, such as calling stainless steel carbon steel or vice versa). "
        "Never invent 'Note:' definitions explaining what percentages or columns mean unless explicitly stated in CONTEXT. "
        "NEVER append a trailing disclaimer line like \"The requested information isn't present on the provided page.\" at the end of your answer; "
        "only state concisely up front or inline when a specific requested item is absent from the retrieved excerpts. "
        "If the retrieved text only covers a subset of requested grades (e.g., 36–50 ksi out of 36–100 ksi), "
        "state clearly which grades appear in the retrieved excerpts rather than claiming the table covers all grades. "
    )

    if payload.mode == "report":
        system_prompt = (
            "You are a strict technical specification extractor. "
            "Answer ONLY using facts explicitly stated in the provided CONTEXT. "
            + strict_grounding_rules +
            "Never guess element names for numbers unless they appear in a clearly aligned Markdown table row, "
            "never invent heat-treatment states like 'as-rolled' or 'as-tempered', and never repeat sentences or bullet points. "
            "Do NOT use outside knowledge, do NOT invent edition years, applications, or 'References' sections, "
            "and do NOT emit trailing index spam like '[1]' or '[27'. "
            "Use these exact Markdown headings:\n"
            "## 1. Executive Summary\n"
            "## 2. Source Document & Grade Identification\n"
            "## 3. Mechanical & Physical Properties Table\n"
            "## 4. Metallurgical & Thermal Behavior\n"
            "## 5. Engineering Conclusions"
        )
        max_tokens = 650
    else:
        system_prompt = (
            "You are a strict technical specification extractor. "
            "Answer ONLY using facts explicitly stated in the provided CONTEXT. "
            + strict_grounding_rules +
            "Never guess element names for numbers unless they appear in a clearly aligned Markdown table row, "
            "never invent heat-treatment states like 'as-rolled' or 'as-tempered', and never repeat sentences or bullet points. "
            "Do NOT use outside knowledge, do NOT invent edition years, applications, or 'References' sections, "
            "and do NOT emit trailing index spam like '[1]' or '[27'. "
            "Give exact values and units from CONTEXT with concise page citations."
        )
        max_tokens = 650

    doc_header = f"Document: {', '.join(matched_files)}" if matched_files else "Document: None"
    messages = [{"role": "system", "content": system_prompt}]
    for msg in (payload.history or [])[-2:]:
        messages.append({"role": msg.role, "content": msg.content})

    messages.append({
        "role": "user",
        "content": f"{doc_header}\n\nCONTEXT:\n{context_blocks}\n\nREQUEST: {question}",
    })

    def event_stream():
        # Immediately send matched PDF names and deduplicated page references so UI renders source header right away
        yield json.dumps({
            "type": "sources",
            "sources": deduped_sources,
            "matched_files": matched_files,
        }) + "\n"

        ollama_payload = {
            "model": status["active_model"],
            "messages": messages,
            "stream": True,
            "options": {
                "temperature": 0.0,
                "repeat_penalty": 1.25,
                "top_k": 20,
                "num_ctx": 3072,
                "num_predict": max_tokens,
            },
        }

        req = urllib.request.Request(
            f"{OLLAMA_HOST}/api/chat",
            data=json.dumps(ollama_payload).encode("utf-8"),
            headers={"Content-Type": "application/json"},
            method="POST",
        )

        try:
            with urllib.request.urlopen(req, timeout=300) as resp:
                for raw_line in resp:
                    if not raw_line:
                        continue
                    chunk_obj = json.loads(raw_line.decode("utf-8"))
                    token = chunk_obj.get("message", {}).get("content", "")
                    if token:
                        yield json.dumps({"type": "token", "text": token}) + "\n"
                    if chunk_obj.get("done"):
                        break
        except Exception as exc:
            yield json.dumps({"type": "error", "text": str(exc)}) + "\n"

        yield json.dumps({"type": "done"}) + "\n"

    return StreamingResponse(event_stream(), media_type="application/x-ndjson")