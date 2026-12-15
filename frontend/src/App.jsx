import { Fragment, useState, useEffect, useRef } from "react";

const API_BASE = "http://127.0.0.1:8000";

const SAMPLE_PROMPTS = [
  "Compare measured vs. specified yield strengths of WTC perimeter column steels (ASTM A36 to 100 ksi).",
  "Explain the Fe-C eutectoid transformation and differences between ferrite, pearlite, bainite, and martensite.",
  "How does elevated temperature affect Young's modulus E(T) and Poisson's ratio up to 723°C?",
  "Summarize the four strengthening mechanisms of steel (solid solution, strain hardening, precipitation, grain refinement).",
];

const REPORT_TEMPLATES = [
  "Mechanical & Elevated-Temperature Specification Report for WTC Structural Steels",
  "Metallurgical Microstructure, Fe-C Phase Transformations & Heat Treatment Report",
  "High-Strength Bolts (ASTM A325/A490) and Structural Weldment Compliance Report",
];

function FormattedMarkdown({ text }) {
  if (!text) return null;
  const lines = text.split("\n");
  const elements = [];
  let tableRows = [];

  const flushTable = (keyPrefix) => {
    if (tableRows.length === 0) return;
    const header = tableRows[0];
    const body = tableRows.slice(2);
    elements.push(
      <div key={`${keyPrefix}-tbl`} style={{ overflowX: "auto", margin: "12px 0" }}>
        <table style={styles.table}>
          <thead>
            <tr>
              {header.map((cell, i) => (
                <th key={i} style={styles.th}>
                  {cell}
                </th>
              ))}
            </tr>
          </thead>
          <tbody>
            {body.map((row, rIdx) => (
              <tr key={rIdx}>
                {row.map((cell, cIdx) => (
                  <td key={cIdx} style={styles.td}>
                    {cell}
                  </td>
                ))}
              </tr>
            ))}
          </tbody>
        </table>
      </div>
    );
    tableRows = [];
  };

  lines.forEach((line, idx) => {
    const trimmed = line.trim();
    if (trimmed.startsWith("|") && trimmed.endsWith("|")) {
      const cells = trimmed
        .slice(1, -1)
        .split("|")
        .map((c) => c.trim());
      tableRows.push(cells);
      return;
    } else {
      flushTable(idx);
    }

    if (trimmed.startsWith("## ")) {
      elements.push(
        <h3 key={idx} style={styles.mdH2}>
          {trimmed.replace(/^##\s+/, "")}
        </h3>
      );
    } else if (trimmed.startsWith("### ")) {
      elements.push(
        <h4 key={idx} style={styles.mdH3}>
          {trimmed.replace(/^###\s+/, "")}
        </h4>
      );
    } else if (trimmed.startsWith("* ") || trimmed.startsWith("- ")) {
      elements.push(
        <div key={idx} style={styles.mdBullet}>
          • {renderInlineBold(trimmed.slice(2))}
        </div>
      );
    } else if (trimmed === "") {
      elements.push(<div key={idx} style={{ height: 8 }} />);
    } else {
      elements.push(
        <p key={idx} style={styles.mdP}>
          {renderInlineBold(line)}
        </p>
      );
    }
  });
  flushTable("end");
  return <div>{elements}</div>;
}

function renderInlineBold(str) {
  const parts = str.split(/(\*\*[^*]+\*\*)/g);
  return parts.map((part, i) =>
    part.startsWith("**") && part.endsWith("**") ? (
      <strong key={i}>{part.slice(2, -2)}</strong>
    ) : (
      part
    )
  );
}

export default function App() {
  const [documents, setDocuments] = useState([]);
  const [selectedDocId, setSelectedDocId] = useState("");
  const [summarizing, setSummarizing] = useState(false);
  const [reindexing, setReindexing] = useState(false);
  const [generatingReport, setGeneratingReport] = useState(false);
  const [includeWebEnrichment, setIncludeWebEnrichment] = useState(true);
  const [downloadingDocx, setDownloadingDocx] = useState(false);
  const [docMenuOpen, setDocMenuOpen] = useState(false);
  const [promptsOpen, setPromptsOpen] = useState(false);
  const [templatesOpen, setTemplatesOpen] = useState(false);
  const docDropdownRef = useRef(null);
  const [reportError, setReportError] = useState("");
  const [structuredReport, setStructuredReport] = useState(null);
  const [activeCitation, setActiveCitation] = useState(null);
  const [status, setStatus] = useState({
    backend: false,
    ollama: false,
    db: false,
    model: "llama3.2",
  });
  const [file, setFile] = useState(null);
  const [uploading, setUploading] = useState(false);
  const [mode, setMode] = useState("chat");
  const [input, setInput] = useState("");
  const [messages, setMessages] = useState([
    {
      role: "assistant",
      content:
        "Local offline metallurgical engine ready. Click any Quick Engineering Query below or ask a question across your indexed PDFs.",
      sources: [],
      matchedFiles: [],
    },
  ]);
  const [reportTitle, setReportTitle] = useState("");
  const [reportContent, setReportContent] = useState("");
  const [reportSources, setReportSources] = useState([]);
  const [reportMatchedFiles, setReportMatchedFiles] = useState([]);
  const [expandedSource, setExpandedSource] = useState(null);
  const [loading, setLoading] = useState(false);
  const [elapsed, setElapsed] = useState(0);
  const [toast, setToast] = useState(null);
  const abortRef = useRef(null);
  const chatEndRef = useRef(null);

  const showToast = (type, text) => {
    setToast({ type, text });
    setTimeout(() => setToast(null), 5000);
  };

  const refreshSystem = async (preferredDocId = null) => {
    try {
      const [rootRes, docsRes] = await Promise.all([
        fetch(`${API_BASE}/`),
        fetch(`${API_BASE}/documents`),
      ]);
      const root = await rootRes.json();
      const docs = await docsRes.json();
      const docsList = docs.documents || [];
      setStatus({
        backend: true,
        ollama: Boolean(root.ollama_running),
        db: Boolean(root.database_connected),
        model: root.llm_model || "llama3.2",
      });
      setDocuments(docsList);
      if (preferredDocId) {
        setSelectedDocId(String(preferredDocId));
      } else if (docsList.length > 0) {
        setSelectedDocId((prev) =>
          prev && docsList.some((d) => String(d.id) === String(prev))
            ? prev
            : String(docsList[0].id)
        );
      } else {
        setSelectedDocId("");
      }
    } catch {
      setStatus({ backend: false, ollama: false, db: false, model: "llama3.2" });
    }
  };

  useEffect(() => {
    refreshSystem();
  }, []);

  useEffect(() => {
    let timer;
    if (loading) {
      setElapsed(0);
      timer = setInterval(() => setElapsed((s) => s + 1), 1000);
    }
    return () => clearInterval(timer);
  }, [loading]);

  useEffect(() => {
    chatEndRef.current?.scrollIntoView({ behavior: "smooth" });
  }, [messages]);

  const totalPages = documents.reduce((acc, d) => acc + (d.page_count || 0), 0);

  const handleUpload = async (e) => {
    e.preventDefault();
    if (!file) return;
    setUploading(true);
    const formData = new FormData();
    formData.append("file", file);

    try {
      const res = await fetch(`${API_BASE}/upload-pdf`, { method: "POST", body: formData });
      const data = await res.json();
      if (!res.ok) throw new Error(data.detail || "Upload failed");

      showToast(
        "success",
        data.total_pages
          ? `Indexed "${data.filename}" (${data.total_pages} pages, ${data.total_chunks} chunks)`
          : data.message
      );
      setFile(null);
      e.target.reset();
      await refreshSystem(data.document_id);
    } catch (err) {
      showToast("error", err.message);
    } finally {
      setUploading(false);
    }
  };

  const handleSummarizeFile = async () => {
    if (!selectedDocId || summarizing || generatingReport || loading) return;
    const selectedDoc = documents.find((d) => String(d.id) === String(selectedDocId));
    setMode("chat");
    setSummarizing(true);
    setExpandedSource(null);

    const docLabel = selectedDoc ? selectedDoc.file_name : `Document #${selectedDocId}`;
    setMessages((prev) => [
      ...prev,
      { role: "user", content: `Summarize file: ${docLabel}` },
      { role: "assistant", content: "", sources: [], matchedFiles: [docLabel] },
    ]);

    try {
      const res = await fetch(`${API_BASE}/documents/${selectedDocId}/summarize`, {
        method: "POST",
      });
      const data = await res.json();
      if (!res.ok) throw new Error(data.detail || `Server error (${res.status})`);

      setMessages((prev) => {
        const copy = [...prev];
        copy[copy.length - 1] = {
          role: "assistant",
          content: data.summary,
          sources: data.sources || [],
          matchedFiles: [data.file_name || docLabel],
        };
        return copy;
      });
    } catch (err) {
      setMessages((prev) => {
        const copy = [...prev];
        copy[copy.length - 1] = {
          role: "assistant",
          content: `Error summarizing file: ${err.message}`,
          sources: [],
          matchedFiles: [],
        };
        return copy;
      });
      showToast("error", err.message);
    } finally {
      setSummarizing(false);
    }
  };

  const handleReindexDocument = async () => {
    if (!selectedDocId || reindexing || summarizing || generatingReport || loading) return;
    setReindexing(true);
    try {
      const res = await fetch(`${API_BASE}/documents/${selectedDocId}/reindex`, {
        method: "POST",
      });
      const data = await res.json().catch(() => ({}));
      if (!res.ok) throw new Error(data.detail || `Server error (${res.status})`);
      showToast(
        "success",
        `Re-indexed "${data.file_name}" with ${data.parser || "docling"} (${data.total_chunks} chunks)`
      );
      await refreshSystem(selectedDocId);
    } catch (err) {
      showToast("error", `Re-index Error: ${err.message}`);
    } finally {
      setReindexing(false);
    }
  };

  const handleGenerateStructuredReport = async (customTopic = "") => {
    if (!selectedDocId) {
      const msg = "Please upload or select a PDF document first.";
      setReportError(msg);
      showToast("error", msg);
      return;
    }
    if (summarizing || generatingReport || loading) return;

    const topicText = typeof customTopic === "string" ? customTopic.trim() : "";
    setReportError("");
    setActiveCitation(null);
    setGeneratingReport(true);
    try {
      const res = await fetch(`${API_BASE}/documents/${selectedDocId}/report`, {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          topic: topicText,
          include_web_enrichment: includeWebEnrichment,
        }),
      });
      const data = await res.json().catch(() => ({}));
      if (!res.ok) throw new Error(data.detail || `Server error (${res.status})`);
      setStructuredReport(data);
    } catch (err) {
      const msg = `Report Error: ${err.message}`;
      setReportError(msg);
      showToast("error", msg);
    } finally {
      setGeneratingReport(false);
    }
  };

  const handleDownloadDocx = async () => {
    if (!structuredReport?.report || downloadingDocx) return;
    const docId = structuredReport.document_id || selectedDocId;
    if (!docId) return;

    setDownloadingDocx(true);
    try {
      const res = await fetch(`${API_BASE}/documents/${docId}/report/docx`, {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ report_data: structuredReport.report }),
      });
      if (!res.ok) {
        const errData = await res.json().catch(() => ({}));
        throw new Error(errData.detail || `DOCX export failed (${res.status})`);
      }

      const disposition = res.headers.get("Content-Disposition") || "";
      const match = disposition.match(/filename\*?=(?:UTF-8'')?"?([^";\n]+)"?/i);
      const filename = match ? decodeURIComponent(match[1]) : "Material_Specification_Report.docx";

      const blob = await res.blob();
      const url = URL.createObjectURL(blob);
      const a = document.createElement("a");
      a.href = url;
      a.download = filename;
      document.body.appendChild(a);
      a.click();
      a.remove();
      URL.revokeObjectURL(url);
      showToast("success", `Downloaded ${filename}`);
    } catch (err) {
      showToast("error", err.message);
    } finally {
      setDownloadingDocx(false);
    }
  };

  const stopGeneration = () => {
    if (abortRef.current) {
      abortRef.current.abort();
      abortRef.current = null;
      setLoading(false);
    }
  };

  const runStreamQuery = async (promptText) => {
    if (!promptText.trim() || loading) return;
    const cleanPrompt = promptText.trim();
    setInput("");
    setLoading(true);
    setExpandedSource(null);

    const controller = new AbortController();
    abortRef.current = controller;

    if (mode === "chat") {
      const historySnapshot = [...messages, { role: "user", content: cleanPrompt }];
      setMessages([
        ...historySnapshot,
        { role: "assistant", content: "", sources: [], matchedFiles: [] },
      ]);

      try {
        const res = await fetch(`${API_BASE}/chat-stream`, {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          signal: controller.signal,
          body: JSON.stringify({
            question: cleanPrompt,
            history: historySnapshot.map(({ role, content }) => ({ role, content })),
            mode: "chat",
          }),
        });
        if (!res.ok) {
          const errData = await res.json().catch(() => ({}));
          throw new Error(errData.detail || `Server error (${res.status})`);
        }

        const reader = res.body.getReader();
        const decoder = new TextDecoder();
        let buffer = "";

        while (true) {
          const { value, done } = await reader.read();
          if (done) break;
          buffer += decoder.decode(value, { stream: true });
          const lines = buffer.split("\n");
          buffer = lines.pop() || "";

          for (const line of lines) {
            if (!line.trim()) continue;
            const evt = JSON.parse(line);
            if (evt.type === "sources") {
              setMessages((prev) => {
                const copy = [...prev];
                copy[copy.length - 1] = {
                  ...copy[copy.length - 1],
                  sources: evt.sources || [],
                  matchedFiles: evt.matched_files || [],
                };
                return copy;
              });
            } else if (evt.type === "token") {
              setMessages((prev) => {
                const copy = [...prev];
                copy[copy.length - 1] = {
                  ...copy[copy.length - 1],
                  content: copy[copy.length - 1].content + evt.text,
                };
                return copy;
              });
            } else if (evt.type === "error") {
              throw new Error(evt.text);
            }
          }
        }
      } catch (err) {
        if (err.name !== "AbortError") {
          setMessages((prev) => {
            const copy = [...prev];
            copy[copy.length - 1] = {
              ...copy[copy.length - 1],
              content: `Error: ${err.message} (Verify Uvicorn is running on port 8000)`,
            };
            return copy;
          });
        }
      } finally {
        setLoading(false);
        abortRef.current = null;
      }
    } else {
      setReportTitle(cleanPrompt);
      setReportContent("");
      setReportSources([]);
      setReportMatchedFiles([]);

      try {
        const res = await fetch(`${API_BASE}/chat-stream`, {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          signal: controller.signal,
          body: JSON.stringify({
            question: cleanPrompt,
            history: [],
            mode: "report",
          }),
        });
        if (!res.ok) {
          const errData = await res.json().catch(() => ({}));
          throw new Error(errData.detail || `Server error (${res.status})`);
        }

        const reader = res.body.getReader();
        const decoder = new TextDecoder();
        let buffer = "";

        while (true) {
          const { value, done } = await reader.read();
          if (done) break;
          buffer += decoder.decode(value, { stream: true });
          const lines = buffer.split("\n");
          buffer = lines.pop() || "";

          for (const line of lines) {
            if (!line.trim()) continue;
            const evt = JSON.parse(line);
            if (evt.type === "sources") {
              setReportSources(evt.sources || []);
              setReportMatchedFiles(evt.matched_files || []);
            } else if (evt.type === "token") {
              setReportContent((prev) => prev + evt.text);
            } else if (evt.type === "error") {
              throw new Error(evt.text);
            }
          }
        }
      } catch (err) {
        if (err.name !== "AbortError") {
          showToast("error", `Report Error: ${err.message}`);
        }
      } finally {
        setLoading(false);
        abortRef.current = null;
      }
    }
  };

  const downloadReport = () => {
    const sourcesHeader =
      reportMatchedFiles.length > 0
        ? `**Source PDF(s):** ${reportMatchedFiles.join(", ")}\n`
        : "";
    const header = `# Technical Material Specification Report\n**Topic:** ${reportTitle}\n${sourcesHeader}**Generated:** ${new Date().toLocaleDateString()}\n\n---\n\n`;
    const blob = new Blob([header + reportContent], { type: "text/markdown;charset=utf-8" });
    const url = URL.createObjectURL(blob);
    const a = document.createElement("a");
    a.href = url;
    a.download = "Material_Specification_Report.md";
    a.click();
    URL.revokeObjectURL(url);
  };

  const selectedDoc = documents.find((d) => String(d.id) === String(selectedDocId)) || null;
  const visibleMessages = messages.length > 1 ? messages.slice(1) : messages;

  useEffect(() => {
    const handleOutsideClick = (e) => {
      if (docDropdownRef.current && !docDropdownRef.current.contains(e.target)) {
        setDocMenuOpen(false);
      }
    };
    document.addEventListener("mousedown", handleOutsideClick);
    return () => document.removeEventListener("mousedown", handleOutsideClick);
  }, []);

  return (
    <div className={structuredReport ? "has-structured-report" : ""} style={styles.page}>
      <div className="app-chrome">
      <header style={styles.header}>
        <div style={styles.headerLeft}>
          <div style={styles.badgeRow}>
            <span style={styles.badge}>100% OFFLINE • AIR-GAPPED RAG</span>
            <span style={styles.subBadge}>LOCAL POSTGRESQL + OLLAMA ({status.model})</span>
          </div>
          <h1 style={styles.title}>Metallurgical &amp; Material Specification Intelligence</h1>
        </div>

        <div style={styles.kpiRow}>
          <div style={styles.kpiCard}>
            <span style={styles.kpiLabel}>API &amp; DATABASE</span>
            <span style={styles.kpiValue}>
              <span
                className="mc-pulse-dot"
                style={{
                  ...styles.dot,
                  backgroundColor: status.backend && status.db ? "#10b981" : "#ef4444",
                  boxShadow: status.backend && status.db ? "0 0 8px rgba(16,185,129,0.7)" : "0 0 8px rgba(239,68,68,0.6)",
                }}
              />
              {status.backend && status.db ? "Connected" : "Offline"}
            </span>
          </div>
          <div style={styles.kpiCard}>
            <span style={styles.kpiLabel}>LOCAL LLM ENGINE</span>
            <span style={styles.kpiValue}>
              <span
                className="mc-pulse-dot"
                style={{
                  ...styles.dot,
                  backgroundColor: status.ollama ? "#10b981" : "#f59e0b",
                  boxShadow: status.ollama ? "0 0 8px rgba(16,185,129,0.7)" : "0 0 8px rgba(245,158,11,0.6)",
                }}
              />
              {status.ollama ? "Ollama Ready" : "Not Running"}
            </span>
          </div>
          <div style={styles.kpiCard}>
            <span style={styles.kpiLabel}>INDEXED CORPUS</span>
            <span style={styles.kpiValue}>
              <span className="mc-pulse-dot" style={{ ...styles.dot, backgroundColor: "#38bdf8" }} />
              {documents.length} PDFs ({totalPages} pp.)
            </span>
          </div>
        </div>
      </header>

      {toast && (
        <div
          style={{
            ...styles.toast,
            backgroundColor: toast.type === "error" ? "#fef2f2" : "#ecfdf5",
            borderColor: toast.type === "error" ? "#fecaca" : "#a7f3d0",
            color: toast.type === "error" ? "#991b1b" : "#065f46",
          }}
        >
          {toast.text}
        </div>
      )}

      <main style={styles.grid}>
        <aside style={styles.sidebar}>
          <div style={styles.card}>
            <h2 style={styles.cardTitle}>1. Ingest Specification PDF</h2>
            <p style={styles.cardSub}>Local extraction &amp; PostgreSQL indexing</p>
            <form onSubmit={handleUpload} style={styles.uploadForm}>
              <label className="mc-dropzone" style={styles.dropzone}>
                <input
                  type="file"
                  accept=".pdf"
                  onChange={(e) => setFile(e.target.files[0])}
                  style={{ display: "none" }}
                />
                <span style={styles.dropText}>
                  {file ? `Selected: ${file.name}` : "+ Drop or Select Metallurgy PDF"}
                </span>
              </label>
              <button
                type="submit"
                className="mc-primary-btn"
                disabled={!file || uploading}
                style={{ ...styles.primaryBtn, opacity: !file || uploading ? 0.5 : 1 }}
              >
                {uploading ? "Indexing PDF..." : "Upload & Index to DB"}
              </button>
            </form>
          </div>

          <div style={styles.card}>
            <div style={styles.cardHeaderRow}>
              <h2 style={styles.cardTitle}>2. Indexed Knowledge Base</h2>
              <span style={styles.countTag}>{documents.length}</span>
            </div>
            {documents.length === 0 ? (
              <p style={styles.muted}>No PDFs indexed yet.</p>
            ) : (
              <div ref={docDropdownRef} style={styles.dropdownWrap}>
                <button
                  type="button"
                  className="mc-dropdown-trigger"
                  onClick={() => setDocMenuOpen((prev) => !prev)}
                  disabled={summarizing || generatingReport}
                  style={styles.dropdownTrigger}
                  title={selectedDoc ? selectedDoc.file_name : "Select PDF"}
                >
                  <div style={styles.dropdownSelectedLeft}>
                    <span style={styles.dropdownFileName}>
                      {selectedDoc ? selectedDoc.file_name : "Select specification PDF"}
                    </span>
                    {selectedDoc && (
                      <div style={styles.dropdownBadges}>
                        <span style={styles.pageMiniBadge}>{selectedDoc.page_count} pp.</span>
                        <span style={styles.statusTag}>{selectedDoc.processing_status}</span>
                      </div>
                    )}
                  </div>
                  <span style={{ ...styles.chevron, transform: docMenuOpen ? "rotate(180deg)" : "rotate(0deg)" }}>
                    ▾
                  </span>
                </button>

                {docMenuOpen && (
                  <div style={styles.dropdownMenu}>
                    {documents.map((doc) => {
                      const isSel = String(doc.id) === String(selectedDocId);
                      return (
                        <button
                          key={doc.id}
                          type="button"
                          className="mc-dropdown-item"
                          onClick={() => {
                            setSelectedDocId(String(doc.id));
                            setDocMenuOpen(false);
                          }}
                          style={{
                            ...styles.dropdownItem,
                            backgroundColor: isSel ? "#eff6ff" : "#ffffff",
                            borderLeft: isSel ? "3px solid #2563eb" : "3px solid transparent",
                          }}
                          title={doc.file_name}
                        >
                          <span style={styles.dropdownItemName}>{doc.file_name}</span>
                          <div style={styles.dropdownBadges}>
                            <span style={styles.pageMiniBadge}>{doc.page_count} pp.</span>
                            <span style={styles.statusTag}>{doc.processing_status}</span>
                          </div>
                        </button>
                      );
                    })}
                  </div>
                )}

                {selectedDoc && (
                  <div style={styles.selectedDocMetaBox}>
                    <div style={styles.selectedDocMetaRow}>
                      <span>Pages: <strong>{selectedDoc.page_count}</strong></span>
                      <span>
                        Status: <span style={styles.statusTag}>{selectedDoc.processing_status}</span>
                      </span>
                    </div>
                    <button
                      type="button"
                      className="mc-secondary-btn"
                      onClick={handleReindexDocument}
                      disabled={!selectedDocId || reindexing || summarizing || generatingReport || loading}
                      style={{
                        ...styles.sidebarReindexBtn,
                        opacity: !selectedDocId || reindexing || summarizing || generatingReport || loading ? 0.55 : 1,
                        cursor: !selectedDocId || reindexing || summarizing || generatingReport || loading ? "not-allowed" : "pointer",
                      }}
                    >
                      {reindexing && <span className="btn-spinner" aria-hidden="true" />}
                      <span>{reindexing ? "Re-indexing..." : "Re-index with Docling"}</span>
                    </button>
                  </div>
                )}
              </div>
            )}
          </div>
        </aside>

        <section style={styles.mainPanel}>
          <div style={styles.tabBar}>
            <div style={styles.segmentedTabs}>
              <button
                onClick={() => setMode("chat")}
                style={mode === "chat" ? styles.activeTab : styles.tab}
              >
                AI Specification Chatbot
              </button>
              <button
                onClick={() => setMode("report")}
                style={mode === "report" ? styles.activeTab : styles.tab}
              >
                Formal Technical Report Generator
              </button>
            </div>

            <div style={styles.tabRightGroup}>
              {selectedDoc && (
                <div style={styles.activeSpecPill} title={selectedDoc.file_name}>
                  <span style={styles.activeSpecDot} />
                  <span style={styles.activeSpecLabel}>Active Spec:</span>
                  <span style={styles.activeSpecName}>{selectedDoc.file_name}</span>
                </div>
              )}
              {(loading || summarizing || generatingReport) && (
                <div style={styles.liveBadge}>
                  {summarizing
                    ? "Summarizing..."
                    : generatingReport
                    ? "Generating report..."
                    : `Generating (${elapsed}s)...`}
                  {loading && (
                    <button onClick={stopGeneration} style={styles.stopBtn}>
                      Stop
                    </button>
                  )}
                </div>
              )}
            </div>
          </div>

          {mode === "chat" ? (
            <div style={styles.chatContainer}>
              <div style={styles.chatToolbar}>
                <div style={styles.chatToolbarLeft}>
                  <button
                    type="button"
                    className="mc-secondary-btn"
                    onClick={() => setPromptsOpen((p) => !p)}
                    style={styles.promptsToggleBtn}
                  >
                    <span>Engineering Prompts</span>
                    <span style={{ fontSize: 11 }}>{promptsOpen ? "▴" : "▾"}</span>
                  </button>
                  {!promptsOpen && (
                    <div style={styles.inlineChipRow}>
                      {SAMPLE_PROMPTS.slice(0, 2).map((q, i) => (
                        <button
                          key={i}
                          type="button"
                          className="mc-chip"
                          onClick={() => runStreamQuery(q)}
                          disabled={loading}
                          style={styles.compactChip}
                          title={q}
                        >
                          {q}
                        </button>
                      ))}
                    </div>
                  )}
                </div>
                <button
                  type="button"
                  className="mc-primary-btn"
                  onClick={handleSummarizeFile}
                  disabled={!selectedDocId || reindexing || summarizing || generatingReport || loading}
                  style={{
                    ...styles.summarizeBtn,
                    opacity: !selectedDocId || reindexing || summarizing || generatingReport || loading ? 0.55 : 1,
                    cursor: !selectedDocId || reindexing || summarizing || generatingReport || loading ? "not-allowed" : "pointer",
                  }}
                >
                  {summarizing && <span className="btn-spinner" aria-hidden="true" />}
                  <span>{summarizing ? "Summarizing..." : "Summarize PDF"}</span>
                </button>
              </div>

              {promptsOpen && (
                <div style={styles.promptsDrawer}>
                  {SAMPLE_PROMPTS.map((q, i) => (
                    <button
                      key={i}
                      type="button"
                      className="mc-chip"
                      onClick={() => {
                        setPromptsOpen(false);
                        runStreamQuery(q);
                      }}
                      disabled={loading}
                      style={styles.presetChip}
                    >
                      {q}
                    </button>
                  ))}
                </div>
              )}

              <div style={styles.chatHistory}>
                {visibleMessages.map((m, idx) => (
                  <div
                    key={idx}
                    style={m.role === "user" ? styles.userBubble : styles.botBubble}
                  >
                    <div style={styles.msgRole}>
                      {m.role === "user" ? "Engineer Query" : "Local AI Metallurgist"}
                    </div>

                    {m.role === "assistant" &&
                      m.matchedFiles &&
                      m.matchedFiles.length > 0 && (
                        <div style={styles.matchedPdfBanner}>
                          <strong>Answered from PDF:</strong> {m.matchedFiles.join("  |  ")}
                        </div>
                      )}

                    {m.role === "user" ? (
                      <div style={styles.msgText}>{m.content}</div>
                    ) : m.content ? (
                      <FormattedMarkdown text={m.content} />
                    ) : (
                      <div style={styles.muted}>Reading retrieved chunks &amp; generating...</div>
                    )}

                    {m.sources && m.sources.length > 0 && (
                      <div style={styles.citationBar}>
                        <div style={styles.citationTitle}>
                          Page References (click to inspect excerpt):
                        </div>
                        <div style={styles.citationChips}>
                          {m.sources.map((s, sIdx) => {
                            const key = `${idx}-${sIdx}`;
                            const isSelected = expandedSource === key;
                            return (
                              <button
                                key={key}
                                type="button"
                                className="mc-chip"
                                onClick={() => setExpandedSource(isSelected ? null : key)}
                                style={isSelected ? styles.activeCiteChip : styles.citeChip}
                              >
                                {s.file_name} • Page {s.page_number}
                              </button>
                            );
                          })}
                        </div>
                        {m.sources.map((s, sIdx) => {
                          const key = `${idx}-${sIdx}`;
                          if (expandedSource !== key) return null;
                          return (
                            <div key={`exp-${key}`} style={styles.excerptDrawer}>
                              <strong>
                                {s.file_name} — Page {s.page_number}
                              </strong>
                              <p style={styles.excerptText}>{s.content}</p>
                            </div>
                          );
                        })}
                      </div>
                    )}
                  </div>
                ))}
                <div ref={chatEndRef} />
              </div>

              <form
                className="mc-ask-bar"
                onSubmit={(e) => {
                  e.preventDefault();
                  runStreamQuery(input);
                }}
                style={styles.askBar}
              >
                <input
                  type="text"
                  value={input}
                  onChange={(e) => setInput(e.target.value)}
                  placeholder="Ask about ASTM grades, yield strength, chemical limits, or heat treatments..."
                  style={styles.askInput}
                />
                <button
                  type="submit"
                  className="mc-primary-btn"
                  disabled={loading}
                  style={styles.askBtn}
                >
                  Ask AI
                </button>
              </form>
            </div>
          ) : (
            <div style={styles.reportContainer}>
              <div style={styles.reportConfigCard}>
                <div style={styles.reportConfigHeader}>
                  <div>
                    <div style={styles.reportConfigEyebrow}>FORMAL SPECIFICATION EXTRACTION</div>
                    <h3 style={styles.reportConfigTitle}>
                      {selectedDoc ? `${selectedDoc.file_name} (${selectedDoc.page_count} pp.)` : "Select a specification PDF from the sidebar"}
                    </h3>
                  </div>
                  <button
                    type="button"
                    className="mc-secondary-btn"
                    onClick={() => setTemplatesOpen((p) => !p)}
                    style={styles.promptsToggleBtn}
                  >
                    <span>Preset Templates</span>
                    <span style={{ fontSize: 11 }}>{templatesOpen ? "▴" : "▾"}</span>
                  </button>
                </div>

                {templatesOpen && (
                  <div style={styles.templatesDrawer}>
                    {REPORT_TEMPLATES.map((tpl, i) => (
                      <button
                        key={i}
                        type="button"
                        className="mc-chip"
                        onClick={() => {
                          setInput(tpl);
                          setTemplatesOpen(false);
                          handleGenerateStructuredReport(tpl);
                        }}
                        disabled={!selectedDocId || generatingReport || summarizing || loading}
                        style={styles.presetChip}
                      >
                        {tpl}
                      </button>
                    ))}
                  </div>
                )}

                <form
                  onSubmit={(e) => {
                    e.preventDefault();
                    handleGenerateStructuredReport(input);
                  }}
                  style={styles.reportFormRow}
                >
                  <div style={styles.reportInputCol}>
                    <label htmlFor="report-topic-input" style={styles.reportFieldLabel}>
                      Target Grade / Topic
                    </label>
                    <input
                      id="report-topic-input"
                      type="text"
                      className="mc-input-light"
                      value={input}
                      onChange={(e) => setInput(e.target.value)}
                      placeholder="e.g., TP304, TP316L, or leave blank for full specification"
                      style={styles.lightInput}
                    />
                  </div>

                  <label style={styles.enrichCheckboxLabel}>
                    <input
                      type="checkbox"
                      checked={includeWebEnrichment}
                      onChange={(e) => setIncludeWebEnrichment(e.target.checked)}
                      style={{ accentColor: "#2563eb", width: 15, height: 15, cursor: "pointer" }}
                    />
                    <span>Enrich missing equivalents from internet</span>
                  </label>

                  <button
                    type="submit"
                    className="mc-primary-btn"
                    disabled={!selectedDocId || generatingReport || summarizing || loading}
                    style={{
                      ...styles.reportActionBtn,
                      opacity: !selectedDocId || generatingReport || summarizing || loading ? 0.55 : 1,
                      cursor:
                        !selectedDocId || generatingReport || summarizing || loading
                          ? "not-allowed"
                          : "pointer",
                    }}
                  >
                    {generatingReport && <span className="btn-spinner" aria-hidden="true" />}
                    <span>{generatingReport ? "Generating..." : "Generate Report"}</span>
                  </button>
                </form>
              </div>

              {reportError && (
                <div
                  style={{
                    ...styles.toast,
                    margin: "14px 0 0 0",
                    backgroundColor: "#fef2f2",
                    borderColor: "#fecaca",
                    color: "#991b1b",
                  }}
                >
                  {reportError}
                </div>
              )}

              {(reportContent || loading) && (
                <div style={styles.reportSheet}>
                  <div style={styles.reportActions}>
                    <div>
                      <span style={styles.reportLabel}>TECHNICAL ENGINEERING REPORT</span>
                      <div style={{ fontSize: 13, fontWeight: 700, marginTop: 2 }}>
                        {reportTitle}
                      </div>
                    </div>
                    <div style={styles.btnGroup}>
                      <button
                        onClick={() => {
                          navigator.clipboard.writeText(reportContent);
                          showToast("success", "Report copied to clipboard.");
                        }}
                        style={styles.secondaryBtn}
                      >
                        Copy Text
                      </button>
                      <button onClick={() => window.print()} style={styles.secondaryBtn}>
                        Print / PDF
                      </button>
                      <button onClick={downloadReport} style={styles.downloadBtn}>
                        Download .MD
                      </button>
                    </div>
                  </div>

                  {reportMatchedFiles.length > 0 && (
                    <div style={styles.matchedPdfBanner}>
                      <strong>Source Document(s) Analyzed:</strong>{" "}
                      {reportMatchedFiles.join("  |  ")}
                    </div>
                  )}

                  {reportContent ? (
                    <FormattedMarkdown text={reportContent} />
                  ) : (
                    <p style={styles.muted}>
                      Compiling structured engineering report from indexed PDFs...
                    </p>
                  )}

                  {reportSources.length > 0 && (
                    <div style={styles.citationBar}>
                      <div style={styles.citationTitle}>Verified Page Citations:</div>
                      <div style={styles.citationChips}>
                        {reportSources.map((s, sIdx) => (
                          <span key={sIdx} style={styles.citeChip}>
                            {s.file_name} (Page {s.page_number})
                          </span>
                        ))}
                      </div>
                    </div>
                  )}
                </div>
              )}
            </div>
          )}
        </section>
      </main>
      </div>

      {structuredReport && (
        <div
          className="report-modal-overlay"
          style={styles.modalOverlay}
          onClick={() => {
            setStructuredReport(null);
            setActiveCitation(null);
          }}
        >
          <div
            className="printable-report-sheet"
            style={{
              ...styles.modalContent,
              maxWidth: activeCitation ? 1160 : 900,
            }}
            onClick={(e) => e.stopPropagation()}
          >
            <div className="modal-header-sticky" style={styles.modalHeader}>
              <div>
                <span style={styles.reportLabel}>CMTI MATERIAL SPECIFICATION SHEET</span>
                <h2 style={styles.modalTitle}>Source Document: {structuredReport.file_name}</h2>
                <div style={styles.modalMeta}>
                  {structuredReport.page_count ? `${structuredReport.page_count} pages • ` : ""}
                  Generated {new Date(structuredReport.generated_at || Date.now()).toLocaleString()}
                </div>
              </div>
              <div className="no-print" style={styles.btnGroup}>
                <button
                  type="button"
                  onClick={handleDownloadDocx}
                  disabled={downloadingDocx}
                  style={{
                    ...styles.reportActionBtn,
                    opacity: downloadingDocx ? 0.6 : 1,
                    cursor: downloadingDocx ? "not-allowed" : "pointer",
                  }}
                >
                  {downloadingDocx && <span className="btn-spinner" aria-hidden="true" />}
                  <span>{downloadingDocx ? "Exporting..." : "Download Word (.DOCX)"}</span>
                </button>
                <button
                  type="button"
                  onClick={() => {
                    setStructuredReport(null);
                    setActiveCitation(null);
                  }}
                  style={styles.secondaryBtn}
                >
                  Close
                </button>
              </div>
            </div>

            <div className="modal-body-padded cmti-spec-body" style={styles.modalBody}>
              {activeCitation && (
                <div className="no-print" style={styles.splitVerifyPanel}>
                  <div style={styles.splitVerifyHeader}>
                    <div>
                      <span style={styles.reportLabel}>PDF-VS-REPORT VERIFICATION</span>
                      <div style={{ fontSize: 13, fontWeight: 700, color: "#0f172a", marginTop: 2 }}>
                        {activeCitation.label} — Page {activeCitation.page}
                      </div>
                    </div>
                    <button
                      type="button"
                      onClick={() => setActiveCitation(null)}
                      style={styles.secondaryBtn}
                    >
                      Close Split View
                    </button>
                  </div>
                  <div style={styles.splitVerifyGrid}>
                    <div style={styles.splitExcerptBox}>
                      <div style={styles.citationTitle}>Highlighted PDF Excerpt (Page {activeCitation.page})</div>
                      <p style={styles.splitExcerptText}>
                        {activeCitation.excerpt || "No direct text excerpt matched; inspect the rendered PDF page on the right."}
                      </p>
                    </div>
                    <div style={styles.splitIframeWrap}>
                      <iframe
                        title={`PDF Page ${activeCitation.page}`}
                        src={`${API_BASE}/documents/${structuredReport.document_id || selectedDocId}/file#page=${activeCitation.page}`}
                        style={styles.splitIframe}
                      />
                    </div>
                  </div>
                </div>
              )}
              {/* 1. SCOPE */}
              <div style={styles.reportSection}>
                <h3 style={styles.cmtiHeading}>1. SCOPE:</h3>
                <p style={styles.cmtiParagraph}>
                  {structuredReport.report?.scope_description ||
                    `This specification summarizes the technical supply conditions extracted from ${structuredReport.file_name}.`}
                </p>
                {(() => {
                  const headerSpecs = (structuredReport.report?.equivalent_header_specs || []).slice(0, 5);
                  return (
                    <div style={{ overflowX: "auto" }}>
                      <table className="cmti-table cmti-bordered-grid">
                        <tbody>
                          <tr>
                            <td style={{ ...styles.cmtiLabelCell, width: "18%" }}>Code</td>
                            <td colSpan={5} style={{ textAlign: "center", fontWeight: 600 }}>
                              {structuredReport.report?.material_code || "Not specified"}
                            </td>
                          </tr>
                          <tr>
                            <td style={styles.cmtiLabelCell}>Colour</td>
                            <td colSpan={5} style={{ textAlign: "center" }}>
                              {structuredReport.report?.colour_code || "—"}
                            </td>
                          </tr>
                          <tr>
                            <td style={styles.cmtiLabelCell}>Equivalent Spec.</td>
                            {[0, 1, 2, 3, 4].map((idx) => (
                              <td key={idx} style={{ textAlign: "center", minWidth: 95 }}>
                                {headerSpecs[idx]?.spec_code || ""}
                              </td>
                            ))}
                          </tr>
                          <tr>
                            <td style={styles.cmtiLabelCell}>As Per Standard</td>
                            {[0, 1, 2, 3, 4].map((idx) => (
                              <td key={idx} style={{ textAlign: "center", minWidth: 95 }}>
                                {headerSpecs[idx]?.standard || ""}
                              </td>
                            ))}
                          </tr>
                        </tbody>
                      </table>
                    </div>
                  );
                })()}
              </div>

              {/* 2. SPECIFICATIONS */}
              <div style={styles.reportSection}>
                <h3 style={styles.cmtiHeading}>2. SPECIFICATIONS:</h3>
                {structuredReport.report?.chemical_composition?.length > 0 ? (
                  <div style={{ overflowX: "auto" }}>
                    <table className="cmti-table cmti-bordered-grid">
                      <thead>
                        <tr>
                          <th style={{ textAlign: "left" }}>Elements</th>
                          {structuredReport.report.chemical_composition.map((item, i) => (
                            <th key={i} style={{ textAlign: "center" }}>
                              {item.element}
                            </th>
                          ))}
                        </tr>
                      </thead>
                      <tbody>
                        <tr>
                          <td style={{ fontWeight: 600 }}>Minimum</td>
                          {structuredReport.report.chemical_composition.map((item, i) => (
                            <td key={i} style={{ textAlign: "center" }}>
                              {item.min_val || "-"}
                            </td>
                          ))}
                        </tr>
                        <tr>
                          <td style={{ fontWeight: 600 }}>Maximum</td>
                          {structuredReport.report.chemical_composition.map((item, i) => (
                            <td key={i} style={{ textAlign: "center" }}>
                              {item.max_val || "-"}
                            </td>
                          ))}
                        </tr>
                        <tr>
                          <td style={{ fontWeight: 600 }}>Verification</td>
                          {structuredReport.report.chemical_composition.map((item, i) => (
                            <td key={i} style={{ textAlign: "center" }}>
                              <div style={styles.verifyCellStack}>
                                {item.verification_status && (
                                  <span
                                    style={
                                      item.verification_status === "Verified"
                                        ? styles.verifiedBadge
                                        : styles.checkPageBadge
                                    }
                                  >
                                    {item.verification_status}
                                  </span>
                                )}
                                {item.source_page > 0 && (
                                  <button
                                    type="button"
                                    onClick={() =>
                                      setActiveCitation({
                                        page: item.source_page,
                                        excerpt: item.source_excerpt || "",
                                        label: `Element ${item.element}`,
                                      })
                                    }
                                    style={styles.pagePillBtn}
                                  >
                                    Page {item.source_page}
                                  </button>
                                )}
                              </div>
                            </td>
                          ))}
                        </tr>
                      </tbody>
                    </table>
                  </div>
                ) : (
                  <p style={styles.muted}>No chemical composition limits specified in source document.</p>
                )}
              </div>

              {/* 3. CHEMICAL COMPOSITION */}
              <div style={styles.reportSection}>
                <h3 style={styles.cmtiHeading}>3. CHEMICAL COMPOSITION:</h3>
                <p style={styles.cmtiParagraph}>
                  {structuredReport.report?.composition_footnote
                    ? `* ${structuredReport.report.composition_footnote} (Reference: ${structuredReport.file_name})`
                    : `* Chemical composition values above are extracted from ${structuredReport.file_name}. When procured against equivalent standards, composition shall conform to the respective standard.`}
                </p>
              </div>

              {/* 4. MECHANICAL PROPERTIES */}
              <div style={styles.reportSection}>
                <h3 style={styles.cmtiHeading}>4. MECHANICAL PROPERTIES:</h3>
                {structuredReport.report?.mechanical_properties?.length > 0 ? (
                  <div style={{ overflowX: "auto" }}>
                    <table className="cmti-table cmti-bordered-grid">
                      <tbody>
                        {structuredReport.report.mechanical_properties.map((row, i) => {
                          const unit = (row.unit || "").trim();
                          const minDisplay = row.min_val ? `${row.min_val} ${unit}`.trim() : "—";
                          const maxDisplay = row.max_val ? `${row.max_val} ${unit}`.trim() : "—";
                          return (
                            <Fragment key={i}>
                              <tr>
                                <td rowSpan={2} style={{ fontWeight: 600, width: "34%", verticalAlign: "middle" }}>
                                  {row.property_name}
                                </td>
                                <td style={{ textAlign: "center", width: "14%", fontWeight: 600 }}>Min:</td>
                                <td style={{ textAlign: "center", width: "26%" }}>{minDisplay}</td>
                                <td rowSpan={2} style={{ textAlign: "center", width: "26%", verticalAlign: "middle" }}>
                                  <div style={styles.verifyCellStack}>
                                    {row.verification_status && (
                                      <span
                                        style={
                                          row.verification_status === "Verified"
                                            ? styles.verifiedBadge
                                            : styles.checkPageBadge
                                        }
                                      >
                                        {row.verification_status}
                                      </span>
                                    )}
                                    {row.source_page > 0 && (
                                      <button
                                        type="button"
                                        onClick={() =>
                                          setActiveCitation({
                                            page: row.source_page,
                                            excerpt: row.source_excerpt || "",
                                            label: row.property_name,
                                          })
                                        }
                                        style={styles.pagePillBtn}
                                      >
                                        Page {row.source_page}
                                      </button>
                                    )}
                                  </div>
                                </td>
                              </tr>
                              <tr>
                                <td style={{ textAlign: "center", width: "14%", fontWeight: 600 }}>Max:</td>
                                <td style={{ textAlign: "center" }}>{maxDisplay}</td>
                              </tr>
                            </Fragment>
                          );
                        })}
                      </tbody>
                    </table>
                  </div>
                ) : (
                  <p style={styles.muted}>No mechanical property limits specified in source document.</p>
                )}
              </div>

              {/* 5. METALLURGICAL PROPERTIES */}
              <div style={styles.reportSection}>
                <h3 style={styles.cmtiHeading}>5. METALLURGICAL PROPERTIES:</h3>
                {(() => {
                  const defaultClauses = [
                    ["5.1", "Austenite grain size"],
                    ["5.2", "Inclusion rating"],
                    ["5.3", "Microstructure"],
                    ["5.4", "Freedom from defects"],
                    ["5.5", "Depth of decarburization"],
                    ["5.6", "Heat treatment condition as supplied"],
                    ["5.7", "Surface condition"],
                    ["5.8", "Test certificate"],
                  ];
                  const items = structuredReport.report?.metallurgical_properties || [];
                  const byClause = new Map(items.map((m) => [String(m.clause || "").trim(), m]));
                  const rows = defaultClauses.map(([clause, defParam]) => {
                    const hit = byClause.get(clause);
                    return {
                      label: `${clause} ${hit?.parameter || defParam}`,
                      requirement: hit?.requirement || "Not specified in source document",
                      verification_status: hit?.verification_status || "",
                      source_page: hit?.source_page || 0,
                      source_excerpt: hit?.source_excerpt || "",
                    };
                  });
                  const defaultSet = new Set(defaultClauses.map(([c]) => c));
                  items.forEach((m) => {
                    const c = String(m.clause || "").trim();
                    if (c && !defaultSet.has(c)) {
                      rows.push({
                        label: `${c} ${m.parameter || ""}`.trim(),
                        requirement: m.requirement || "Not specified in source document",
                        verification_status: m.verification_status || "",
                        source_page: m.source_page || 0,
                        source_excerpt: m.source_excerpt || "",
                      });
                    }
                  });
                  return (
                    <div style={{ overflowX: "auto" }}>
                      <table className="cmti-table cmti-bordered-grid">
                        <tbody>
                          {rows.map((r, i) => (
                            <tr key={i}>
                              <td style={{ fontWeight: 600, width: "30%" }}>{r.label}</td>
                              <td>{r.requirement}</td>
                              <td style={{ width: "20%", textAlign: "center" }}>
                                <div style={styles.verifyCellStack}>
                                  {r.verification_status && (
                                    <span
                                      style={
                                        r.verification_status === "Verified"
                                          ? styles.verifiedBadge
                                          : styles.checkPageBadge
                                      }
                                    >
                                      {r.verification_status}
                                    </span>
                                  )}
                                  {r.source_page > 0 && (
                                    <button
                                      type="button"
                                      onClick={() =>
                                        setActiveCitation({
                                          page: r.source_page,
                                          excerpt: r.source_excerpt || "",
                                          label: r.label,
                                        })
                                      }
                                      style={styles.pagePillBtn}
                                    >
                                      Page {r.source_page}
                                    </button>
                                  )}
                                </div>
                              </td>
                            </tr>
                          ))}
                        </tbody>
                      </table>
                    </div>
                  );
                })()}
              </div>

              {/* 6. EQUIVALENT SPECIFICATIONS */}
              <div style={styles.reportSection}>
                <h3 style={styles.cmtiHeading}>6. EQUIVALENT SPECIFICATIONS:</h3>
                {structuredReport.report?.equivalent_specifications?.length > 0 ? (
                  <div style={{ overflowX: "auto" }}>
                    <table className="cmti-table cmti-bordered-grid">
                      <thead>
                        <tr>
                          <th>Country</th>
                          <th>Standard Body</th>
                          <th>Equivalent Grade</th>
                          <th style={{ textAlign: "center" }}>Verification</th>
                        </tr>
                      </thead>
                      <tbody>
                        {structuredReport.report.equivalent_specifications.map((row, i) => (
                          <tr key={i}>
                            <td style={{ fontWeight: 600 }}>{row.country || "—"}</td>
                            <td>{row.standard_body || "—"}</td>
                            <td>{row.grade || "—"}</td>
                            <td style={{ textAlign: "center" }}>
                              <div style={styles.verifyCellStack}>
                                {row.verification_status && (
                                  <span
                                    style={
                                      row.verification_status === "Verified"
                                        ? styles.verifiedBadge
                                        : styles.checkPageBadge
                                    }
                                  >
                                    {row.verification_status}
                                  </span>
                                )}
                                {row.source_page > 0 && (
                                  <button
                                    type="button"
                                    onClick={() =>
                                      setActiveCitation({
                                        page: row.source_page,
                                        excerpt: row.source_excerpt || "",
                                        label: `${row.country || "Standard"} ${row.grade || ""}`.trim(),
                                      })
                                    }
                                    style={styles.pagePillBtn}
                                  >
                                    Page {row.source_page}
                                  </button>
                                )}
                              </div>
                            </td>
                          </tr>
                        ))}
                      </tbody>
                    </table>
                  </div>
                ) : (
                  <p style={styles.muted}>No equivalent specifications listed in source document.</p>
                )}
              </div>

              {/* Verified Appendix */}
              <div style={styles.citationBar}>
                <div style={styles.citationTitle}>
                  Verified Source Document: {structuredReport.file_name}
                </div>
                {structuredReport.report?.pages_analyzed?.length > 0 && (
                  <div style={styles.citationChips}>
                    {structuredReport.report.pages_analyzed.map((pageNum) => (
                      <span key={pageNum} style={styles.citeChip}>
                        Page {pageNum}
                      </span>
                    ))}
                  </div>
                )}
              </div>
            </div>
          </div>
        </div>
      )}
    </div>
  );
}

const styles = {
  page: {
    minHeight: "100vh",
    backgroundColor: "#f8fafc",
    color: "#0f172a",
    fontFamily: "var(--sans)",
    padding: "18px 24px",
  },
  header: {
    maxWidth: 1320,
    margin: "0 auto 18px auto",
    backgroundColor: "#0f172a",
    color: "#f8fafc",
    borderRadius: 14,
    padding: "16px 22px",
    display: "flex",
    justifyContent: "space-between",
    alignItems: "center",
    flexWrap: "wrap",
    gap: 16,
    boxShadow: "0 10px 25px -5px rgba(15, 23, 42, 0.16)",
  },
  headerLeft: { display: "flex", flexDirection: "column", gap: 4 },
  badgeRow: { display: "flex", gap: 8, alignItems: "center", flexWrap: "wrap" },
  badge: {
    fontSize: 10.5,
    fontWeight: 700,
    letterSpacing: "0.08em",
    color: "#38bdf8",
    backgroundColor: "rgba(56, 189, 248, 0.14)",
    border: "1px solid rgba(56, 189, 248, 0.28)",
    padding: "3px 9px",
    borderRadius: 999,
  },
  subBadge: { fontSize: 11, fontWeight: 600, color: "#94a3b8", letterSpacing: "0.02em" },
  title: { margin: 0, fontSize: 20, fontWeight: 700, color: "#ffffff", letterSpacing: "-0.01em" },
  kpiRow: { display: "flex", gap: 10, flexWrap: "wrap" },
  kpiCard: {
    backgroundColor: "rgba(255, 255, 255, 0.06)",
    backdropFilter: "blur(10px)",
    WebkitBackdropFilter: "blur(10px)",
    border: "1px solid rgba(255, 255, 255, 0.12)",
    borderRadius: 10,
    padding: "7px 13px",
    display: "flex",
    flexDirection: "column",
    minWidth: 124,
  },
  kpiLabel: { fontSize: 9.5, fontWeight: 700, color: "#94a3b8", letterSpacing: "0.07em" },
  kpiValue: {
    marginTop: 3,
    fontSize: 12.5,
    fontWeight: 600,
    color: "#f8fafc",
    display: "flex",
    alignItems: "center",
    gap: 7,
  },
  dot: { width: 8, height: 8, borderRadius: "50%", flexShrink: 0 },
  toast: {
    maxWidth: 1320,
    margin: "0 auto 14px auto",
    padding: "11px 16px",
    borderRadius: 10,
    border: "1px solid",
    fontSize: 13.5,
    fontWeight: 500,
  },
  grid: {
    maxWidth: 1320,
    margin: "0 auto",
    display: "grid",
    gridTemplateColumns: "316px 1fr",
    gap: 20,
    alignItems: "start",
  },
  sidebar: { display: "flex", flexDirection: "column", gap: 16 },
  mainPanel: {
    backgroundColor: "#ffffff",
    border: "1px solid #e2e8f0",
    borderRadius: 14,
    padding: 20,
    height: "calc(100vh - 148px)",
    minHeight: 600,
    maxHeight: 860,
    overflow: "hidden",
    display: "flex",
    flexDirection: "column",
    boxShadow: "0 1px 3px rgba(15, 23, 42, 0.04)",
  },
  card: {
    backgroundColor: "#ffffff",
    border: "1px solid #e2e8f0",
    borderRadius: 14,
    padding: 16,
    boxShadow: "0 1px 3px rgba(15, 23, 42, 0.04)",
  },
  cardHeaderRow: { display: "flex", justifyContent: "space-between", alignItems: "center", marginBottom: 12 },
  cardTitle: { margin: 0, fontSize: 14.5, fontWeight: 700, color: "#0f172a" },
  cardSub: { margin: "3px 0 11px 0", fontSize: 12, color: "#64748b" },
  countTag: {
    backgroundColor: "#eff6ff",
    color: "#2563eb",
    fontWeight: 700,
    fontSize: 12,
    padding: "2px 8px",
    borderRadius: 999,
  },
  uploadForm: { display: "flex", flexDirection: "column", gap: 9 },
  dropzone: {
    border: "1.5px dashed #cbd5e1",
    borderRadius: 10,
    padding: "12px 10px",
    textAlign: "center",
    cursor: "pointer",
    backgroundColor: "#f8fafc",
  },
  dropText: { fontSize: 12.5, fontWeight: 600, color: "#334155", wordBreak: "break-word" },
  primaryBtn: {
    backgroundColor: "#2563eb",
    color: "#ffffff",
    border: "none",
    borderRadius: 8,
    padding: "9px 14px",
    fontSize: 13.5,
    fontWeight: 600,
    cursor: "pointer",
  },
  muted: { margin: "8px 0 0 0", fontSize: 13, color: "#64748b" },
  dropdownWrap: { position: "relative", display: "flex", flexDirection: "column", gap: 10 },
  dropdownTrigger: {
    width: "100%",
    display: "flex",
    alignItems: "center",
    justifyContent: "space-between",
    gap: 10,
    padding: "10px 12px",
    backgroundColor: "#f8fafc",
    border: "1px solid #cbd5e1",
    borderRadius: 10,
    cursor: "pointer",
    textAlign: "left",
  },
  dropdownSelectedLeft: { display: "flex", flexDirection: "column", gap: 5, minWidth: 0, flex: 1 },
  dropdownFileName: {
    fontSize: 13,
    fontWeight: 600,
    color: "#0f172a",
    whiteSpace: "nowrap",
    overflow: "hidden",
    textOverflow: "ellipsis",
  },
  dropdownBadges: { display: "flex", alignItems: "center", gap: 6 },
  pageMiniBadge: {
    fontSize: 11,
    fontWeight: 600,
    color: "#475569",
    backgroundColor: "#e2e8f0",
    padding: "1px 7px",
    borderRadius: 999,
  },
  chevron: { fontSize: 13, color: "#64748b", transition: "transform 0.15s ease", flexShrink: 0 },
  dropdownMenu: {
    position: "absolute",
    top: "calc(100% - 92px)",
    left: 0,
    right: 0,
    zIndex: 30,
    backgroundColor: "#ffffff",
    border: "1px solid #cbd5e1",
    borderRadius: 10,
    boxShadow: "0 14px 28px -6px rgba(15, 23, 42, 0.16)",
    maxHeight: 240,
    overflowY: "auto",
    padding: "4px 0",
  },
  dropdownItem: {
    width: "100%",
    display: "flex",
    flexDirection: "column",
    gap: 4,
    padding: "9px 12px",
    border: "none",
    borderBottom: "1px solid #f1f5f9",
    cursor: "pointer",
    textAlign: "left",
  },
  dropdownItemName: {
    fontSize: 12.5,
    fontWeight: 600,
    color: "#0f172a",
    whiteSpace: "nowrap",
    overflow: "hidden",
    textOverflow: "ellipsis",
  },
  selectedDocMetaBox: {
    backgroundColor: "#f8fafc",
    border: "1px solid #e2e8f0",
    borderRadius: 10,
    padding: "10px 12px",
    display: "flex",
    flexDirection: "column",
    gap: 8,
  },
  selectedDocMetaRow: {
    display: "flex",
    justifyContent: "space-between",
    alignItems: "center",
    fontSize: 12,
    color: "#475569",
  },
  sidebarReindexBtn: {
    width: "100%",
    display: "inline-flex",
    alignItems: "center",
    justifyContent: "center",
    gap: 6,
    backgroundColor: "#ffffff",
    color: "#334155",
    border: "1px solid #cbd5e1",
    borderRadius: 8,
    padding: "7px 10px",
    fontSize: 12.5,
    fontWeight: 600,
  },
  statusTag: {
    backgroundColor: "#ecfdf5",
    color: "#065f46",
    border: "1px solid #a7f3d0",
    padding: "1px 8px",
    borderRadius: 999,
    fontSize: 11,
    fontWeight: 600,
  },
  tabBar: {
    display: "flex",
    justifyContent: "space-between",
    gap: 12,
    alignItems: "center",
    borderBottom: "1px solid #e2e8f0",
    paddingBottom: 12,
    marginBottom: 14,
    flexWrap: "wrap",
  },
  segmentedTabs: {
    display: "inline-flex",
    backgroundColor: "#f1f5f9",
    padding: 4,
    borderRadius: 10,
    gap: 4,
  },
  tab: {
    backgroundColor: "transparent",
    color: "#475569",
    border: "none",
    borderRadius: 7,
    padding: "7px 14px",
    fontSize: 13,
    fontWeight: 600,
    cursor: "pointer",
  },
  activeTab: {
    backgroundColor: "#0f172a",
    color: "#ffffff",
    border: "none",
    borderRadius: 7,
    padding: "7px 14px",
    fontSize: 13,
    fontWeight: 600,
    cursor: "pointer",
    boxShadow: "0 1px 3px rgba(15, 23, 42, 0.2)",
  },
  tabRightGroup: { display: "flex", alignItems: "center", gap: 8, minWidth: 0, flexWrap: "wrap" },
  activeSpecPill: {
    display: "inline-flex",
    alignItems: "center",
    gap: 6,
    backgroundColor: "#f8fafc",
    border: "1px solid #e2e8f0",
    borderRadius: 999,
    padding: "5px 12px",
    fontSize: 12,
    maxWidth: 320,
  },
  activeSpecDot: {
    width: 7,
    height: 7,
    borderRadius: "50%",
    backgroundColor: "#10b981",
    flexShrink: 0,
  },
  activeSpecLabel: { color: "#64748b", fontWeight: 600, flexShrink: 0 },
  activeSpecName: {
    color: "#0f172a",
    fontWeight: 700,
    whiteSpace: "nowrap",
    overflow: "hidden",
    textOverflow: "ellipsis",
  },
  liveBadge: {
    display: "flex",
    alignItems: "center",
    gap: 8,
    backgroundColor: "#eff6ff",
    color: "#1d4ed8",
    padding: "5px 11px",
    borderRadius: 8,
    fontSize: 12,
    fontWeight: 600,
  },
  stopBtn: {
    backgroundColor: "#ef4444",
    color: "#fff",
    border: "none",
    borderRadius: 5,
    padding: "2px 8px",
    fontSize: 11,
    fontWeight: 700,
    cursor: "pointer",
  },
  chatToolbar: {
    display: "flex",
    alignItems: "center",
    justifyContent: "space-between",
    gap: 10,
    marginBottom: 12,
    flexWrap: "wrap",
  },
  chatToolbarLeft: { display: "flex", alignItems: "center", gap: 8, flex: 1, minWidth: 0 },
  promptsToggleBtn: {
    display: "inline-flex",
    alignItems: "center",
    gap: 6,
    backgroundColor: "#f8fafc",
    color: "#334155",
    border: "1px solid #cbd5e1",
    borderRadius: 8,
    padding: "7px 12px",
    fontSize: 12.5,
    fontWeight: 600,
    cursor: "pointer",
    flexShrink: 0,
  },
  inlineChipRow: { display: "flex", alignItems: "center", gap: 6, minWidth: 0, overflow: "hidden" },
  compactChip: {
    backgroundColor: "#ffffff",
    color: "#475569",
    border: "1px solid #e2e8f0",
    borderRadius: 999,
    padding: "5px 11px",
    fontSize: 12,
    cursor: "pointer",
    whiteSpace: "nowrap",
    overflow: "hidden",
    textOverflow: "ellipsis",
    maxWidth: 230,
  },
  promptsDrawer: {
    display: "flex",
    flexWrap: "wrap",
    gap: 8,
    padding: 12,
    marginBottom: 12,
    backgroundColor: "#f8fafc",
    border: "1px solid #e2e8f0",
    borderRadius: 10,
  },
  summarizeBtn: {
    display: "inline-flex",
    alignItems: "center",
    gap: 7,
    backgroundColor: "#2563eb",
    color: "#ffffff",
    border: "none",
    borderRadius: 8,
    padding: "7px 14px",
    fontSize: 12.5,
    fontWeight: 600,
    flexShrink: 0,
  },
  askBar: {
    display: "flex",
    alignItems: "center",
    gap: 8,
    backgroundColor: "#ffffff",
    border: "1px solid #cbd5e1",
    borderRadius: 12,
    padding: "6px 6px 6px 14px",
    boxShadow: "0 2px 8px rgba(15, 23, 42, 0.06)",
  },
  askInput: {
    flex: 1,
    border: "none",
    outline: "none",
    fontSize: 14,
    color: "#0f172a",
    backgroundColor: "transparent",
    padding: "6px 0",
  },
  askBtn: {
    backgroundColor: "#2563eb",
    color: "#ffffff",
    border: "none",
    borderRadius: 8,
    padding: "9px 20px",
    fontSize: 13.5,
    fontWeight: 600,
    cursor: "pointer",
    flexShrink: 0,
  },
  reportConfigCard: {
    backgroundColor: "#f8fafc",
    border: "1px solid #e2e8f0",
    borderRadius: 12,
    padding: 18,
    marginBottom: 16,
  },
  reportConfigHeader: {
    display: "flex",
    justifyContent: "space-between",
    alignItems: "flex-start",
    gap: 12,
    marginBottom: 14,
    flexWrap: "wrap",
  },
  reportConfigEyebrow: {
    fontSize: 10.5,
    fontWeight: 700,
    color: "#2563eb",
    letterSpacing: "0.07em",
    marginBottom: 3,
  },
  reportConfigTitle: { margin: 0, fontSize: 15, fontWeight: 700, color: "#0f172a" },
  templatesDrawer: {
    display: "flex",
    flexWrap: "wrap",
    gap: 8,
    padding: 12,
    marginBottom: 14,
    backgroundColor: "#ffffff",
    border: "1px solid #e2e8f0",
    borderRadius: 10,
  },
  reportFormRow: {
    display: "flex",
    alignItems: "flex-end",
    gap: 12,
    flexWrap: "wrap",
  },
  reportInputCol: { flex: "1 1 280px", display: "flex", flexDirection: "column", gap: 5 },
  reportFieldLabel: { fontSize: 12, fontWeight: 600, color: "#334155" },
  lightInput: {
    width: "100%",
    padding: "10px 13px",
    fontSize: 13.5,
    color: "#0f172a",
    backgroundColor: "#ffffff",
    border: "1px solid #cbd5e1",
    borderRadius: 8,
    outline: "none",
  },
  enrichCheckboxLabel: {
    display: "inline-flex",
    alignItems: "center",
    gap: 8,
    fontSize: 13,
    fontWeight: 500,
    color: "#334155",
    cursor: "pointer",
    userSelect: "none",
    paddingBottom: 10,
  },
  reportActionBtn: {
    display: "inline-flex",
    alignItems: "center",
    gap: 8,
    backgroundColor: "#2563eb",
    color: "#ffffff",
    border: "none",
    borderRadius: 8,
    padding: "10px 20px",
    fontSize: 13.5,
    fontWeight: 600,
    flexShrink: 0,
  },
  presetBox: {
    backgroundColor: "#f8fafc",
    border: "1px solid #e2e8f0",
    borderRadius: 10,
    padding: "10px 12px",
    marginBottom: 12,
  },
  presetLabel: {
    display: "block",
    fontSize: 11,
    fontWeight: 700,
    color: "#64748b",
    textTransform: "uppercase",
    letterSpacing: "0.04em",
    marginBottom: 8,
  },
  presetList: { display: "flex", flexWrap: "wrap", gap: 6 },
  presetChip: {
    backgroundColor: "#ffffff",
    border: "1px solid #cbd5e1",
    borderRadius: 6,
    padding: "5px 10px",
    fontSize: 12,
    color: "#1e293b",
    cursor: "pointer",
    textAlign: "left",
  },
  chatContainer: { display: "flex", flexDirection: "column", flex: 1, minHeight: 0 },
  chatHistory: {
    flex: 1,
    minHeight: 0,
    overflowY: "auto",
    display: "flex",
    flexDirection: "column",
    gap: 12,
    paddingRight: 4,
    marginBottom: 12,
  },
  userBubble: {
    alignSelf: "flex-end",
    maxWidth: "78%",
    backgroundColor: "#2563eb",
    color: "#ffffff",
    padding: "12px 16px",
    borderRadius: 12,
  },
  botBubble: {
    alignSelf: "flex-start",
    maxWidth: "94%",
    backgroundColor: "#f8fafc",
    border: "1px solid #e2e8f0",
    padding: "14px 16px",
    borderRadius: 12,
  },
  msgRole: { fontSize: 11, fontWeight: 700, opacity: 0.75, marginBottom: 6 },
  matchedPdfBanner: {
    backgroundColor: "#ecfdf5",
    border: "1px solid #a7f3d0",
    color: "#065f46",
    padding: "6px 10px",
    borderRadius: 6,
    fontSize: 12,
    marginBottom: 10,
  },
  msgText: { fontSize: 14, lineHeight: 1.6, whiteSpace: "pre-wrap" },
  citationBar: {
    marginTop: 12,
    paddingTop: 10,
    borderTop: "1px solid #e2e8f0",
  },
  citationTitle: { fontSize: 11, fontWeight: 700, color: "#64748b", marginBottom: 6 },
  citationChips: { display: "flex", flexWrap: "wrap", gap: 6 },
  citeChip: {
    backgroundColor: "#eff6ff",
    color: "#1d4ed8",
    border: "1px solid #bfdbfe",
    borderRadius: 6,
    padding: "3px 8px",
    fontSize: 11,
    fontWeight: 600,
    cursor: "pointer",
  },
  activeCiteChip: {
    backgroundColor: "#1d4ed8",
    color: "#ffffff",
    border: "1px solid #1d4ed8",
    borderRadius: 6,
    padding: "3px 8px",
    fontSize: 11,
    fontWeight: 600,
    cursor: "pointer",
  },
  excerptDrawer: {
    marginTop: 8,
    padding: "10px 12px",
    backgroundColor: "#ffffff",
    border: "1px solid #cbd5e1",
    borderRadius: 8,
    fontSize: 12,
    color: "#334155",
  },
  excerptText: { margin: "6px 0 0 0", lineHeight: 1.5, whiteSpace: "pre-wrap" },
  inputRow: { display: "flex", gap: 10 },
  searchInput: {
    flex: 1,
    padding: "11px 14px",
    fontSize: 14,
    borderRadius: 8,
    border: "1px solid #cbd5e1",
    outline: "none",
  },
  searchBtn: {
    backgroundColor: "#0f172a",
    color: "#ffffff",
    border: "none",
    borderRadius: 8,
    padding: "0 22px",
    fontSize: 14,
    fontWeight: 600,
    cursor: "pointer",
  },
  reportContainer: {
    display: "flex",
    flexDirection: "column",
    flex: 1,
    minHeight: 0,
    overflowY: "auto",
  },
  reportSheet: {
    marginTop: 14,
    border: "1px solid #cbd5e1",
    borderRadius: 10,
    padding: 22,
    backgroundColor: "#ffffff",
  },
  reportActions: {
    display: "flex",
    justifyContent: "space-between",
    alignItems: "center",
    borderBottom: "1px solid #e2e8f0",
    paddingBottom: 12,
    marginBottom: 16,
    flexWrap: "wrap",
    gap: 8,
  },
  reportLabel: { fontSize: 11, fontWeight: 700, color: "#2563eb", letterSpacing: "0.06em" },
  btnGroup: { display: "flex", gap: 8 },
  secondaryBtn: {
    backgroundColor: "#f1f5f9",
    color: "#0f172a",
    border: "1px solid #cbd5e1",
    borderRadius: 6,
    padding: "6px 12px",
    fontSize: 12,
    fontWeight: 600,
    cursor: "pointer",
  },
  downloadBtn: {
    backgroundColor: "#0f172a",
    color: "#ffffff",
    border: "none",
    borderRadius: 6,
    padding: "6px 12px",
    fontSize: 12,
    fontWeight: 600,
    cursor: "pointer",
  },
  mdH2: {
    fontSize: 16,
    fontWeight: 700,
    color: "#0f172a",
    borderBottom: "1px solid #e2e8f0",
    paddingBottom: 4,
    margin: "16px 0 8px 0",
  },
  mdH3: { fontSize: 14, fontWeight: 700, color: "#1e293b", margin: "12px 0 6px 0" },
  mdP: { fontSize: 14, lineHeight: 1.65, margin: "4px 0", color: "#1e293b" },
  mdBullet: { fontSize: 14, lineHeight: 1.6, paddingLeft: 14, margin: "3px 0", color: "#1e293b" },
  table: { width: "100%", borderCollapse: "collapse", fontSize: 13 },
  th: {
    backgroundColor: "#f1f5f9",
    color: "#0f172a",
    fontWeight: 700,
    textAlign: "left",
    padding: "8px 10px",
    border: "1px solid #cbd5e1",
  },
  td: { padding: "7px 10px", border: "1px solid #cbd5e1", color: "#334155" },
  docSelectorBar: {
    display: "flex",
    alignItems: "center",
    justifyContent: "space-between",
    gap: 12,
    flexWrap: "wrap",
    backgroundColor: "#f8fafc",
    border: "1px solid #e2e8f0",
    borderRadius: 10,
    padding: "10px 14px",
    marginBottom: 14,
  },
  docSelectorGroup: {
    display: "flex",
    alignItems: "center",
    gap: 10,
    flex: "1 1 280px",
    minWidth: 0,
  },
  docSelectorLabel: {
    fontSize: 11,
    fontWeight: 700,
    color: "#475569",
    textTransform: "uppercase",
    letterSpacing: "0.04em",
    whiteSpace: "nowrap",
  },
  docSelect: {
    flex: 1,
    minWidth: 180,
    appearance: "none",
    WebkitAppearance: "none",
    padding: "8px 34px 8px 12px",
    fontSize: 13,
    fontWeight: 600,
    color: "#0f172a",
    backgroundColor: "#ffffff",
    backgroundImage:
      "url(\"data:image/svg+xml,%3Csvg xmlns='http://www.w3.org/2000/svg' width='14' height='14' viewBox='0 0 24 24' fill='none' stroke='%23475569' stroke-width='2.2' stroke-linecap='round' stroke-linejoin='round'%3E%3Cpolyline points='6 9 12 15 18 9'%3E%3C/polyline%3E%3C/svg%3E\")",
    backgroundRepeat: "no-repeat",
    backgroundPosition: "right 10px center",
    border: "1px solid #cbd5e1",
    borderRadius: 8,
    boxShadow: "0 1px 2px rgba(15, 23, 42, 0.04)",
    outline: "none",
    cursor: "pointer",
    textOverflow: "ellipsis",
  },
  docActionsGroup: {
    display: "flex",
    alignItems: "center",
    gap: 8,
    flexWrap: "wrap",
  },
  summarizeBtn: {
    display: "inline-flex",
    alignItems: "center",
    gap: 7,
    backgroundColor: "#0f766e",
    color: "#ffffff",
    border: "none",
    borderRadius: 8,
    padding: "8px 14px",
    fontSize: 13,
    fontWeight: 600,
    whiteSpace: "nowrap",
  },
  reindexBtn: {
    display: "inline-flex",
    alignItems: "center",
    gap: 7,
    backgroundColor: "#334155",
    color: "#ffffff",
    border: "none",
    borderRadius: 8,
    padding: "8px 12px",
    fontSize: 13,
    fontWeight: 600,
    whiteSpace: "nowrap",
  },
  reportActionBtn: {
    display: "inline-flex",
    alignItems: "center",
    gap: 7,
    backgroundColor: "#2563eb",
    color: "#ffffff",
    border: "none",
    borderRadius: 8,
    padding: "8px 14px",
    fontSize: 13,
    fontWeight: 600,
    whiteSpace: "nowrap",
  },
  modalOverlay: {
    position: "fixed",
    inset: 0,
    backgroundColor: "rgba(15, 23, 42, 0.7)",
    backdropFilter: "blur(3px)",
    display: "flex",
    justifyContent: "center",
    alignItems: "center",
    padding: "20px",
    zIndex: 1000,
  },
  modalContent: {
    width: "100%",
    maxWidth: 900,
    maxHeight: "85vh",
    overflowY: "auto",
    backgroundColor: "#ffffff",
    borderRadius: 14,
    border: "1px solid #cbd5e1",
    boxShadow: "0 24px 48px rgba(15, 23, 42, 0.28)",
  },
  modalHeader: {
    position: "sticky",
    top: 0,
    zIndex: 10,
    backgroundColor: "#ffffff",
    display: "flex",
    justifyContent: "space-between",
    alignItems: "center",
    gap: 16,
    borderBottom: "2px solid #e2e8f0",
    padding: "18px 28px 14px 28px",
    flexWrap: "wrap",
  },
  modalBody: {
    padding: "20px 28px 28px 28px",
  },
  modalTitle: {
    margin: "4px 0 4px 0",
    fontSize: 19,
    fontWeight: 700,
    color: "#0f172a",
  },
  modalMeta: {
    fontSize: 12,
    color: "#64748b",
  },
  reportSection: {
    marginBottom: 22,
  },
  cmtiHeading: {
    fontSize: 15,
    fontWeight: 700,
    color: "#0f172a",
    margin: "0 0 8px 0",
    letterSpacing: "0.02em",
    textTransform: "uppercase",
  },
  cmtiParagraph: {
    fontSize: 14,
    lineHeight: 1.65,
    color: "#1e293b",
    margin: "0 0 12px 0",
  },
  cmtiLabelCell: {
    fontWeight: 600,
    backgroundColor: "#f8fafc",
    textAlign: "center",
  },
  standardsList: {
    margin: "8px 0 0 0",
    paddingLeft: 20,
    color: "#1e293b",
    fontSize: 14,
    lineHeight: 1.65,
  },
  standardItem: {
    marginBottom: 4,
  },
  verifyCellStack: {
    display: "inline-flex",
    flexDirection: "column",
    alignItems: "center",
    gap: 4,
  },
  verifiedBadge: {
    display: "inline-block",
    backgroundColor: "#dcfce7",
    color: "#166534",
    border: "1px solid #86efac",
    borderRadius: 999,
    padding: "1px 8px",
    fontSize: 11,
    fontWeight: 700,
    whiteSpace: "nowrap",
  },
  checkPageBadge: {
    display: "inline-block",
    backgroundColor: "#fef3c7",
    color: "#92400e",
    border: "1px solid #fcd34d",
    borderRadius: 999,
    padding: "1px 8px",
    fontSize: 11,
    fontWeight: 700,
    whiteSpace: "nowrap",
  },
  pagePillBtn: {
    backgroundColor: "#eff6ff",
    color: "#1d4ed8",
    border: "1px solid #93c5fd",
    borderRadius: 999,
    padding: "2px 9px",
    fontSize: 11,
    fontWeight: 600,
    cursor: "pointer",
    whiteSpace: "nowrap",
  },
  splitVerifyPanel: {
    border: "1.5px solid #2563eb",
    borderRadius: 12,
    backgroundColor: "#f8fafc",
    padding: 16,
    marginBottom: 22,
  },
  splitVerifyHeader: {
    display: "flex",
    justifyContent: "space-between",
    alignItems: "center",
    gap: 12,
    marginBottom: 12,
    flexWrap: "wrap",
  },
  splitVerifyGrid: {
    display: "grid",
    gridTemplateColumns: "1fr 1.35fr",
    gap: 14,
    alignItems: "stretch",
  },
  splitExcerptBox: {
    backgroundColor: "#ffffff",
    border: "1px solid #cbd5e1",
    borderRadius: 8,
    padding: 14,
    overflowY: "auto",
    maxHeight: 380,
  },
  splitExcerptText: {
    margin: "8px 0 0 0",
    fontSize: 13,
    lineHeight: 1.65,
    color: "#0f172a",
    backgroundColor: "#fef9c3",
    padding: "10px 12px",
    borderRadius: 6,
    border: "1px solid #fde047",
    whiteSpace: "pre-wrap",
  },
  splitIframeWrap: {
    border: "1px solid #cbd5e1",
    borderRadius: 8,
    overflow: "hidden",
    backgroundColor: "#ffffff",
    height: 380,
  },
  splitIframe: {
    width: "100%",
    height: "100%",
    border: "none",
  },
};