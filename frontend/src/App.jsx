import { useState, useEffect, useRef } from "react";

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

  const refreshSystem = async () => {
    try {
      const [rootRes, docsRes] = await Promise.all([
        fetch(`${API_BASE}/`),
        fetch(`${API_BASE}/documents`),
      ]);
      const root = await rootRes.json();
      const docs = await docsRes.json();
      setStatus({
        backend: true,
        ollama: Boolean(root.ollama_running),
        db: Boolean(root.database_connected),
        model: root.llm_model || "llama3.2",
      });
      setDocuments(docs.documents || []);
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
      refreshSystem();
    } catch (err) {
      showToast("error", err.message);
    } finally {
      setUploading(false);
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

  return (
    <div style={styles.page}>
      <header style={styles.header}>
        <div>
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
                style={{
                  ...styles.dot,
                  backgroundColor: status.backend && status.db ? "#10b981" : "#ef4444",
                }}
              />
              {status.backend && status.db ? "Connected" : "Offline"}
            </span>
          </div>
          <div style={styles.kpiCard}>
            <span style={styles.kpiLabel}>LOCAL LLM ENGINE</span>
            <span style={styles.kpiValue}>
              <span
                style={{
                  ...styles.dot,
                  backgroundColor: status.ollama ? "#10b981" : "#f59e0b",
                }}
              />
              {status.ollama ? "Ollama Ready" : "Not Running"}
            </span>
          </div>
          <div style={styles.kpiCard}>
            <span style={styles.kpiLabel}>INDEXED CORPUS</span>
            <span style={styles.kpiValue}>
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
              <label style={styles.dropzone}>
                <input
                  type="file"
                  accept=".pdf"
                  onChange={(e) => setFile(e.target.files[0])}
                  style={{ display: "none" }}
                />
                <span style={styles.dropText}>
                  {file ? `Selected: ${file.name}` : "+ Select Metallurgy / Steel PDF"}
                </span>
              </label>
              <button
                type="submit"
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
              <div style={styles.docList}>
                {documents.map((doc) => (
                  <div key={doc.id} style={styles.docItem}>
                    <div style={styles.docName} title={doc.file_name}>
                      {doc.file_name}
                    </div>
                    <div style={styles.docMeta}>
                      <span>{doc.page_count} pages</span>
                      <span style={styles.statusTag}>{doc.processing_status}</span>
                    </div>
                  </div>
                ))}
              </div>
            )}
          </div>
        </aside>

        <section style={styles.mainPanel}>
          <div style={styles.tabBar}>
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
            {loading && (
              <div style={styles.liveBadge}>
                Generating locally ({elapsed}s)...
                <button onClick={stopGeneration} style={styles.stopBtn}>
                  Stop
                </button>
              </div>
            )}
          </div>

          {mode === "chat" ? (
            <div style={styles.chatContainer}>
              <div style={styles.presetBox}>
                <span style={styles.presetLabel}>One-Click Engineering Queries:</span>
                <div style={styles.presetList}>
                  {SAMPLE_PROMPTS.map((q, i) => (
                    <button
                      key={i}
                      type="button"
                      onClick={() => runStreamQuery(q)}
                      disabled={loading}
                      style={styles.presetChip}
                    >
                      {q}
                    </button>
                  ))}
                </div>
              </div>

              <div style={styles.chatHistory}>
                {messages.map((m, idx) => (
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
                onSubmit={(e) => {
                  e.preventDefault();
                  runStreamQuery(input);
                }}
                style={styles.inputRow}
              >
                <input
                  type="text"
                  value={input}
                  onChange={(e) => setInput(e.target.value)}
                  placeholder="Ask about ASTM grades, yield strength, Fe-C diagrams, or heat treatments..."
                  style={styles.searchInput}
                />
                <button type="submit" disabled={loading} style={styles.searchBtn}>
                  Ask AI
                </button>
              </form>
            </div>
          ) : (
            <div style={styles.reportContainer}>
              <div style={styles.presetBox}>
                <span style={styles.presetLabel}>Formal Engineering Report Templates:</span>
                <div style={styles.presetList}>
                  {REPORT_TEMPLATES.map((tpl, i) => (
                    <button
                      key={i}
                      type="button"
                      onClick={() => runStreamQuery(tpl)}
                      disabled={loading}
                      style={styles.presetChip}
                    >
                      {tpl}
                    </button>
                  ))}
                </div>
              </div>

              <form
                onSubmit={(e) => {
                  e.preventDefault();
                  runStreamQuery(input);
                }}
                style={styles.inputRow}
              >
                <input
                  type="text"
                  value={input}
                  onChange={(e) => setInput(e.target.value)}
                  placeholder="Enter custom report topic (e.g., Yield Strength and Creep Properties of Structural Steel)..."
                  style={styles.searchInput}
                />
                <button type="submit" disabled={loading} style={styles.primaryBtn}>
                  {loading ? "Generating..." : "Generate Report"}
                </button>
              </form>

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
  );
}

const styles = {
  page: {
    minHeight: "100vh",
    backgroundColor: "#f1f5f9",
    color: "#0f172a",
    fontFamily: "system-ui, -apple-system, BlinkMacSystemFont, 'Segoe UI', sans-serif",
    padding: "20px 24px",
  },
  header: {
    maxWidth: 1280,
    margin: "0 auto 20px auto",
    backgroundColor: "#0f172a",
    color: "#f8fafc",
    borderRadius: 14,
    padding: "18px 24px",
    display: "flex",
    justifyContent: "space-between",
    alignItems: "center",
    flexWrap: "wrap",
    gap: 16,
  },
  badgeRow: { display: "flex", gap: 8, alignItems: "center", marginBottom: 6 },
  badge: {
    fontSize: 11,
    fontWeight: 700,
    letterSpacing: "0.08em",
    color: "#38bdf8",
    backgroundColor: "rgba(56, 189, 248, 0.14)",
    padding: "3px 8px",
    borderRadius: 4,
  },
  subBadge: { fontSize: 11, fontWeight: 600, color: "#94a3b8" },
  title: { margin: 0, fontSize: 20, fontWeight: 700, color: "#ffffff" },
  kpiRow: { display: "flex", gap: 10, flexWrap: "wrap" },
  kpiCard: {
    backgroundColor: "#1e293b",
    border: "1px solid #334155",
    borderRadius: 10,
    padding: "8px 14px",
    display: "flex",
    flexDirection: "column",
    minWidth: 125,
  },
  kpiLabel: { fontSize: 10, fontWeight: 700, color: "#94a3b8", letterSpacing: "0.06em" },
  kpiValue: {
    marginTop: 4,
    fontSize: 13,
    fontWeight: 700,
    color: "#f8fafc",
    display: "flex",
    alignItems: "center",
    gap: 7,
  },
  dot: { width: 8, height: 8, borderRadius: "50%" },
  toast: {
    maxWidth: 1280,
    margin: "0 auto 16px auto",
    padding: "12px 16px",
    borderRadius: 8,
    border: "1px solid",
    fontSize: 14,
    fontWeight: 500,
  },
  grid: {
    maxWidth: 1280,
    margin: "0 auto",
    display: "grid",
    gridTemplateColumns: "310px 1fr",
    gap: 20,
    alignItems: "start",
  },
  sidebar: { display: "flex", flexDirection: "column", gap: 16 },
  mainPanel: {
    backgroundColor: "#ffffff",
    border: "1px solid #e2e8f0",
    borderRadius: 14,
    padding: 20,
    minHeight: 650,
    display: "flex",
    flexDirection: "column",
  },
  card: {
    backgroundColor: "#ffffff",
    border: "1px solid #e2e8f0",
    borderRadius: 14,
    padding: 18,
  },
  cardHeaderRow: { display: "flex", justifyContent: "space-between", alignItems: "center" },
  cardTitle: { margin: 0, fontSize: 15, fontWeight: 700, color: "#0f172a" },
  cardSub: { margin: "4px 0 14px 0", fontSize: 12, color: "#64748b" },
  countTag: {
    backgroundColor: "#eff6ff",
    color: "#2563eb",
    fontWeight: 700,
    fontSize: 12,
    padding: "2px 8px",
    borderRadius: 999,
  },
  uploadForm: { display: "flex", flexDirection: "column", gap: 10 },
  dropzone: {
    border: "1.5px dashed #94a3b8",
    borderRadius: 8,
    padding: "16px 10px",
    textAlign: "center",
    cursor: "pointer",
    backgroundColor: "#f8fafc",
  },
  dropText: { fontSize: 13, fontWeight: 600, color: "#334155", wordBreak: "break-word" },
  primaryBtn: {
    backgroundColor: "#2563eb",
    color: "#ffffff",
    border: "none",
    borderRadius: 8,
    padding: "10px 16px",
    fontSize: 14,
    fontWeight: 600,
    cursor: "pointer",
  },
  muted: { margin: "10px 0 0 0", fontSize: 13, color: "#64748b" },
  docList: { marginTop: 12, display: "flex", flexDirection: "column", gap: 8 },
  docItem: {
    padding: "10px 12px",
    borderRadius: 8,
    backgroundColor: "#f8fafc",
    border: "1px solid #e2e8f0",
  },
  docName: {
    fontSize: 13,
    fontWeight: 600,
    whiteSpace: "nowrap",
    overflow: "hidden",
    textOverflow: "ellipsis",
  },
  docMeta: {
    marginTop: 5,
    display: "flex",
    justifyContent: "space-between",
    fontSize: 12,
    color: "#64748b",
  },
  statusTag: {
    backgroundColor: "#dcfce7",
    color: "#166534",
    padding: "2px 8px",
    borderRadius: 999,
    fontSize: 11,
    fontWeight: 600,
  },
  tabBar: {
    display: "flex",
    gap: 10,
    alignItems: "center",
    borderBottom: "1px solid #e2e8f0",
    paddingBottom: 12,
    marginBottom: 14,
    flexWrap: "wrap",
  },
  tab: {
    backgroundColor: "#f1f5f9",
    color: "#475569",
    border: "none",
    borderRadius: 8,
    padding: "9px 16px",
    fontSize: 13,
    fontWeight: 600,
    cursor: "pointer",
  },
  activeTab: {
    backgroundColor: "#0f172a",
    color: "#ffffff",
    border: "none",
    borderRadius: 8,
    padding: "9px 16px",
    fontSize: 13,
    fontWeight: 600,
    cursor: "pointer",
  },
  liveBadge: {
    marginLeft: "auto",
    display: "flex",
    alignItems: "center",
    gap: 8,
    backgroundColor: "#eff6ff",
    color: "#1d4ed8",
    padding: "6px 12px",
    borderRadius: 8,
    fontSize: 12,
    fontWeight: 600,
  },
  stopBtn: {
    backgroundColor: "#ef4444",
    color: "#fff",
    border: "none",
    borderRadius: 5,
    padding: "3px 8px",
    fontSize: 11,
    fontWeight: 700,
    cursor: "pointer",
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
  chatContainer: { display: "flex", flexDirection: "column", flex: 1 },
  chatHistory: {
    flex: 1,
    maxHeight: 440,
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
  reportContainer: { display: "flex", flexDirection: "column" },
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
};