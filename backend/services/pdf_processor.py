import fitz  # PyMuPDF
from typing import List, Dict, Any


def extract_pdf_text(file_path: str) -> List[Dict[str, Any]]:
    """
    Extracts text page-by-page from a PDF file using PyMuPDF (fitz).
    Returns a list of dicts containing page_number and text.
    """
    pages_data = []
    with fitz.open(file_path) as doc:
        for page_index in range(len(doc)):
            page = doc[page_index]
            text = page.get_text("text").strip()
            if text:
                pages_data.append({
                    "page_number": page_index + 1,
                    "text": text
                })
    return pages_data


def create_chunks(
    pages_data: List[Dict[str, Any]],
    chunk_size: int = 1000,
    chunk_overlap: int = 200
) -> List[Dict[str, Any]]:
    """
    Splits extracted page text into overlapping chunks while preserving page metadata.
    Accepts either a list of page dicts from extract_pdf_text() or a raw string.
    """
    chunks = []
    chunk_index = 0

    # Support raw string input in case main.py passes a single string
    if isinstance(pages_data, str):
        pages_data = [{"page_number": 1, "text": pages_data}]

    for page in pages_data:
        page_num = page.get("page_number", 1)
        text = page.get("text", "")
        if not text:
            continue

        start = 0
        text_length = len(text)

        while start < text_length:
            end = start + chunk_size
            chunk_text = text[start:end].strip()

            if chunk_text:
                chunks.append({
                    "chunk_index": chunk_index,
                    "page_number": page_num,
                    "text": chunk_text,
                    "content": chunk_text  # alias in case your DB/service expects 'content'
                })
                chunk_index += 1

            if end >= text_length:
                break
            start += (chunk_size - chunk_overlap)

    return chunks