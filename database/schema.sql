
-- 1. Material Documents
CREATE TABLE IF NOT EXISTS material_documents (
    id SERIAL PRIMARY KEY,
    file_name VARCHAR(255) NOT NULL,
    file_path TEXT NOT NULL,
    file_hash VARCHAR(64) UNIQUE,
    file_size BIGINT,
    page_count INTEGER,
    processing_status VARCHAR(30) DEFAULT 'uploaded',
    uploaded_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
);

-- Enable pgvector if available
CREATE EXTENSION IF NOT EXISTS vector;

-- 2. Document Chunks
CREATE TABLE IF NOT EXISTS document_chunks (
    id SERIAL PRIMARY KEY,
    document_id INTEGER REFERENCES material_documents(id)
        ON DELETE CASCADE,
    chunk_index INTEGER NOT NULL,
    page_number INTEGER,
    content TEXT NOT NULL,
    chunk_text TEXT,
    parent_text TEXT,
    embedding vector(384),
    faiss_id BIGINT UNIQUE,
    metadata JSONB DEFAULT '{}'::jsonb,
    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
);

-- 3. Material Properties
CREATE TABLE IF NOT EXISTS material_properties (
    id SERIAL PRIMARY KEY,
    document_id INTEGER REFERENCES material_documents(id)
        ON DELETE CASCADE,
    chunk_id INTEGER REFERENCES document_chunks(id)
        ON DELETE SET NULL,
    material_name VARCHAR(255),
    property_name VARCHAR(255) NOT NULL,
    property_value VARCHAR(255),
    unit VARCHAR(100),
    material_grade VARCHAR(100),
    standard_reference VARCHAR(255),
    confidence_score NUMERIC(5,4),
    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
);

-- 4. Chat Sessions
CREATE TABLE IF NOT EXISTS chat_sessions (
    id SERIAL PRIMARY KEY,
    session_name VARCHAR(255),
    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
);

-- 5. Chat Messages
CREATE TABLE IF NOT EXISTS chat_messages (
    id SERIAL PRIMARY KEY,
    session_id INTEGER REFERENCES chat_sessions(id)
        ON DELETE CASCADE,
    role VARCHAR(20) NOT NULL
        CHECK (role IN ('user', 'assistant', 'system')),
    message TEXT NOT NULL,
    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
);

-- Indexes for faster retrieval
CREATE INDEX IF NOT EXISTS idx_chunks_document
ON document_chunks(document_id);

CREATE INDEX IF NOT EXISTS idx_chunks_chunk_text_fts
ON document_chunks USING GIN (to_tsvector('english', COALESCE(chunk_text, content)));

CREATE INDEX IF NOT EXISTS idx_properties_document
ON material_properties(document_id);

CREATE INDEX IF NOT EXISTS idx_chat_messages_session
ON chat_messages(session_id);
