"use strict";
/* Runmal web face - Memory tab (W-06). Read-only by the
   engine's own shape: list/search/filter + full detail with
   sources and provenance. There are deliberately no create,
   edit or delete controls - no engine road serves them. */
const $ = (id) => document.getElementById(id);
const state = { memories: [] };
async function api(path, options) {
  const resp = await fetch(path, options || {});
  if (!resp.ok) { let d = "request failed (" + resp.status + ")"; try { const b = await resp.json(); if (b.error) d = b.error; } catch (e) {} throw new Error(d); }
  return resp.json();
}
function el(tag, text, cls) { const n = document.createElement(tag); if (text != null) n.textContent = text; if (cls) n.className = cls; return n; }

function fillFilters(view) {
  for (const [id, values] of [["m-state", view.states], ["m-kind", view.kinds]]) {
    const sel = $(id);
    if (sel.options.length > 1) continue;
    for (const v of values || []) { const o = el("option", v); o.value = v; sel.appendChild(o); }
  }
}
async function load() {
  const q = new URLSearchParams();
  if ($("m-search").value) q.set("q", $("m-search").value);
  if ($("m-state").value) q.set("state", $("m-state").value);
  if ($("m-kind").value) q.set("kind", $("m-kind").value);
  const view = await api("/webface/memories?" + q.toString());
  fillFilters(view);
  $("m-embed-note").textContent = view.embedding_note + " " + view.note;
  state.memories = view.memories;
  $("m-count").textContent = view.total + " memor" + (view.total === 1 ? "y" : "ies");
  const list = $("m-list"); list.innerHTML = "";
  view.memories.forEach((m, i) => {
    const li = el("li");
    const b = el("button", view.lines[i], "btn ghost small"); b.type = "button";
    b.addEventListener("click", () => showDetail(m.id));
    li.appendChild(b); list.appendChild(li);
  });
  if (!view.memories.length) $("m-status").textContent = "No memories match.";
}
async function showDetail(id) {
  const view = await api("/webface/memories/" + id);
  const box = $("m-detail"); box.hidden = false; box.innerHTML = "";
  box.appendChild(el("h2", "Memory"));
  const pre = el("pre", view.words); pre.className = "words"; box.appendChild(pre);
  const m = view.memory;
  const row = el("div"); row.className = "row";
  if (m.chat_id) { const a = el("a", "Open the chat this memory came from"); a.href = "/chat"; row.appendChild(a); }
  if (m.character_id) { const a = el("a", "See the character in Characters"); a.href = "/characters"; row.appendChild(a); }
  box.appendChild(row);
  box.scrollIntoView({ block: "nearest" });
}
$("m-go").addEventListener("click", () => load().catch((e) => { $("m-status").textContent = e.message; }));
$("m-search").addEventListener("keydown", (ev) => { if (ev.key === "Enter") load().catch((e) => { $("m-status").textContent = e.message; }); });
load().catch((e) => { $("m-status").textContent = e.message; });

/* ---- RAG panel (RAG-04): the character's own RAG store.
   Documents are written and deleted HERE, by explicit act;
   the extracted memories above stay read-only. Deletes ask
   first (the house confirm discipline). */
const rag = { character: "" };
function ragCharacter() { return $("rag-character").value || ""; }
async function ragLoadCharacters() {
  const chars = await api("/webface/characters");
  const sel = $("rag-character"); sel.innerHTML = "";
  (chars || []).forEach((c) => { const o = el("option", c.name || c.id); o.value = c.id; sel.appendChild(o); });
  if (sel.options.length) { sel.selectedIndex = 0; await ragLoadDocs(); }
  else { $("rag-doc-status").textContent = "No characters yet - make one in Characters first."; }
}
async function ragLoadDocs() {
  const cid = ragCharacter();
  if (!cid) return;
  const view = await api("/webface/characters/" + cid + "/rag/documents");
  $("rag-provider").textContent = (view.embedding_words || "") + " Vector B: local / hash-ngram-1 (in-tree, always on). FTS: on.";
  const list = $("rag-docs"); list.innerHTML = "";
  view.documents.forEach((d, i) => {
    const li = el("li");
    li.appendChild(el("span", view.lines[i]));
    const del = el("button", "Delete", "btn small ghost"); del.type = "button";
    del.addEventListener("click", () => ragDelete(d.id, view.lines[i]));
    li.appendChild(del); list.appendChild(li);
  });
  $("rag-doc-status").textContent = view.total + " document(s) in this character's RAG store.";
}
async function ragDelete(id, line) {
  if (!window.confirm("Delete this document from the character's RAG store? Its chunks and vectors in every space go with it: " + line)) return;
  const view = await api("/webface/characters/" + ragCharacter() + "/rag/documents/" + id, { method: "DELETE" });
  $("rag-doc-status").textContent = view.words;
  await ragLoadDocs();
}
async function ragIngest() {
  const cid = ragCharacter();
  if (!cid) { $("rag-ingest-status").textContent = "Pick a character first."; return; }
  const view = await api("/webface/characters/" + cid + "/rag/documents", {
    method: "POST", headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ title: $("rag-title").value, text: $("rag-text").value, pinned: $("rag-pinned").checked })});
  $("rag-ingest-status").textContent = view.words;
  $("rag-text").value = ""; $("rag-title").value = ""; $("rag-pinned").checked = false;
  await ragLoadDocs();
}
async function ragSearch() {
  const cid = ragCharacter();
  if (!cid) { $("rag-status").textContent = "Pick a character first."; return; }
  const q = new URLSearchParams(); q.set("q", $("rag-q").value);
  const view = await api("/webface/characters/" + cid + "/rag/search?" + q.toString());
  $("rag-degraded").textContent = view.degraded_words || "";
  const list = $("rag-results"); list.innerHTML = "";
  view.hits.forEach((h, i) => { const li = el("li", view.lines[i]); list.appendChild(li); });
  $("rag-status").textContent = view.hits.length + " hit(s).";
}
$("rag-character").addEventListener("change", () => ragLoadDocs().catch((e) => { $("rag-doc-status").textContent = e.message; }));
$("rag-ingest").addEventListener("click", () => ragIngest().catch((e) => { $("rag-ingest-status").textContent = e.message; }));
$("rag-go").addEventListener("click", () => ragSearch().catch((e) => { $("rag-status").textContent = e.message; }));
$("rag-q").addEventListener("keydown", (ev) => { if (ev.key === "Enter") ragSearch().catch((e) => { $("rag-status").textContent = e.message; }); });
ragLoadCharacters().catch((e) => { $("rag-doc-status").textContent = e.message; });
