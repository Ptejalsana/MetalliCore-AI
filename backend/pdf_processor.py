import pymupdf
from typing import List, Dict, Any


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
                    "content": content
                })
    return {
        "total_pages": total_pages,
        "pages": pages
    }


def create_chunks(text: str, chunk_size: int = 1000, chunk_overlap: int = 200) -> List[str]:
    if not text:
        return []
    chunks: List[str] = []
    start = 0
    text_length = len(text)
    while start < text_length:
        end = start + chunk_size
        chunk_text = text[start:end].strip()
        if chunk_text:
            chunks.append(chunk_text)
        if end >= text_length:
            break
        start += (chunk_size - chunk_overlap)
    return chunks