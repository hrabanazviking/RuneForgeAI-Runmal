"use strict";
/* Runmal web face - character profile page (Workstream S+T,
   2026-12-10). Details from the editor bundle; Chat goes to the
   account's last chat with this character (or opens a fresh one);
   the knowledge library is this character's own RAG store, with
   bulk file adds whose progress and per-file results are shown. */
const $ = (id) => document.getElementById(id);
const CID = document.getElementById("p-data").dataset.characterId;
async function api(path, options) {
  const resp = await fetch(path, options || {});
  if (!resp.ok) { let d = "request failed (" + resp.status + ")"; try { const b = await resp.json(); if (b.error) d = b.error; } catch (e) {} throw new Error(d); }
  const ct = resp.headers.get("content-type") || "";
  return ct.includes("json") ? resp.json() : resp.text();
}
function el(tag, text, cls) { const n = document.createElement(tag); if (text != null) n.textContent = text; if (cls) n.className = cls; return n; }
function jopt(method, body) { return { method: method, headers: { "Content-Type": "application/json" }, body: JSON.stringify(body || {}) }; }
function status(t) { $("p-status").textContent = t || ""; }

async function goChat() {
  const last = await api("/webface/characters/" + CID + "/last-chat");
  if (last.chat_id) { window.location = "/chat#" + last.chat_id; return; }
  const chat = await api("/webface/chats", jopt("POST", { character_id: CID }));
  window.location = "/chat#" + chat.id;
}

async function loadProfile() {
  const bundle = await api("/webface/characters/" + CID + "/editor");
  const f = bundle.fields || {};
  $("p-name").textContent = f.name || CID;
  document.title = (f.name || "Character") + " - Runmal";
  $("p-desc").textContent = f.description || f.personality || "";
  if (bundle.has_avatar) { const img = el("img"); img.className = "thumb"; img.alt = ""; img.src = "/webface/characters/" + CID + "/avatar"; $("p-avatar").appendChild(img); }
}

async function loadLibrary() {
  const data = await api("/webface/characters/" + CID + "/rag/documents");
  const docs = data.documents || [];
  const chunks = docs.reduce((n, d) => n + (d.chunk_count || 0), 0);
  $("rag-summary").textContent = docs.length + " document(s) - " + chunks + " chunk(s)" + (data.embedding_words ? " - " + data.embedding_words : "");
  const list = $("rag-docs"); list.innerHTML = "";
  docs.forEach((d, i) => {
    const li = el("li", (data.lines && data.lines[i]) || (d.title || d.id), "roster-row");
    const del = el("button", "Remove", "btn ghost small"); del.type = "button";
    del.addEventListener("click", async () => {
      await api("/webface/characters/" + CID + "/rag/documents/" + d.id, { method: "DELETE" });
      status("Removed '" + (d.title || d.id) + "' from this library.");
      await loadLibrary();
    });
    li.appendChild(del); list.appendChild(li);
  });
  if (!docs.length) list.appendChild(el("li", "This library is empty.", "muted"));
}

function uploadOne(file) {
  return new Promise((resolve) => {
    const fd = new FormData(); fd.append("files", file, file.name);
    const xhr = new XMLHttpRequest();
    xhr.open("POST", "/webface/characters/" + CID + "/rag/files");
    xhr.upload.addEventListener("progress", (ev) => {
      if (ev.lengthComputable) $("rag-upload-status").textContent = "Uploading " + file.name + " - " + Math.round((ev.loaded / ev.total) * 100) + "%";
    });
    xhr.addEventListener("load", () => {
      try { const body = JSON.parse(xhr.responseText); resolve((body.results || [])[0] || { name: file.name, ok: false, error: "no result" }); }
      catch (e) { resolve({ name: file.name, ok: false, error: "upload failed (" + xhr.status + ")" }); }
    });
    xhr.addEventListener("error", () => resolve({ name: file.name, ok: false, error: "connection dropped" }));
    xhr.send(fd);
  });
}

$("p-chat").addEventListener("click", () => goChat().catch((e) => status("Error: " + e.message)));
$("p-edit").addEventListener("click", () => { window.location = "/characters#edit=" + CID; });
$("rag-upload").addEventListener("click", async () => {
  const files = Array.from($("rag-files").files || []);
  if (!files.length) { $("rag-upload-status").textContent = "Pick at least one file first."; return; }
  const lines = [];
  for (const f of files) {
    const r = await uploadOne(f);
    lines.push(r.ok ? ("Added " + r.name + " (" + r.kind + ", " + (r.chunk_count != null ? r.chunk_count : "?") + " chunk(s))") : ("FAILED " + r.name + ": " + r.error));
    $("rag-upload-status").textContent = lines.join("\n");
  }
  await loadLibrary();
});
$("rag-ingest").addEventListener("click", async () => {
  try {
    const out = await api("/webface/characters/" + CID + "/rag/documents", jopt("POST", { title: $("rag-title").value, text: $("rag-text").value, pinned: $("rag-pinned").checked }));
    $("rag-ingest-status").textContent = out.words || "Ingested.";
    await loadLibrary();
  } catch (e) { $("rag-ingest-status").textContent = "Error: " + e.message; }
});
$("rag-search").addEventListener("click", async () => {
  try {
    const out = await api("/webface/characters/" + CID + "/rag/search?q=" + encodeURIComponent($("rag-q").value));
    const list = $("rag-hits"); list.innerHTML = "";
    (out.lines || []).forEach((line) => list.appendChild(el("li", line)));
    $("rag-search-status").textContent = out.degraded_words || ((out.lines || []).length + " hit(s)");
  } catch (e) { $("rag-search-status").textContent = "Error: " + e.message; }
});
(async () => { try { await loadProfile(); await loadLibrary(); } catch (e) { status("Error: " + e.message); } })();
