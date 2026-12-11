"use strict";
/* Runmal web face - one persona's profile page (Workstream U). */
const $ = (id) => document.getElementById(id);
const PID = document.getElementById("pp-data").dataset.personaId;
async function api(path, options) {
  const resp = await fetch(path, options || {});
  if (!resp.ok) { let d = "request failed (" + resp.status + ")"; try { const b = await resp.json(); if (b.error) d = b.error; } catch (e) {} throw new Error(d); }
  return resp.json();
}
function jopt(m, b) { return { method: m, headers: { "Content-Type": "application/json" }, body: JSON.stringify(b || {}) }; }
function status(t) { $("pp-status").textContent = t || ""; }
let persona = null;
async function load() {
  const data = await api("/webface/persona-profiles");
  persona = (data.personas || []).find((x) => x.id === PID);
  if (!persona) { status("This persona is not yours, or it is gone."); return; }
  $("pp-name").textContent = persona.name;
  $("pp-name-input").value = persona.name;
  $("pp-desc").value = persona.description || "";
  $("pp-default").textContent = data.default_persona_id === PID ? "This is your account default" : "Set as account default";
  $("pp-default").disabled = data.default_persona_id === PID;
  const img = document.createElement("img"); img.className = "thumb"; img.alt = "";
  img.src = "/webface/characters/" + persona.character_id + "/avatar";
  img.onerror = () => img.remove();
  $("pp-avatar").innerHTML = ""; $("pp-avatar").appendChild(img);
}
$("pp-save").addEventListener("click", async () => {
  try {
    persona = await api("/webface/persona-profiles/" + PID, jopt("PATCH", { name: $("pp-name-input").value, description: $("pp-desc").value }));
    status("Profile saved."); await load();
  } catch (e) { status("Error: " + e.message); }
});
$("pp-default").addEventListener("click", async () => {
  try { await api("/webface/persona-profiles/default", jopt("PUT", { persona_id: PID })); status("Account default set - new chats will speak as this persona."); await load(); }
  catch (e) { status("Error: " + e.message); }
});
$("pp-delete").addEventListener("click", async () => {
  if (!window.confirm("Delete persona '" + (persona ? persona.name : PID) + "'? Its mask character stays in Characters.")) return;
  try { await api("/webface/persona-profiles/" + PID, { method: "DELETE" }); window.location = "/personas"; }
  catch (e) { status("Error: " + e.message); }
});
$("pp-avatar-upload").addEventListener("click", () => {
  const file = ($("pp-avatar-file").files || [])[0];
  if (!file || !persona) { status("Pick an image first."); return; }
  const fd = new FormData(); fd.append("file", file, file.name);
  const xhr = new XMLHttpRequest();
  xhr.open("POST", "/webface/characters/" + persona.character_id + "/avatar");
  xhr.upload.addEventListener("progress", (ev) => { if (ev.lengthComputable) status("Uploading picture - " + Math.round((ev.loaded / ev.total) * 100) + "%"); });
  xhr.addEventListener("load", () => { status(xhr.status < 300 ? "Picture saved." : "Upload failed (" + xhr.status + ")"); load().catch(() => {}); });
  xhr.addEventListener("error", () => status("Upload failed - the connection dropped"));
  xhr.send(fd);
});
load().catch((e) => status("Error: " + e.message));
