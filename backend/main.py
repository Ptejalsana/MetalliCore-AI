import re
import json
import uuid
import hashlib
import traceback
import urllib.request
import urllib.error
from pathlib import Path
from typing import List, Dict, Any, Optional

import pymupdf
from fastapi import FastAPI, UploadFile, File, HTTPException
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import StreamingResponse
from pydantic import BaseModel
from sqlalchemy import text

from database import engine, test_connection

OLLAMA_HOST = "http://127.0.0.1:11434"
PREFERRED_MODEL = "llama3.2"


def get_local_ollama_status() -> Dict[str, Any]:
    """Checks local Ollama server (127.0.0.1:11434) and auto-detects installed offline models."""
    try:
        req = urllib.request.Request(f"{OLLAMA_HOST}/api/tags", method="GET")
        with urllib.request.urlopen(req, timeout=3) as resp:
            data = json.loads(resp.read().decode("utf-8"))
            models = [m["name"] for m in data.get("models", [])]
            chosen = next(
                (m for m in models if m.startswith(PREFERRED_MODEL)),
                models[0] if models else PREFERRED_MODEL,
            )
            return {"running": True, "models": models, "active_model": chosen}
    except Exception as exc:
        return {"running": False, "models": [], "active_model": PREFERRED_MODEL, "error": str(exc)}


def extract_pdf_text(file_path: str) -> Dict[str, Any]:
    pages = []
    with pymupdf.open(file_path) as doc:
        total_pages = len(doc)
        for page_index in range(total_pages):
            page = doc[page_index]
            content = page.get_text("text").strip()
            if content:
                pages.append({
                    "page_number": page_index + 1,
                    "content": content,
                })
    return {"total_pages": total_pages, "pages": pages}


def create_chunks(text_content: str, chunk_size: int = 850, chunk_overlap: int = 150) -> List[str]:
    if not text_content:
        return []
    chunks: List[str] = []
    start = 0
    text_length = len(text_content)
    while start < text_length:
        end = start + chunk_size
        chunk_text = text_content[start:end].strip()
        if chunk_text:
            chunks.append(chunk_text)
        if end >= text_length:
            break
        start += (chunk_size - chunk_overlap)
    return chunks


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
                SELECT dc.id, dc.page_number, LEFT(dc.content, 850) AS content, md.file_name,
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


app = FastAPI(
    title="AI-Based Material Specification Knowledge Retrieval (Offline)",
    version="3.2",
)

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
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

            total_chunks = 0
            for page in pdf_data["pages"]:
                chunks = create_chunks(page["content"])
                for chunk in chunks:
                    connection.execute(
                        text("""
                            INSERT INTO document_chunks
                            (document_id, chunk_index, page_number, content)
                            VALUES
                            (:document_id, :chunk_index, :page_number, :content)
                        """),
                        {
                            "document_id": document_id,
                            "chunk_index": total_chunks,
                            "page_number": page["page_number"],
                            "content": chunk,
                        },
                    )
                    total_chunks += 1

        return {
            "message": "PDF uploaded and processed successfully",
            "document_id": document_id,
            "filename": safe_name,
            "total_pages": pdf_data["total_pages"],
            "total_chunks": total_chunks,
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
                ORDER BY id DESC
            """)
        )
        documents = [dict(row) for row in result.mappings().all()]
    return {"documents": documents}


@app.post("/chat-stream")
def chat_or_report_stream(payload: ChatRequest):
    question = payload.question.strip()
    if not question:
        raise HTTPException(400, "Question cannot be empty")

    chunk_limit = 4 if payload.mode == "report" else 3
    matches = retrieve_relevant_chunks(question, limit=chunk_limit)

    status = get_local_ollama_status()
    if not status["running"]:
        raise HTTPException(503, "Local Ollama is not running on 127.0.0.1:11434.")

    matched_files = sorted(list({m["file_name"] for m in matches}))
    context_blocks = "\n\n".join([
        f"[SOURCE {i+1} | PDF: {m['file_name']} | Page: {m['page_number']}]\n{m['content']}"
        for i, m in enumerate(matches)
    ]) if matches else "No matching passages found."

    if payload.mode == "report":
        system_prompt = (
            "You are a Senior Metallurgical & Structural Engineer. "
            "Generate a formal Technical Material Specification Report using ONLY the provided SOURCE excerpts. "
            "Begin by naming the exact source PDF document(s) analyzed. "
            "Use these exact Markdown headings:\n"
            "## 1. Executive Summary\n"
            "## 2. Source Document & Grade Identification\n"
            "## 3. Mechanical & Physical Properties Table\n"
            "## 4. Metallurgical & Thermal Behavior\n"
            "## 5. Engineering Conclusions & Citations\n"
            "Always cite the exact PDF filename and page number like [Mechanical properties of structural steel.pdf, Page 40]."
        )
        max_tokens = 650
    else:
        system_prompt = (
            "You are an offline AI Metallurgical & Material Specification Assistant. "
            "Answer clearly using ONLY the provided SOURCE excerpts. "
            "Start by stating which PDF document(s) contain the answer, then give exact values/units "
            "(ksi, MPa, GPa, °C, HV) and cite [Exact PDF Name, Page X] after every key fact."
        )
        max_tokens = 450

    messages = [{"role": "system", "content": system_prompt}]
    for msg in (payload.history or [])[-2:]:
        messages.append({"role": msg.role, "content": msg.content})

    messages.append({
        "role": "user",
        "content": f"MATCHED PDF FILES: {', '.join(matched_files) if matched_files else 'None'}\n\nSOURCES:\n{context_blocks}\n\nREQUEST: {question}",
    })

    def event_stream():
        # Immediately send matched PDF names and chunks so UI renders source header right away
        yield json.dumps({
            "type": "sources",
            "sources": matches,
            "matched_files": matched_files,
        }) + "\n"

        ollama_payload = {
            "model": status["active_model"],
            "messages": messages,
            "stream": True,
            "options": {
                "temperature": 0.15,
                "num_ctx": 2560,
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