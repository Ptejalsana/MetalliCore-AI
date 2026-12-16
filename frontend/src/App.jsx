import { useEffect, useRef, useState } from "react";

const API_BASE = "http://127.0.0.1:8000";
const SESSIONS_STORAGE_KEY = "metallicore_chat_sessions_v1";
const THEME_STORAGE_KEY = "metallicore_theme_v1";
const INDEX_META_STORAGE_KEY = "metallicore_doc_index_meta_v1";

function loadIndexMeta() {
  try {
    const raw = localStorage.getItem(INDEX_META_STORAGE_KEY);
    return raw ? JSON.parse(raw) : {};
  } catch {
    return {};
  }
}

function formatShortTime(ts) {
  if (!ts) return "";
  try {
    return new Date(ts).toLocaleTimeString([], { hour: "2-digit", minute: "2-digit" });
  } catch {
    return "";
  }
}

function resolveDocBadge(doc, reindexingId, docIndexMeta) {
  const idKey = String(doc.id);
  if (String(reindexingId) === idKey) {
    return { cls: "indexing", label: "Re-indexing...", spin: true, time: "" };
  }
  const meta = docIndexMeta[idKey];
  const lowStatus = String(doc.processing_status || "").toLowerCase();
  if (meta?.state === "error" || lowStatus === "error" || lowStatus === "failed") {
    return { cls: "error", label: "Error", spin: false, time: "" };
  }
  if (meta?.state === "reindexed" || doc.reindexed_at || doc.is_reindexed) {
    const ts = meta?.updatedAt || (doc.reindexed_at ? Date.parse(doc.reindexed_at) : 0);
    return { cls: "reindexed", label: "Re-indexed", spin: false, time: formatShortTime(ts) };
  }
  if (
    meta?.state === "indexed" ||
    ["processed", "indexed", "ready", "completed"].includes(lowStatus)
  ) {
    return { cls: "indexed", label: "Indexed", spin: false, time: "" };
  }
  return { cls: "unindexed", label: "Unindexed", spin: false, time: "" };
}

const STARTER_PROMPTS = [
  {
    label: "Generate Grade Spec Report (e.g., TP348)",
    prompt: "TP348",
    mode: "report",
  },
  {
    label: "Compare Chemical Composition",
    prompt: "Summarize the chemical composition limits stated in this document using a clean table.",
    mode: "chat",
  },
  {
    label: "Extract Mechanical Properties",
    prompt: "Extract all tensile strength, yield strength, elongation, and hardness values from this document.",
    mode: "chat",
  },
  {
    label: "Heat Treatment & Testing Clauses",
    prompt: "Summarize the heat treatment, surface condition, NDT/hydrostatic testing, and certification requirements.",
    mode: "chat",
  },
];

function createSessionId() {
  return `chat_${Date.now()}_${Math.random().toString(36).slice(2, 7)}`;
}

function createEmptySession(docId = "") {
  return {
    id: createSessionId(),
    title: "New Chat",
    docId: docId ? String(docId) : "",
    messages: [],
    updatedAt: Date.now(),
  };
}

function loadSessions() {
  try {
    const raw = localStorage.getItem(SESSIONS_STORAGE_KEY);
    if (!raw) return [createEmptySession()];
    const parsed = JSON.parse(raw);
    if (Array.isArray(parsed) && parsed.length > 0) return parsed;
  } catch {
    // ignore storage errors
  }
  return [createEmptySession()];
}

function dedupeSources(sources = []) {
  const seen = new Set();
  const out = [];
  for (const s of sources) {
    if (!s) continue;
    const key = `${s.document_id ?? s.file_name ?? "doc"}::${s.page_number ?? "?"}`;
    if (seen.has(key)) continue;
    seen.add(key);
    out.push(s);
  }
  return out;
}

function stripRawHtmlTags(val) {
  return String(val ?? "").replace(/<[^>]+>/g, "").trim();
}

function indexToAlphaMarker(idx) {
  let out = "";
  let n = idx;
  while (true) {
    out = String.fromCharCode(97 + (n % 26)) + out;
    n = Math.floor(n / 26) - 1;
    if (n < 0) break;
  }
  return out;
}

function createFootnoteTracker() {
  const keyToMarker = new Map();
  const entries = [];

  const getPages = (item) => {
    if (!item) return [];
    const set = new Set();
    if (Array.isArray(item.source_pages)) {
      for (const p of item.source_pages) {
        const n = Number(p);
        if (Number.isInteger(n) && n > 0) set.add(n);
      }
    }
    const sp = Number(item.source_page || 0);
    if (Number.isInteger(sp) && sp > 0) set.add(sp);
    return Array.from(set).sort((a, b) => a - b);
  };

  const register = (pages) => {
    if (!pages || pages.length === 0) return "";
    const key = pages.join(",");
    if (keyToMarker.has(key)) return keyToMarker.get(key);
    const marker = indexToAlphaMarker(entries.length);
    keyToMarker.set(key, marker);
    entries.push({ marker, pages });
    return marker;
  };

  const formatLegend = (markersUsed) => {
    const wanted = new Set(markersUsed.filter(Boolean));
    const items = entries.filter((e) => wanted.has(e.marker));
    if (items.length === 0) return "";
    return items
      .map((e) => `<sup>${e.marker}</sup> PDF ${e.pages.length === 1 ? `Page ${e.pages[0]}` : `Pages ${e.pages.join(", ")}`}`)
      .join("   |   ");
  };

  return { getPages, register, formatLegend };
}

function reportToMarkdown(fileName, rep) {
  if (!rep) return "";
  const tracker = createFootnoteTracker();
  const lines = [];
  const rawTitle = stripRawHtmlTags(rep.material_code || fileName).replace(/\b(\d{2,4}[a-z]?)(?:\s+\1)+\b/gi, "$1");
  lines.push(`### ${rawTitle}`);

  const scopePages = tracker.getPages({ source_pages: rep.scope_source_pages || rep.source_pages || [] });
  if (scopePages.length === 0 && Array.isArray(rep.pages_analyzed) && rep.pages_analyzed.includes(1)) {
    scopePages.push(1);
  }
  const scopeMarker = rep.scope_description ? tracker.register(scopePages) : "";
  if (rep.scope_description) {
    lines.push("", `${stripRawHtmlTags(rep.scope_description)}${scopeMarker ? ` <sup>${scopeMarker}</sup>` : ""}`);
    const scopeLegend = tracker.formatLegend([scopeMarker]);
    if (scopeLegend) lines.push(scopeLegend);
  }

  const chem = rep.chemical_composition || [];
  if (chem.length > 0) {
    const chemMarkers = [];
    lines.push("", "#### Chemical Composition", "| Element | Min (%) | Max (%) | Page |", "|---|---|---|---|");
    for (const c of chem) {
      const mn = stripRawHtmlTags(c.min_val || "—") || "—";
      const mx = stripRawHtmlTags(c.max_val || "—") || "—";
      const hasVal = !["", "-", "—", "–"].includes(mn) || !["", "-", "—", "–"].includes(mx);
      const pages = hasVal ? tracker.getPages(c) : [];
      const mk = pages.length > 0 ? tracker.register(pages) : "";
      if (mk) chemMarkers.push(mk);
      const sup = mk ? ` <sup>${mk}</sup>` : "";
      const mnCell = mn !== "—" && mx === "—" ? `${mn}${sup}` : mn;
      const mxCell = mx !== "—" ? `${mx}${sup}` : mx;
      const pgLabel = pages.length > 0 ? pages.join(", ") : "—";
      lines.push(`| ${stripRawHtmlTags(c.element)} | ${mnCell} | ${mxCell} | ${pgLabel} |`);
    }
    const chemLegend = tracker.formatLegend(chemMarkers);
    if (chemLegend) lines.push("", chemLegend);
  }

  const mech = rep.mechanical_properties || [];
  if (mech.length > 0) {
    const mechMarkers = [];
    lines.push("", "#### Mechanical Properties", "| Property | Min | Max | Page |", "|---|---|---|---|");
    for (const m of mech) {
      const unit = m.unit ? ` ${stripRawHtmlTags(m.unit)}` : "";
      const pages = tracker.getPages(m);
      const mk = pages.length > 0 ? tracker.register(pages) : "";
      if (mk) mechMarkers.push(mk);
      const sup = mk ? ` <sup>${mk}</sup>` : "";
      const mn = stripRawHtmlTags(m.min_val || "—") || "—";
      const mx = stripRawHtmlTags(m.max_val || "—") || "—";
      const pgLabel = pages.length > 0 ? pages.join(", ") : "—";
      lines.push(
        `| ${stripRawHtmlTags(m.property_name)}${sup} | ${mn !== "—" ? `${mn}${unit}` : "—"} | ${mx !== "—" ? `${mx}${unit}` : "—"} | ${pgLabel} |`
      );
    }
    const mechLegend = tracker.formatLegend(mechMarkers);
    if (mechLegend) lines.push("", mechLegend);
  }

  const met = (rep.metallurgical_properties || []).filter(
    (mp) => mp.requirement && !mp.requirement.toLowerCase().startsWith("not specified")
  );
  if (met.length > 0) {
    const metMarkers = [];
    lines.push("", "#### Metallurgical Properties", "| Clause | Parameter | Requirement | Page |", "|---|---|---|---|");
    for (const mp of met) {
      const pages = tracker.getPages(mp);
      const mk = pages.length > 0 ? tracker.register(pages) : "";
      if (mk) metMarkers.push(mk);
      const sup = mk ? ` <sup>${mk}</sup>` : "";
      const pgLabel = pages.length > 0 ? pages.join(", ") : "—";
      lines.push(
        `| \`${stripRawHtmlTags(mp.clause)}\` | **${stripRawHtmlTags(mp.parameter)}** | ${stripRawHtmlTags(mp.requirement)}${sup} | ${pgLabel} |`
      );
    }
    const metLegend = tracker.formatLegend(metMarkers);
    if (metLegend) lines.push("", metLegend);
  }

  const eq = (rep.equivalent_specifications || []).filter(
    (e) => !String(e.verification_status || "").toLowerCase().includes("web")
  );
  if (eq.length > 0) {
    const eqMarkers = [];
    lines.push("", "#### Equivalent Specifications", "| Country | Standard Body | Equivalent Grade | Page |", "|---|---|---|---|");
    for (const e of eq) {
      const pages = tracker.getPages(e);
      const mk = pages.length > 0 ? tracker.register(pages) : "";
      if (mk) eqMarkers.push(mk);
      const sup = mk ? ` <sup>${mk}</sup>` : "";
      const pgLabel = pages.length > 0 ? pages.join(", ") : "—";
      lines.push(
        `| ${stripRawHtmlTags(e.country)} | ${stripRawHtmlTags(e.standard_body)} | \`${stripRawHtmlTags(e.grade || e.equivalent_grade)}\`${sup} | ${pgLabel} |`
      );
    }
    const eqLegend = tracker.formatLegend(eqMarkers);
    if (eqLegend) lines.push("", eqLegend);
  }

  return lines.join("\n");
}

function renderInline(text) {
  const parts = String(text).split(/(\*\*[^*]+\*\*|`[^`]+`|<sup>[^<]+<\/sup>)/g);
  return parts.map((part, i) => {
    if (part.startsWith("**") && part.endsWith("**")) {
      return <strong key={i}>{part.slice(2, -2)}</strong>;
    }
    if (part.startsWith("`") && part.endsWith("`")) {
      return (
        <code key={i} className="mc-inline-code">
          {part.slice(1, -1)}
        </code>
      );
    }
    if (part.startsWith("<sup>") && part.endsWith("</sup>")) {
      return (
        <sup key={i} className="mc-sup">
          {part.slice(5, -6)}
        </sup>
      );
    }
    return part;
  });
}

function FormattedMarkdown({ text }) {
  if (!text) return null;
  const lines = text.split("\n");
  const elements = [];
  let tableRows = [];

  const flushTable = (keyPrefix) => {
    if (tableRows.length === 0) return;
    const header = tableRows[0];
    const body = tableRows.filter((row, idx) => {
      if (idx === 0) return false;
      return !row.every((c) => /^:?-+:?$/.test(c.trim()));
    });
    elements.push(
      <div key={`${keyPrefix}-tbl`} className="mc-table-wrap">
        <table className="mc-table">
          <thead>
            <tr>
              {header.map((cell, i) => (
                <th key={i}>{renderInline(cell)}</th>
              ))}
            </tr>
          </thead>
          <tbody>
            {body.map((row, rIdx) => (
              <tr key={rIdx}>
                {row.map((cell, cIdx) => (
                  <td key={cIdx}>{renderInline(cell)}</td>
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
    }
    flushTable(idx);

    if (trimmed.startsWith("#### ")) {
      elements.push(<h4 key={idx}>{renderInline(trimmed.slice(5))}</h4>);
    } else if (trimmed.startsWith("### ")) {
      elements.push(<h4 key={idx}>{renderInline(trimmed.slice(4))}</h4>);
    } else if (trimmed.startsWith("## ")) {
      elements.push(<h3 key={idx}>{renderInline(trimmed.slice(3))}</h3>);
    } else if (trimmed.startsWith("* ") || trimmed.startsWith("- ")) {
      elements.push(
        <div key={idx} className="mc-md-bullet">
          • {renderInline(trimmed.slice(2))}
        </div>
      );
    } else if (trimmed === "") {
      elements.push(<div key={idx} style={{ height: 6 }} />);
    } else {
      elements.push(<p key={idx}>{renderInline(line)}</p>);
    }
  });

  flushTable("end");
  return <div className="mc-md">{elements}</div>;
}

export default function App() {
  const [theme, setTheme] = useState(() => {
    try {
      return localStorage.getItem(THEME_STORAGE_KEY) || "light";
    } catch {
      return "light";
    }
  });
  const [sidebarOpen, setSidebarOpen] = useState(() => window.innerWidth > 768);
  const [documents, setDocuments] = useState([]);
  const [selectedDocId, setSelectedDocId] = useState("");
  const [searchAllDocs, setSearchAllDocs] = useState(false);
  const [sessions, setSessions] = useState(loadSessions);
  const [activeSessionId, setActiveSessionId] = useState(() => loadSessions()[0].id);

  const [status, setStatus] = useState({
    backend: false,
    ollama: false,
    db: false,
    model: "llama3.2",
  });
  const [input, setInput] = useState("");
  const [mode, setMode] = useState("chat");
  const [includeWebEnrichment, setIncludeWebEnrichment] = useState(true);
  const [uploading, setUploading] = useState(false);
  const [reindexingId, setReindexingId] = useState(null);
  const [docIndexMeta, setDocIndexMeta] = useState(loadIndexMeta);
  const [loading, setLoading] = useState(false);
  const [downloadingKey, setDownloadingKey] = useState(null);
  const [expandedSource, setExpandedSource] = useState(null);
  const [toast, setToast] = useState(null);

  const abortRef = useRef(null);
  const fileInputRef = useRef(null);
  const textareaRef = useRef(null);
  const threadEndRef = useRef(null);

  const activeSession =
    sessions.find((s) => s.id === activeSessionId) || sessions[0] || createEmptySession(selectedDocId);
  const selectedDoc = documents.find((d) => String(d.id) === String(selectedDocId)) || null;

  useEffect(() => {
    document.documentElement.setAttribute("data-theme", theme);
    try {
      localStorage.setItem(THEME_STORAGE_KEY, theme);
    } catch {
      // ignore
    }
  }, [theme]);

  useEffect(() => {
    try {
      localStorage.setItem(SESSIONS_STORAGE_KEY, JSON.stringify(sessions));
    } catch {
      // ignore
    }
  }, [sessions]);

  useEffect(() => {
    try {
      localStorage.setItem(INDEX_META_STORAGE_KEY, JSON.stringify(docIndexMeta));
    } catch {
      // ignore
    }
  }, [docIndexMeta]);

  useEffect(() => {
    if (textareaRef.current) {
      textareaRef.current.style.height = "auto";
      textareaRef.current.style.height = `${Math.min(textareaRef.current.scrollHeight, 180)}px`;
    }
  }, [input]);

  useEffect(() => {
    threadEndRef.current?.scrollIntoView({ behavior: "smooth" });
  }, [activeSession?.messages?.length, loading]);

  const showToast = (type, text) => {
    setToast({ type, text });
    setTimeout(() => setToast(null), 4000);
  };

  const fetchDocuments = async (preferredDocId = "") => {
    try {
      const docsRes = await fetch(`${API_BASE}/documents`);
      if (!docsRes.ok) throw new Error(`HTTP ${docsRes.status}`);
      const payload = await docsRes.json();
      const rawList = Array.isArray(payload)
        ? payload
        : payload?.documents || payload?.items || [];
      const normalized = rawList
        .filter((d) => d && (d.id ?? d.document_id) !== undefined)
        .map((doc) => ({
          ...doc,
          id: doc.id ?? doc.document_id,
          file_name: doc.file_name || doc.filename || doc.name || doc.title || "Untitled.pdf",
          page_count: doc.page_count ?? doc.pages ?? doc.chunk_count ?? 0,
          processing_status: doc.processing_status || doc.status || "processed",
        }));
      setDocuments(normalized);
      setSelectedDocId((prev) => {
        if (preferredDocId && normalized.some((d) => String(d.id) === String(preferredDocId))) {
          return String(preferredDocId);
        }
        if (prev && normalized.some((d) => String(d.id) === String(prev))) {
          return prev;
        }
        return normalized.length > 0 ? String(normalized[0].id) : "";
      });
    } catch {
      // keep existing state if offline
    }
  };

  const fetchStatusAndDocs = async (preferredDocId = "") => {
    fetchDocuments(preferredDocId);
    try {
      const rootRes = await fetch(`${API_BASE}/`);
      const root = await rootRes.json();
      setStatus({
        backend: true,
        ollama: Boolean(root.ollama_running),
        db: root.database_connected !== false,
        model: root.llm_model || root.active_model || "llama3.2",
      });
    } catch {
      setStatus((prev) => ({ ...prev, backend: false, db: false, ollama: false }));
    }
  };

  useEffect(() => {
    fetchStatusAndDocs();
  }, []);

  const updateSession = (sessionId, updater) => {
    setSessions((prev) =>
      prev.map((s) => (s.id === sessionId ? { ...updater(s), updatedAt: Date.now() } : s))
    );
  };

  const handleNewChat = () => {
    const fresh = createEmptySession(selectedDocId);
    setSessions((prev) => [fresh, ...prev]);
    setActiveSessionId(fresh.id);
    setExpandedSource(null);
    setInput("");
    if (window.innerWidth <= 768) setSidebarOpen(false);
  };

  const handleDeleteSession = (e, sessionId) => {
    e.stopPropagation();
    setSessions((prev) => {
      const next = prev.filter((s) => s.id !== sessionId);
      if (next.length === 0) {
        const fresh = createEmptySession(selectedDocId);
        setActiveSessionId(fresh.id);
        return [fresh];
      }
      if (activeSessionId === sessionId) {
        setActiveSessionId(next[0].id);
      }
      return next;
    });
  };

  const handleUploadFile = async (fileObj) => {
    if (!fileObj || uploading) return;
    setUploading(true);
    const formData = new FormData();
    formData.append("file", fileObj);
    try {
      const res = await fetch(`${API_BASE}/upload-pdf`, { method: "POST", body: formData });
      const data = await res.json();
      if (!res.ok) throw new Error(data.detail || "Upload failed");
      showToast("success", `Indexed ${data.file_name || data.filename || fileObj.name}`);
      const uploadedId = data.document_id ?? data.id ?? "";
      if (uploadedId) {
        setDocIndexMeta((prev) => ({
          ...prev,
          [String(uploadedId)]: { state: "indexed", updatedAt: Date.now() },
        }));
      }
      await fetchDocuments(uploadedId);
    } catch (err) {
      showToast("error", `Upload Error: ${err.message}`);
    } finally {
      setUploading(false);
      if (fileInputRef.current) fileInputRef.current.value = "";
    }
  };

  const handleReindex = async (e, docId) => {
    e.stopPropagation();
    if (!docId || reindexingId) return;
    setReindexingId(docId);
    try {
      const res = await fetch(`${API_BASE}/documents/${docId}/reindex`, { method: "POST" });
      const data = await res.json().catch(() => ({}));
      if (!res.ok) throw new Error(data.detail || `Server error (${res.status})`);
      showToast("success", "Re-indexed document successfully.");
      setDocIndexMeta((prev) => ({
        ...prev,
        [String(docId)]: { state: "reindexed", updatedAt: Date.now() },
      }));
      await fetchDocuments(docId);
    } catch (err) {
      setDocIndexMeta((prev) => ({
        ...prev,
        [String(docId)]: { state: "error", updatedAt: Date.now() },
      }));
      showToast("error", `Re-index Error: ${err.message}`);
    } finally {
      setReindexingId(null);
    }
  };

  const stopGeneration = () => {
    if (abortRef.current) {
      abortRef.current.abort();
      abortRef.current = null;
    }
    setLoading(false);
  };

  const handleGenerateReport = async (topicText) => {
    if (!selectedDocId) {
      showToast("error", "Please select or upload a PDF first.");
      return;
    }
    const cleanTopic = (topicText || "").trim();
    const sid = activeSession.id;
    const userText = cleanTopic
      ? `Generate Grade Spec Report for ${cleanTopic}`
      : `Generate full Specification Report`;
    const newTitle = activeSession.messages.length === 0 ? userText.slice(0, 42) : activeSession.title;

    updateSession(sid, (s) => ({
      ...s,
      title: newTitle,
      docId: String(selectedDocId),
      messages: [
        ...s.messages,
        { role: "user", content: userText },
        {
          role: "assistant",
          content: "",
          sources: [],
          docId: Number(selectedDocId),
          topic: cleanTopic,
          reportData: null,
          isReport: true,
        },
      ],
    }));
    setInput("");
    setLoading(true);

    try {
      const res = await fetch(`${API_BASE}/documents/${selectedDocId}/report`, {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          topic: cleanTopic,
          include_web_enrichment: includeWebEnrichment,
        }),
      });
      const data = await res.json().catch(() => ({}));
      if (!res.ok) throw new Error(data.detail || `Server error (${res.status})`);

      const rep = data.report;
      const md = reportToMarkdown(data.file_name, rep);
      const srcList = dedupeSources(data.sources || []);
      updateSession(sid, (s) => {
        const msgs = [...s.messages];
        msgs[msgs.length - 1] = {
          ...msgs[msgs.length - 1],
          content: md,
          sources: srcList,
          reportData: rep,
          fileName: data.file_name,
        };
        return { ...s, messages: msgs };
      });
    } catch (err) {
      updateSession(sid, (s) => {
        const msgs = [...s.messages];
        msgs[msgs.length - 1] = {
          ...msgs[msgs.length - 1],
          content: `**Report Error:** ${err.message}`,
        };
        return { ...s, messages: msgs };
      });
      showToast("error", `Report Error: ${err.message}`);
    } finally {
      setLoading(false);
    }
  };

  const handleStreamChat = async (questionText) => {
    const cleanQ = (questionText || "").trim();
    if (!cleanQ || loading) return;
    const isAllMode = searchAllDocs && mode === "chat";
    if (!isAllMode && !selectedDocId && documents.length === 0) {
      showToast("error", "Please upload a PDF first.");
      return;
    }

    const sid = activeSession.id;
    const history = activeSession.messages
      .slice(-4)
      .map((m) => ({ role: m.role, content: m.content }));
    const newTitle = activeSession.messages.length === 0 ? cleanQ.slice(0, 42) : activeSession.title;

    updateSession(sid, (s) => ({
      ...s,
      title: newTitle,
      docId: String(selectedDocId || ""),
      searchAll: isAllMode,
      messages: [
        ...s.messages,
        { role: "user", content: cleanQ },
        {
          role: "assistant",
          content: "",
          sources: [],
          docId: selectedDocId ? Number(selectedDocId) : null,
          isSearchAll: isAllMode,
          topic: cleanQ,
        },
      ],
    }));
    setInput("");
    setLoading(true);

    const controller = new AbortController();
    abortRef.current = controller;

    try {
      const res = await fetch(`${API_BASE}/chat-stream`, {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        signal: controller.signal,
        body: JSON.stringify({
          document_id: isAllMode ? null : (selectedDocId ? Number(selectedDocId) : null),
          search_all_documents: isAllMode,
          question: cleanQ,
          mode: "chat",
          history,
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
          const ev = JSON.parse(line);
          if (ev.type === "sources") {
            const uniqueSrc = dedupeSources(ev.sources || []);
            updateSession(sid, (s) => {
              const msgs = [...s.messages];
              msgs[msgs.length - 1] = { ...msgs[msgs.length - 1], sources: uniqueSrc };
              return { ...s, messages: msgs };
            });
          } else if (ev.type === "token" && ev.text) {
            updateSession(sid, (s) => {
              const msgs = [...s.messages];
              const last = msgs[msgs.length - 1];
              msgs[msgs.length - 1] = { ...last, content: (last.content || "") + ev.text };
              return { ...s, messages: msgs };
            });
          } else if (ev.type === "error") {
            throw new Error(ev.text || "Streaming error");
          }
        }
      }
    } catch (err) {
      if (err.name !== "AbortError") {
        updateSession(sid, (s) => {
          const msgs = [...s.messages];
          const last = msgs[msgs.length - 1];
          msgs[msgs.length - 1] = {
            ...last,
            content: last.content ? `${last.content}\n\n**Error:** ${err.message}` : `**Error:** ${err.message}`,
          };
          return { ...s, messages: msgs };
        });
        showToast("error", `Chat Error: ${err.message}`);
      }
    } finally {
      abortRef.current = null;
      setLoading(false);
    }
  };

  const handleDownloadDocxForMessage = async (msg, msgKey) => {
    const docId = msg.docId || selectedDocId;
    if (!docId || downloadingKey) return;
    setDownloadingKey(msgKey);
    try {
      let repData = msg.reportData;
      if (!repData) {
        const repRes = await fetch(`${API_BASE}/documents/${docId}/report`, {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({
            topic: msg.topic || "",
            include_web_enrichment: includeWebEnrichment,
          }),
        });
        const repJson = await repRes.json().catch(() => ({}));
        if (!repRes.ok) throw new Error(repJson.detail || `Report error (${repRes.status})`);
        repData = repJson.report;
      }

      const res = await fetch(`${API_BASE}/documents/${docId}/report/docx`, {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ report_data: repData }),
      });
      if (!res.ok) {
        const err = await res.json().catch(() => ({}));
        throw new Error(err.detail || `DOCX export failed (${res.status})`);
      }

      const blob = await res.blob();
      const url = URL.createObjectURL(blob);
      const a = document.createElement("a");
      a.href = url;
      const safeName = (msg.fileName || selectedDoc?.file_name || "Specification").replace(/\.pdf$/i, "");
      a.download = `${safeName.replace(/[^A-Za-z0-9_-]+/g, "_")}_Spec_Report.docx`;
      a.click();
      URL.revokeObjectURL(url);
      showToast("success", "Downloaded .DOCX Spec Report.");
    } catch (err) {
      showToast("error", `DOCX Error: ${err.message}`);
    } finally {
      setDownloadingKey(null);
    }
  };

  const handleSubmit = (e) => {
    if (e) e.preventDefault();
    if (loading) return;
    if (mode === "report") {
      handleGenerateReport(input);
    } else {
      handleStreamChat(input);
    }
  };

  const handleStarterClick = (item) => {
    if (item.mode === "report") {
      setMode("report");
      handleGenerateReport(item.prompt);
    } else {
      setMode("chat");
      handleStreamChat(item.prompt);
    }
  };

  return (
    <div className="mc-shell">
      <div
        className={`mc-backdrop ${sidebarOpen ? "show" : ""}`}
        onClick={() => setSidebarOpen(false)}
      />

      {/* Left Collapsible Sidebar (260px) */}
      <aside className={`mc-sidebar ${sidebarOpen ? "" : "collapsed"}`}>
        <div className="mc-sidebar-top">
          <button type="button" className="mc-new-chat-btn" onClick={handleNewChat}>
            <span>＋</span>
            <span>New Chat</span>
          </button>
          <button
            type="button"
            className="mc-icon-btn"
            onClick={() => setSidebarOpen(false)}
            title="Collapse sidebar"
            aria-label="Collapse sidebar"
          >
            ◧
          </button>
        </div>

        <div className="mc-sidebar-scroll">
          {/* Knowledge Base (PDFs) */}
          <div>
            <div className="mc-section-head">
              <span className="mc-section-label">Knowledge Base (PDFs)</span>
              <button
                type="button"
                className="mc-upload-inline-btn"
                onClick={() => fileInputRef.current?.click()}
                disabled={uploading}
              >
                {uploading ? <span className="mc-spinner" /> : "↑"}
                <span>{uploading ? "Indexing..." : "Upload PDF"}</span>
              </button>
              <input
                ref={fileInputRef}
                type="file"
                accept=".pdf"
                style={{ display: "none" }}
                onChange={(e) => handleUploadFile(e.target.files?.[0])}
              />
            </div>

            {documents.length === 0 ? (
              <div style={{ padding: "6px 8px", fontSize: 12, color: "var(--text-muted)" }}>
                No PDFs uploaded yet.
              </div>
            ) : (
              <div style={{ display: "flex", flexDirection: "column", gap: 3 }}>
                <div
                  className={`mc-doc-row mc-all-pdfs-row ${searchAllDocs ? "active" : ""}`}
                  onClick={() => setSearchAllDocs((v) => !v)}
                  title="Search across all indexed PDFs in Chat Q&A (keeps selected PDF for Grade Spec Reports)"
                  role="button"
                  tabIndex={0}
                  onKeyDown={(e) => {
                    if (e.key === "Enter" || e.key === " ") {
                      e.preventDefault();
                      setSearchAllDocs((v) => !v);
                    }
                  }}
                >
                  <div className="mc-doc-info">
                    <span className="mc-doc-title">All PDFs (Knowledge Base)</span>
                    <span className="mc-doc-sub">
                      <span>{documents.length} PDF{documents.length === 1 ? "" : "s"}</span>
                      <span className={`mc-status-pill ${searchAllDocs ? "reindexed" : "unindexed"}`}>
                        {searchAllDocs ? "Active" : "Chat Scope"}
                      </span>
                    </span>
                  </div>
                </div>
                {documents.map((doc) => {
                  const isActive = !searchAllDocs && String(doc.id) === String(selectedDocId);
                  const isReportTarget = searchAllDocs && String(doc.id) === String(selectedDocId);
                  const badge = resolveDocBadge(doc, reindexingId, docIndexMeta);
                  return (
                    <div
                      key={doc.id}
                      className={`mc-doc-row ${isActive ? "active" : ""}`}
                      onClick={() => {
                        setSelectedDocId(String(doc.id));
                        setSearchAllDocs(false);
                      }}
                      title={
                        isReportTarget
                          ? `${doc.file_name} (selected for Grade Spec Reports)`
                          : doc.file_name
                      }
                    >
                      <div className="mc-doc-info">
                        <span className="mc-doc-title">{doc.file_name}</span>
                        <span className="mc-doc-sub">
                          <span>{doc.page_count} pp.</span>
                          <span className={`mc-status-pill ${badge.cls}`}>
                            {badge.spin && <span className="mc-spinner" style={{ width: 9, height: 9, borderWidth: 1.5 }} />}
                            <span>{badge.label}</span>
                            {badge.time && <span style={{ opacity: 0.78 }}>· {badge.time}</span>}
                          </span>
                        </span>
                      </div>
                      <button
                        type="button"
                        className="mc-mini-icon-btn"
                        title="Re-index PDF"
                        onClick={(e) => handleReindex(e, doc.id)}
                        disabled={reindexingId === doc.id}
                      >
                        {reindexingId === doc.id ? <span className="mc-spinner" /> : "↻"}
                      </button>
                    </div>
                  );
                })}
              </div>
            )}
          </div>

          {/* Chat History */}
          <div>
            <div className="mc-section-head">
              <span className="mc-section-label">Chat History</span>
            </div>
            <div style={{ display: "flex", flexDirection: "column", gap: 2 }}>
              {sessions.map((s) => (
                <div
                  key={s.id}
                  className={`mc-chat-row ${s.id === activeSession.id ? "active" : ""}`}
                  onClick={() => {
                    setActiveSessionId(s.id);
                    if (s.docId) setSelectedDocId(s.docId);
                    setSearchAllDocs(Boolean(s.searchAll));
                    setExpandedSource(null);
                    if (window.innerWidth <= 768) setSidebarOpen(false);
                  }}
                >
                  <span className="mc-chat-row-title">{s.title || "New Chat"}</span>
                  <button
                    type="button"
                    className="mc-mini-icon-btn"
                    title="Delete chat"
                    onClick={(e) => handleDeleteSession(e, s.id)}
                  >
                    ✕
                  </button>
                </div>
              ))}
            </div>
          </div>
        </div>

        <div className="mc-sidebar-footer">
          <span style={{ display: "inline-flex", alignItems: "center", gap: 6 }}>
            <span
              className="mc-status-dot"
              style={{ backgroundColor: status.backend && status.db ? "#10b981" : "#ef4444" }}
            />
            {status.backend && status.db ? "DB Connected" : "DB Offline"}
          </span>
          <span style={{ display: "inline-flex", alignItems: "center", gap: 6 }}>
            <span
              className="mc-status-dot"
              style={{ backgroundColor: status.ollama ? "#10b981" : "#f59e0b" }}
            />
            {status.ollama ? status.model : "Ollama Off"}
          </span>
        </div>
      </aside>

      {/* Main Centered Chat Workspace */}
      <main className="mc-main">
        <header className="mc-topbar">
          <div className="mc-topbar-left">
            {!sidebarOpen && (
              <button
                type="button"
                className="mc-icon-btn"
                onClick={() => setSidebarOpen(true)}
                title="Expand sidebar"
                aria-label="Expand sidebar"
              >
                ◧
              </button>
            )}
            <span className="mc-brand">MetalliCore AI</span>
            {searchAllDocs && mode === "chat" ? (
              <span className="mc-doc-pill mc-doc-pill-all" title={`Searching all ${documents.length} indexed PDFs`}>
                <span className="mc-status-dot" style={{ backgroundColor: "var(--accent)" }} />
                <span className="mc-doc-pill-text">All PDFs ({documents.length})</span>
              </span>
            ) : (
              selectedDoc && (
                <span className="mc-doc-pill" title={selectedDoc.file_name}>
                  <span className="mc-status-dot" style={{ backgroundColor: "#10b981" }} />
                  <span className="mc-doc-pill-text">{selectedDoc.file_name}</span>
                </span>
              )
            )}
          </div>

          <div className="mc-topbar-right">
            <button
              type="button"
              className="mc-theme-btn"
              onClick={() => setTheme((t) => (t === "light" ? "dark" : "light"))}
              title="Toggle light/dark theme"
            >
              <span>{theme === "light" ? "🌙" : "☀"}</span>
              <span>{theme === "light" ? "Dark" : "Light"}</span>
            </button>
          </div>
        </header>

        {toast && <div className={`mc-toast ${toast.type}`}>{toast.text}</div>}

        {/* Centered Chat Thread */}
        <div className="mc-thread-scroll">
          <div className="mc-thread-inner">
            {activeSession.messages.length === 0 ? (
              <div className="mc-empty">
                <h1 className="mc-empty-title">What specification can I analyze?</h1>
                <p className="mc-empty-sub">
                  {searchAllDocs && mode === "chat" && documents.length > 0
                    ? `Searching across all ${documents.length} indexed PDFs in your Knowledge Base`
                    : selectedDoc
                      ? `Active PDF: ${selectedDoc.file_name} (${selectedDoc.page_count} pages)`
                      : "Upload a metallurgical standard or engineering PDF from the sidebar to begin."}
                </p>
                <div className="mc-starter-grid">
                  {STARTER_PROMPTS.map((item, i) => (
                    <button
                      key={i}
                      type="button"
                      className="mc-starter-chip"
                      onClick={() => handleStarterClick(item)}
                      disabled={loading || (item.mode === "report" ? !selectedDocId : (!selectedDocId && !searchAllDocs))}
                    >
                      {item.label}
                    </button>
                  ))}
                </div>
              </div>
            ) : (
              activeSession.messages.map((m, idx) => {
                if (m.role === "user") {
                  return (
                    <div key={idx} className="mc-msg-user-wrap">
                      <div className="mc-msg-user">{m.content}</div>
                    </div>
                  );
                }

                const msgKey = `${activeSession.id}-${idx}`;
                const uniqueSources = dedupeSources(m.sources || []);
                return (
                  <div key={idx} className="mc-msg-assistant">
                    <div className="mc-assistant-header">
                      <span className="mc-avatar">M</span>
                      <span>MetalliCore Metallurgist</span>
                    </div>

                    {m.content ? (
                      <FormattedMarkdown text={m.content} />
                    ) : (
                      <div style={{ fontSize: 13.5, color: "var(--text-muted)", display: "flex", alignItems: "center", gap: 8 }}>
                        <span className="mc-spinner" />
                        <span>{m.isReport ? "Extracting grounded specification tables..." : "Analyzing retrieved PDF pages..."}</span>
                      </div>
                    )}

                    {m.content && (
                      <div className="mc-action-bar">
                        <button
                          type="button"
                          className="mc-action-btn"
                          onClick={() => {
                            navigator.clipboard.writeText(m.content);
                            showToast("success", "Copied to clipboard.");
                          }}
                        >
                          Copy
                        </button>
                        <button
                          type="button"
                          className="mc-action-btn primary"
                          onClick={() => handleDownloadDocxForMessage(m, msgKey)}
                          disabled={downloadingKey === msgKey || !selectedDocId}
                        >
                          {downloadingKey === msgKey && <span className="mc-spinner" />}
                          <span>Download .DOCX Spec Report</span>
                        </button>
                      </div>
                    )}

                    {uniqueSources.length > 0 && (
                      <div>
                        <div className="mc-cite-row">
                          {uniqueSources.map((s, sIdx) => {
                            const citeKey = `${msgKey}-s${sIdx}`;
                            const isOpen = expandedSource === citeKey;
                            const isMultiDoc =
                              Boolean(m.isSearchAll) ||
                              new Set(uniqueSources.map((src) => src.document_id ?? src.file_name)).size > 1;
                            const citeLabel = isMultiDoc
                              ? `${s.file_name} — Page ${s.page_number}`
                              : `Page ${s.page_number} · ${s.file_name}`;
                            return (
                              <button
                                key={citeKey}
                                type="button"
                                className={`mc-cite-pill ${isOpen ? "active" : ""}`}
                                onClick={() => setExpandedSource(isOpen ? null : citeKey)}
                                title={citeLabel}
                              >
                                {citeLabel}
                              </button>
                            );
                          })}
                        </div>
                        {uniqueSources.map((s, sIdx) => {
                          const citeKey = `${msgKey}-s${sIdx}`;
                          if (expandedSource !== citeKey) return null;
                          return (
                            <div key={`ex-${citeKey}`} className="mc-excerpt-box">
                              <strong style={{ color: "var(--text-primary)" }}>
                                {s.file_name} — Page {s.page_number}
                              </strong>
                              <div style={{ marginTop: 6 }}>{s.content}</div>
                            </div>
                          );
                        })}
                      </div>
                    )}
                  </div>
                );
              })
            )}
            <div ref={threadEndRef} />
          </div>
        </div>

        {/* Sticky Bottom Composer */}
        <div className="mc-composer-wrap">
          <form className="mc-composer" onSubmit={handleSubmit}>
            <textarea
              ref={textareaRef}
              className="mc-textarea"
              rows={1}
              value={input}
              onChange={(e) => setInput(e.target.value)}
              onKeyDown={(e) => {
                if (e.key === "Enter" && !e.shiftKey) {
                  e.preventDefault();
                  handleSubmit();
                }
              }}
              placeholder={
                mode === "report"
                  ? "Enter target grade (e.g., TP348, TP304, A36) or leave blank for full spec report..."
                  : searchAllDocs
                    ? `Ask across all ${documents.length} indexed PDFs...`
                    : "Ask anything about your indexed metallurgical PDF..."
              }
            />
            <div className="mc-composer-bar">
              <div className="mc-composer-left">
                <div className="mc-mode-seg" role="tablist" aria-label="Mode selector">
                  <button
                    type="button"
                    className={`mc-mode-btn ${mode === "chat" ? "active" : ""}`}
                    onClick={() => setMode("chat")}
                  >
                    Chat Q&amp;A
                  </button>
                  <button
                    type="button"
                    className={`mc-mode-btn ${mode === "report" ? "active" : ""}`}
                    onClick={() => setMode("report")}
                  >
                    Grade Spec Report
                  </button>
                </div>
                {mode === "chat" && searchAllDocs && (
                  <button
                    type="button"
                    className="mc-scope-pill"
                    onClick={() => setSearchAllDocs(false)}
                    title="Searching all PDFs — click to switch back to selected PDF"
                  >
                    <span>All PDFs</span>
                    <span className="mc-scope-pill-x" aria-hidden="true">×</span>
                  </button>
                )}
                {mode === "report" && (
                  <label className="mc-web-toggle">
                    <input
                      type="checkbox"
                      checked={includeWebEnrichment}
                      onChange={(e) => setIncludeWebEnrichment(e.target.checked)}
                    />
                    <span>Web equivalents</span>
                  </label>
                )}
              </div>

              {loading && mode === "chat" ? (
                <button type="button" className="mc-send-btn stop" onClick={stopGeneration}>
                  Stop
                </button>
              ) : (
                <button
                  type="submit"
                  className="mc-send-btn"
                  disabled={
                    loading ||
                    (mode === "chat" && !input.trim()) ||
                    (mode === "report" ? !selectedDocId : (!selectedDocId && !(searchAllDocs && documents.length > 0)))
                  }
                >
                  {loading ? <span className="mc-spinner" /> : mode === "report" ? "Generate" : "Send"}
                </button>
              )}
            </div>
          </form>
        </div>
      </main>
    </div>
  );
}
