/* Pet Tagger for Immich — UI (no build step). */
"use strict";

const $ = (sel) => document.querySelector(sel);

const S = {
  pets: [],
  selectedPet: null,
  config: { immich_external_url: "" },
  status: null,
  mid: { mode: "idle", items: [], meta: {} },
  selection: new Set(),
  watchers: {},          // job id -> callback(job)
  history: { filters: {}, batches: [], open: {}, offset: 0, more: false },
  reviewQueue: [],
  reviewBusy: false,
  scanFromEditing: false,
};

/* ---------------------------------------------------------------- helpers */

function h(tag, attrs = {}, ...children) {
  const el = document.createElement(tag);
  for (const [k, v] of Object.entries(attrs || {})) {
    if (v === null || v === undefined || v === false) continue;
    if (k === "class") el.className = v;
    else if (k === "text") el.textContent = v;
    else if (k.startsWith("on")) el.addEventListener(k.slice(2), v);
    else el.setAttribute(k, v === true ? "" : v);
  }
  for (const c of children.flat()) {
    if (c === null || c === undefined || c === false) continue;
    el.append(c instanceof Node ? c : document.createTextNode(String(c)));
  }
  return el;
}

async function api(method, path, body) {
  const opts = { method, headers: {} };
  if (body !== undefined) {
    opts.headers["Content-Type"] = "application/json";
    opts.body = JSON.stringify(body);
  }
  const res = await fetch(path, opts);
  let data = null;
  try { data = await res.json(); } catch (_) { /* empty body */ }
  if (!res.ok) {
    let msg = `HTTP ${res.status}`;
    if (data && data.detail) {
      msg = typeof data.detail === "string" ? data.detail
        : data.detail.map((d) => d.msg || JSON.stringify(d)).join("; ");
    }
    const err = new Error(msg);
    err.status = res.status;
    throw err;
  }
  return data;
}

function toast(msg, kind = "", action = null) {
  const el = h("div", { class: `toast ${kind}`, role: "status" }, h("span", { text: msg }));
  if (action) {
    el.append(h("button", { class: "toast-act", onclick: () => { el.remove(); action.onClick(); } }, action.label));
  }
  $("#toasts").append(el);
  setTimeout(() => el.remove(), action ? (action.timeout || 30000) : kind === "error" ? 8000 : 4000);
}

/** Toast with a 30-second Undo for a finished batch (scan, bulk tag, refs…). */
function undoToast(msg, batchId) {
  if (!batchId) { toast(msg, "ok"); return; }
  toast(msg, "ok", { label: "Undo", onClick: () => undoScope({ batch_id: batchId }) });
}

function store(key, val) {
  try { if (val === undefined) return localStorage.getItem(key); localStorage.setItem(key, val); } catch (_) { return null; }
  return null;
}

function pct(score) { return Math.round((score || 0) * 100); }
function badgeClass(score) { const p = pct(score); return p >= 80 ? "green" : p >= 50 ? "amber" : "red"; }
function immichLink(assetId) {
  const base = (S.config.immich_external_url || "").replace(/\/$/, "");
  return `${base}/photos/${encodeURIComponent(assetId)}`;
}
function thumbUrl(assetId) { return `/api/assets/${encodeURIComponent(assetId)}/thumb?size=preview`; }
function cropUrl(assetId, box, frame) {
  const f = frame !== undefined && frame !== null ? `&frame=${frame}` : "";
  return `/api/assets/${encodeURIComponent(assetId)}/crop?box=${box.join(",")}${f}`;
}
function currentPet() { return S.pets.find((p) => p.id === S.selectedPet) || null; }

function isoToDmy(iso) {
  const m = /^(\d{4})-(\d{2})-(\d{2})/.exec(iso || "");
  return m ? `${m[3]}/${m[2]}/${m[1]}` : "";
}
function dmyToIso(s) {
  const m = /^(\d{1,2})\/(\d{1,2})\/(\d{4})$/.exec((s || "").trim());
  if (!m) return null;
  const [d, mo, y] = [+m[1], +m[2], +m[3]];
  const dt = new Date(Date.UTC(y, mo - 1, d));
  if (dt.getUTCFullYear() !== y || dt.getUTCMonth() !== mo - 1 || dt.getUTCDate() !== d) return null;
  return `${y}-${String(mo).padStart(2, "0")}-${String(d).padStart(2, "0")}`;
}
function fmtTime(ts) {
  if (!ts) return "";
  const d = typeof ts === "number" ? new Date(ts * 1000) : new Date(ts);
  return d.toLocaleString(undefined, { day: "numeric", month: "short", hour: "2-digit", minute: "2-digit" });
}

/* ---------------------------------------------------------------- jobs */

async function startJob(method, path, body, onDone) {
  try {
    const job = await api(method, path, body);
    if (job && job.id) {
      S.watchers[job.id] = onDone;
      updateProgress(job);
      schedulePoll(300);
    }
    return job;
  } catch (e) {
    toast(e.message, "error");
    return null;
  }
}

async function finishJob(job) {
  const cb = S.watchers[job.id];
  delete S.watchers[job.id];
  if (job.state === "error") toast(job.error || "Something went wrong", "error");
  if (job.state === "cancelled") toast("Stopped");
  let full = job;
  if (job.has_result) {
    try { full = await api("GET", `/api/jobs/${job.id}`); } catch (_) { /* ignore */ }
  }
  if (cb) {
    try { await cb(full); } catch (e) { console.error(e); }
  }
}

let pollTimer = null;
function schedulePoll(ms) {
  clearTimeout(pollTimer);
  pollTimer = setTimeout(pollStatus, ms);
}

async function pollStatus() {
  try {
    const st = await api("GET", "/api/status");
    S.status = st;
    renderStatus(st);
    const job = st.job;
    if (job && job.state !== "running" && S.watchers[job.id]) await finishJob(job);
    // Jobs we're watching that were superseded (e.g. after a restart) are dropped.
    for (const id of Object.keys(S.watchers)) {
      if (!job || (job.id !== id && job.state !== "running")) {
        try {
          const j = await api("GET", `/api/jobs/${id}`);
          if (j.state !== "running") await finishJob(j);
        } catch (_) { delete S.watchers[id]; }
      }
    }
  } catch (e) {
    showHealth(`Can't reach Pet Tagger: ${e.message}`);
  }
  const active = (S.status && S.status.busy) || Object.keys(S.watchers).length;
  schedulePoll(active ? 1000 : 4000);
}

function updateProgress(job) {
  const running = job && job.state === "running";
  const isScan = job && job.kind === "scan";
  const scanWrap = $("#scan-progress"), midWrap = $("#mid-progress");
  scanWrap.classList.toggle("hidden", !(running && isScan));
  midWrap.classList.toggle("hidden", !(running && !isScan));
  $("#scan-btn").disabled = !!running;
  if (!running) return;
  const wrap = isScan ? scanWrap : midWrap;
  const bar = wrap.querySelector(".progress");
  const known = job.total && job.total > 0;
  bar.classList.toggle("indeterminate", !known);
  bar.querySelector(".bar").style.width = known ? `${Math.min(100, (100 * job.done) / job.total)}%` : "";
  const counts = known ? ` (${job.done}/${job.total})` : "";
  const text = `${job.label}${job.message ? " · " + job.message : ""}${counts}`;
  (isScan ? $("#scan-progress-text") : $("#mid-progress-text")).textContent = text;
  wrap.querySelector("button").title = text;
}

/* ---------------------------------------------------------------- status / left sidebar */

function showHealth(msg) {
  const el = $("#health");
  el.textContent = msg || "";
  el.classList.toggle("hidden", !msg);
}

function renderStatus(st) {
  updateProgress(st.job);
  if (st.immich) {
    showHealth(st.immich.error ? st.immich.error : "");
  }
  const s = st.last_scan || {};
  $("#st-tagged").textContent = s.tagged || 0;
  $("#st-low").textContent = s.low_conf || 0;
  $("#st-other").textContent = s.other || 0;
  $("#st-range").textContent = s.out_of_range || 0;
  $("#st-already").textContent = s.already || 0;
  $("#st-videos").textContent = s.videos_checked ? `${s.videos_checked} · ${s.videos_tagged || 0} tagged` : "0";
  if (s.video_error) $("#st-videos").title = s.video_error;
  const bits = [];
  if (s.finished) bits.push(`${s.mode === "poll" ? "Auto" : "Last"} scan ${fmtTime(s.finished)} · ${s.scanned || 0} photos`);
  if (s.errors) bits.push(`${s.errors} errors`);
  if (st.poller && st.poller.next_run) bits.push(`next auto-scan ${fmtTime(st.poller.next_run)}`);
  $("#scan-meta").textContent = bits.join(" · ");
  $("#review-btn").textContent = `Review ${st.low_conf_count} low confidence`;
  const input = $("#scan-from");
  if (!S.scanFromEditing && document.activeElement !== input) input.value = isoToDmy(st.scan_from);
}

/* ---------------------------------------------------------------- pets */

function avatar(personId, name, bust) {
  const initial = (name || "?").trim().charAt(0).toUpperCase() || "?";
  const box = h("div", { class: "avatar" });
  if (personId) {
    const img = h("img", { alt: "", src: `/api/people/${encodeURIComponent(personId)}/thumb?v=${bust || 0}` });
    img.onerror = () => { box.textContent = initial; };
    box.append(img);
  } else {
    box.textContent = initial;
  }
  return box;
}

async function loadPets() {
  S.pets = await api("GET", "/api/pets");
  if (!S.pets.some((p) => p.id === S.selectedPet)) {
    const saved = parseInt(store("pt.pet") || "", 10);
    S.selectedPet = S.pets.some((p) => p.id === saved) ? saved : (S.pets[0] ? S.pets[0].id : null);
  }
  renderPets();
  renderRightTop();
}

function renderPets() {
  const list = $("#pet-list");
  list.replaceChildren();
  if (!S.pets.length) {
    list.append(h("li", { class: "pet-empty", text: "No pets yet. Add one, or import a person from Immich." }));
    return;
  }
  for (const p of S.pets) {
    const li = h("li", { class: `pet${p.id === S.selectedPet ? " selected" : ""}`, onclick: () => selectPet(p.id) },
      avatar(p.person_id, p.name, p.ref_count),
      h("div", { class: "pet-text" },
        h("div", { class: "pet-name", text: p.name }),
        h("div", { class: "pet-refs", text: `${p.ref_count} ref${p.ref_count === 1 ? "" : "s"}` })),
      h("div", { class: "pet-icons" },
        h("button", { class: "icon-btn", title: "Rename", "aria-label": `Rename ${p.name}`,
          onclick: (e) => { e.stopPropagation(); renameModal(p); } }, "✎"),
        h("button", { class: "icon-btn danger", title: "Delete", "aria-label": `Delete ${p.name}`,
          onclick: (e) => { e.stopPropagation(); deleteModal(p); } }, "×")));
    list.append(li);
  }
}

function selectPet(id) {
  S.selectedPet = id;
  store("pt.pet", String(id));
  renderPets();
  renderRightTop();
  loadRefs();
  loadAlbumRow();
  updateActionBar();
}

function renderRightTop() {
  const pet = currentPet();
  $("#pet-title").textContent = pet ? pet.name : "No pet selected";
  $("#find-refs").disabled = !pet;
  $("#clear-refs").disabled = !pet;
  $("#recent-link").classList.toggle("hidden", !pet);
}

/* ---------------------------------------------------------------- right panel: refs & negatives */

function thumb(sample, onRemove) {
  const isFrame = sample.frame !== null && sample.frame !== undefined;
  return h("div", { class: "thumb", title: isFrame ? "Video frame" : "" },
    h("img", { loading: "lazy", alt: "", src: cropUrl(sample.asset_id, sample.box, sample.frame) }),
    isFrame ? h("span", { class: "vmark", "aria-label": "Video frame" }, "▶") : null,
    h("button", { class: "remove", title: "Remove", "aria-label": "Remove", onclick: onRemove }, "×"));
}

async function loadRefs() {
  const grid = $("#refs"), empty = $("#refs-empty");
  const pet = currentPet();
  grid.replaceChildren();
  if (!pet) {
    empty.textContent = "Add a pet to start.";
    empty.classList.remove("hidden");
    return;
  }
  const refs = await api("GET", `/api/pets/${pet.id}/refs`);
  if (S.selectedPet !== pet.id) return;
  for (const r of refs) {
    grid.append(thumb(r, async () => {
      await api("DELETE", `/api/samples/${r.id}`).catch((e) => toast(e.message, "error"));
      loadRefs(); loadPets();
    }));
  }
  empty.textContent = `No reference photos for ${pet.name} yet. Click Find references, select good photos and press "Add as refs". 10–20 varied photos work best.`;
  empty.classList.toggle("hidden", refs.length > 0);
}

async function loadNegatives() {
  const negs = await api("GET", "/api/negatives");
  const grid = $("#negs");
  grid.replaceChildren(...negs.map((r) => thumb(r, async () => {
    await api("DELETE", `/api/samples/${r.id}`).catch((e) => toast(e.message, "error"));
    loadNegatives();
  })));
  $("#neg-count").textContent = negs.length;
  $("#negs-empty").classList.toggle("hidden", negs.length > 0);
}

/* ---------------------------------------------------------------- middle panel */

function setMid(mode, items, meta = {}) {
  S.mid = { mode, items, meta };
  S.selection.clear();
  renderMid();
}

function midTitle() {
  const { mode, items, meta } = S.mid;
  const n = items.length;
  if (mode === "refs") {
    return n ? `${n} photo${n === 1 ? "" : "s"} ${meta.pet_name} might be missing. Add good ones as refs to improve accuracy.`
      : `No new photos of ${meta.pet_name} found (checked ${meta.checked || 0}).`;
  }
  if (mode === "candidates") {
    return n ? `${n} animal photo${n === 1 ? "" : "s"} that probably aren't your pets. Add them to Not my pets to avoid false matches.`
      : "No candidate photos found.";
  }
  if (mode === "review") {
    return n ? `${n} low confidence match${n === 1 ? "" : "es"}. Pick which pet each photo is, or "Not a pet".`
      : "Nothing to review. Low confidence matches from scans show up here.";
  }
  if (mode === "history") {
    const f = S.history.filters;
    const pet = S.pets.find((p) => p.id === f.pet_id);
    return pet ? `Changes for ${pet.name}. Undo a whole run, or one photo with its ×.`
      : "Every change Pet Tagger made in Immich. Undo a whole run, or one photo with its ×.";
  }
  return "Select a pet, then click Find references to see photos it may be missing.";
}

function placeBox(card, img, box) {
  const el = card.querySelector(".box");
  if (!el || !img.naturalWidth) return;
  const W = card.clientWidth, H = card.clientHeight;
  const scale = Math.max(W / img.naturalWidth, H / img.naturalHeight);
  const dw = img.naturalWidth * scale, dh = img.naturalHeight * scale;
  const ox = (W - dw) / 2, oy = (H - dh) / 2;
  const x1 = Math.max(0, ox + box[0] * dw), y1 = Math.max(0, oy + box[1] * dh);
  const x2 = Math.min(W, ox + box[2] * dw), y2 = Math.min(H, oy + box[3] * dh);
  Object.assign(el.style, { left: `${x1}px`, top: `${y1}px`, width: `${Math.max(0, x2 - x1)}px`, height: `${Math.max(0, y2 - y1)}px` });
}

function fmtDuration(ms) {
  if (!ms && ms !== 0) return "";
  const s = Math.round(ms / 1000);
  const h = Math.floor(s / 3600), m = Math.floor((s % 3600) / 60), sec = s % 60;
  return h ? `${h}:${String(m).padStart(2, "0")}:${String(sec).padStart(2, "0")}` : `${m}:${String(sec).padStart(2, "0")}`;
}
function frameUrl(assetId, i) { return `/api/assets/${encodeURIComponent(assetId)}/frames/${i}`; }

function photoCard(item, { selectable, label }) {
  const isVideo = item.media === "video";
  const hasFrame = isVideo && item.frame !== null && item.frame !== undefined;
  const baseSrc = hasFrame ? frameUrl(item.asset_id, item.frame) : thumbUrl(item.asset_id);
  const img = h("img", { class: "photo", loading: "lazy", alt: "", src: baseSrc, draggable: "false" });
  const topLeft = h("div", { class: "tl" },
    isVideo ? h("span", { class: "vbadge", title: "Video" }, `▶ ${fmtDuration(item.duration_ms)}`.trim()) : null,
    h("a", { class: "open-link", href: immichLink(item.asset_id), target: "_blank", rel: "noopener",
      title: isVideo ? "Open the video in Immich" : "Open in Immich", onclick: (e) => e.stopPropagation() }, "↗"));
  const card = h("div", { class: `card${isVideo ? " video" : ""}` },
    img,
    item.box && (item.animals !== 1 || hasFrame) ? h("div", { class: "box" }) : null,
    topLeft,
    h("div", { class: `badge ${badgeClass(item.score)}`, text: `${pct(item.score)}%` }),
    isVideo && item.frames_total ? h("div", { class: "hits", text: item.hits !== null && item.hits !== undefined
      ? `found in ${item.hits}/${item.frames_total} frames` : `${item.frames_total} frames` }) : null,
    label ? h("div", { class: "label", text: label }) : null,
    selectable ? h("div", { class: "check", text: "✓" }) : null);
  if (item.box) {
    img.addEventListener("load", () => { if (!card._cycling) placeBox(card, img, item.box); });
    card._place = () => { if (!card._cycling) placeBox(card, img, item.box); };
  }
  if (isVideo && item.frame_ids && item.frame_ids.length > 1) attachFrameCycler(card, img, item, baseSrc);
  return card;
}

/** Hovering a video card cycles through its sampled frames; the frame where the pet was found is highlighted. */
function attachFrameCycler(card, img, item, baseSrc) {
  let timer = null, pos = 0, info = null;
  const frames = item.frame_ids;
  const box = card.querySelector(".box");
  const useBtn = h("button", { class: "frame-ref", title: "Add the animal in this frame as a reference photo",
    onclick: async (e) => {
      e.stopPropagation();
      const pet = currentPet();
      if (!pet) { toast("Select a pet first", "error"); return; }
      if (!info) { try { info = await api("GET", `/api/assets/${encodeURIComponent(item.asset_id)}/video`); } catch (_) { info = { frames: [] }; } }
      const idx = card._frame ?? item.frame;
      const fr = (info.frames || []).find((f) => f.i === idx);
      const fbox = fr && fr.boxes && fr.boxes.length ? fr.boxes[0].box : (idx === item.frame ? item.box : null);
      if (!fbox) { toast("No animal found in this frame", "error"); return; }
      await startJob("POST", "/api/samples", { kind: "ref", pet_id: pet.id, items: [{ asset_id: item.asset_id, frame: idx, box: fbox }] },
        (job) => { if (job.state === "done") undoToast(`Added a video frame as a ref for ${pet.name}`, job.result.batch_id); loadPets(); loadRefs(); });
    } }, "Use this frame as ref");
  card.append(useBtn);
  const show = (i) => {
    card._frame = i;
    img.src = frameUrl(item.asset_id, i);
    const best = i === item.frame;
    card.classList.toggle("best-frame", best);
    if (box) box.style.display = best ? "" : "none";
  };
  card.addEventListener("mouseenter", () => {
    card._cycling = true;
    pos = Math.max(0, frames.indexOf(item.frame));
    show(frames[pos]);
    timer = setInterval(() => { pos = (pos + 1) % frames.length; show(frames[pos]); }, 700);
  });
  card.addEventListener("mouseleave", () => {
    clearInterval(timer);
    card._cycling = false;
    card._frame = item.frame;
    card.classList.remove("best-frame");
    if (box) box.style.display = "";
    img.src = baseSrc;
  });
}

function renderMid() {
  $("#mid-title").textContent = midTitle();
  const grid = $("#grid");
  grid.replaceChildren();
  const { mode, items } = S.mid;
  $("#history-view").classList.toggle("hidden", mode !== "history");
  grid.classList.toggle("hidden", mode === "history");
  if (mode === "history") {
    renderHistory();
  } else if (mode === "review") {
    items.forEach((it) => grid.append(reviewCard(it)));
  } else if (mode === "refs" || mode === "candidates") {
    items.forEach((it, i) => {
      const card = photoCard(it, { selectable: true });
      card.dataset.i = i;
      card.addEventListener("click", () => {
        if (S.selection.has(i)) S.selection.delete(i); else S.selection.add(i);
        card.classList.toggle("selected", S.selection.has(i));
        updateActionBar();
      });
      grid.append(card);
    });
  }
  updateActionBar();
}

function updateActionBar() {
  const n = S.selection.size;
  $("#action-bar").classList.toggle("hidden", n === 0);
  $("#sel-count").textContent = `${n} selected`;
  const pet = currentPet();
  $("#act-refs").disabled = !pet;
  $("#act-tag").disabled = !pet;
  $("#act-refs").textContent = pet ? `Add as refs (${pet.name})` : "Add as refs";
}

function takeSelection() {
  const idx = [...S.selection].sort((a, b) => a - b);
  const items = idx.map((i) => S.mid.items[i]);
  S.mid.items = S.mid.items.filter((_, i) => !S.selection.has(i));
  S.selection.clear();
  renderMid();
  return items.map(({ asset_id, box, score }) => ({ asset_id, box, score }));
}

async function actAddRefs() {
  const pet = currentPet();
  if (!pet || !S.selection.size) return;
  const items = takeSelection();
  await startJob("POST", "/api/samples", { kind: "ref", pet_id: pet.id, items }, (job) => {
    if (job.state === "done") undoToast(`Added ${job.result.added} ref${job.result.added === 1 ? "" : "s"} to ${pet.name}`, job.result.batch_id);
    loadPets(); loadRefs();
  });
}

async function actNegatives() {
  if (!S.selection.size) return;
  const items = takeSelection();
  await startJob("POST", "/api/samples", { kind: "neg", items }, (job) => {
    if (job.state === "done") undoToast(`Added ${job.result.added} to Not my pets`, job.result.batch_id);
    loadNegatives();
  });
}

async function actTag() {
  const pet = currentPet();
  if (!pet || !S.selection.size) return;
  const items = takeSelection();
  await startJob("POST", "/api/tag", { pet_id: pet.id, items }, (job) => {
    if (job.state === "done") {
      const r = job.result;
      undoToast(`Tagged ${r.tagged} photo${r.tagged === 1 ? "" : "s"} as ${pet.name}${r.already ? ` (${r.already} already tagged)` : ""}`, r.batch_id);
    }
    loadPets();
  });
}

/* ---------------------------------------------------------------- low confidence review */

function reviewCard(it) {
  const card = photoCard({ ...it, animals: 2 }, { selectable: false, label: it.pet_name ? `${it.pet_name}?` : "" });
  const wrap = h("div", { class: "review-card" }, card);
  const actions = h("div", { class: "review-actions" });
  for (const p of S.pets) {
    actions.append(h("button", { class: `chip${p.id === it.pet_id ? " guess" : ""}`,
      onclick: () => queueReview(it, "pet", p.id, wrap) }, p.name));
  }
  actions.append(
    h("button", { class: "chip no", title: "Not one of my pets (adds to Not my pets)",
      onclick: () => queueReview(it, "negative", null, wrap) }, "Not a pet"),
    h("button", { class: "chip skip", title: "Remove from the queue without learning from it",
      onclick: () => queueReview(it, "dismiss", null, wrap) }, "Skip"));
  wrap.append(actions);
  return wrap;
}

function queueReview(it, action, petId, el) {
  el.remove();
  S.mid.items = S.mid.items.filter((x) => x.id !== it.id);
  $("#mid-title").textContent = midTitle();
  S.reviewQueue.push({ id: it.id, action, pet_id: petId });
  processReviewQueue();
}

async function processReviewQueue() {
  if (S.reviewBusy || !S.reviewQueue.length) return;
  const first = S.reviewQueue[0];
  const batch = S.reviewQueue.filter((q) => q.action === first.action && q.pet_id === first.pet_id);
  S.reviewQueue = S.reviewQueue.filter((q) => !batch.includes(q));
  S.reviewBusy = true;
  const body = { ids: batch.map((q) => q.id), action: first.action, pet_id: first.pet_id };
  const done = () => { S.reviewBusy = false; processReviewQueue(); };
  try {
    const res = await api("POST", "/api/lowconf/resolve", body);
    if (res && res.id) {
      S.watchers[res.id] = (job) => {
        if (job.state === "done" && first.action === "pet") loadPets().then(loadRefs);
        if (job.state === "done" && first.action === "negative") loadNegatives();
        done();
      };
      schedulePoll(300);
    } else {
      done();
    }
  } catch (e) {
    if (e.status === 409) {           // another job is running; retry shortly
      S.reviewQueue.unshift(...batch);
      setTimeout(done, 1500);
    } else {
      toast(e.message, "error");
      done();
    }
  }
}

async function openReview() {
  try {
    const rows = await api("GET", "/api/lowconf");
    setMid("review", rows);
  } catch (e) { toast(e.message, "error"); }
}

/* ---------------------------------------------------------------- modals */

function modal({ title, body, buttons, wide }) {
  const root = $("#modal-root");
  const close = () => { root.replaceChildren(); document.removeEventListener("keydown", onKey); };
  const onKey = (e) => { if (e.key === "Escape") close(); };
  const foot = h("div", { class: "modal-foot" });
  for (const b of buttons) {
    foot.append(h("button", { class: `btn ${b.class || ""}`, onclick: async () => {
      if (b.onclick) { const keep = await b.onclick(); if (keep === false) return; }
      close();
    } }, b.label));
  }
  const backdrop = h("div", { class: "modal-backdrop", onclick: (e) => { if (e.target === backdrop) close(); } },
    h("div", { class: `modal${wide ? " wide" : ""}`, role: "dialog", "aria-modal": "true", "aria-label": title },
      h("div", { class: "modal-head", text: title }),
      h("div", { class: "modal-body" }, body),
      foot));
  root.replaceChildren(backdrop);
  document.addEventListener("keydown", onKey);
  const first = backdrop.querySelector("input");
  if (first) first.focus();
  return close;
}

function confirmModal(title, text, confirmLabel, onConfirm) {
  modal({ title, body: h("p", { text }), buttons: [
    { label: "Cancel", class: "btn-ghost" },
    { label: confirmLabel, class: "btn-danger", onclick: onConfirm },
  ] });
}

function petForm(pet) {
  const name = h("input", { class: "input", maxlength: "80", placeholder: "e.g. Chewbacca", value: pet ? pet.name : "" });
  const desc = h("input", { class: "input", maxlength: "200", placeholder: "e.g. black cat", value: pet ? pet.description : "" });
  const body = h("div", {},
    h("label", { class: "field" }, h("span", { text: "Name" }), name),
    h("label", { class: "field" }, h("span", { text: "Short description (used to search Immich for photos)" }), desc));
  return { body, name, desc };
}

function addPetModal() {
  const f = petForm(null);
  const submit = async () => {
    if (!f.name.value.trim()) { f.name.classList.add("invalid"); return false; }
    try {
      const pet = await api("POST", "/api/pets", { name: f.name.value.trim(), description: f.desc.value.trim() });
      await loadPets();
      selectPet(pet.id);
      toast(`Added ${pet.name}. A matching person was created in Immich.`, "ok");
    } catch (e) { toast(e.message, "error"); return false; }
  };
  const close = modal({ title: "Add pet", body: f.body, buttons: [
    { label: "Cancel", class: "btn-ghost" }, { label: "Add pet", class: "btn-primary", onclick: submit }] });
  f.body.addEventListener("keydown", async (e) => { if (e.key === "Enter" && (await submit()) !== false) close(); });
}

function renameModal(pet) {
  const f = petForm(pet);
  const renameAlbum = h("input", { type: "checkbox", checked: true });
  if (pet.album_id) {
    f.body.append(h("label", { class: "check-label field" }, renameAlbum, " Also rename its Immich album"));
  }
  const submit = async () => {
    if (!f.name.value.trim()) { f.name.classList.add("invalid"); return false; }
    try {
      const res = await api("PATCH", `/api/pets/${pet.id}`, { name: f.name.value.trim(), description: f.desc.value.trim(),
        rename_album: !!pet.album_id && renameAlbum.checked });
      if (res.album_renamed) toast(`Album renamed to “${res.album_renamed}”`, "ok");
      await loadPets();
      loadRefs();
      loadAlbumRow();
      updateActionBar();
    } catch (e) { toast(e.message, "error"); return false; }
    return undefined;
  };
  const close = modal({ title: `Edit ${pet.name}`, body: f.body, buttons: [
    { label: "Cancel", class: "btn-ghost" }, { label: "Save", class: "btn-primary", onclick: submit }] });
  f.body.addEventListener("keydown", async (e) => { if (e.key === "Enter" && (await submit()) !== false) close(); });
}

function deleteModal(pet) {
  const delAlbum = h("input", { type: "checkbox" });
  const del = (immich) => async () => {
    try {
      const album = !!pet.album_id && delAlbum.checked;
      await api("DELETE", `/api/pets/${pet.id}?immich=${immich}&album=${album}`);
      const bits = [immich ? `Deleted ${pet.name} and its Immich person` : `Removed ${pet.name} from Pet Tagger`];
      if (album) bits.push("its album was deleted (photos kept)");
      toast(bits.join("; "), "ok");
      await loadPets(); loadRefs(); loadAlbumRow();
    } catch (e) { toast(e.message, "error"); return false; }
    return undefined;
  };
  const albumChoice = pet.album_id ? h("div", { class: "setting" },
    h("div", { class: "setting-text" }, h("div", { text: "Album" }),
      h("div", { class: "muted", text: "Keep the album, or delete it. Deleting an album never deletes its photos or videos." })),
    h("label", { class: "check-label" }, delAlbum, " Delete album")) : null;
  modal({
    title: `Delete ${pet.name}?`,
    body: h("div", {},
      h("p", { text: "Delete from tool only: removes the pet and its reference photos from Pet Tagger. The person and its tags stay in Immich." }),
      h("p", { text: "Also delete Immich person: removes the person from Immich too. Photos are never deleted; they just lose this tag." }),
      albumChoice),
    buttons: [
      { label: "Cancel", class: "btn-ghost" },
      { label: "Delete from tool only", class: "btn-outline", onclick: del(false) },
      { label: "Also delete Immich person", class: "btn-danger", onclick: del(true) },
    ],
  });
}

async function importModal() {
  const list = h("ul", { class: "people" }, h("li", { class: "muted small", text: "Loading people from Immich…" }));
  const search = h("input", { class: "input", placeholder: "Filter by name" });
  let people = [];
  let close = null;
  const render = () => {
    const q = search.value.trim().toLowerCase();
    const shown = people.filter((p) => !q || p.name.toLowerCase().includes(q));
    list.replaceChildren(...(shown.length ? shown.map((p) => h("li", {
      class: `person${p.imported ? " disabled" : ""}`,
      onclick: async () => {
        if (p.imported) return;
        close();
        await startJob("POST", "/api/import", { person_id: p.id }, async (job) => {
          if (job.state === "done") {
            undoToast(`Imported ${job.result.name} with ${job.result.added} refs`, job.result.batch_id);
            await loadPets();
            selectPet(job.result.pet_id);
          } else {
            loadPets();
          }
        });
      },
    }, avatar(p.id, p.name), h("span", { class: "person-name", text: p.name || "Unnamed person" }),
      p.imported ? h("span", { class: "person-tag", text: "already a pet" }) : p.is_hidden ? h("span", { class: "person-tag", text: "hidden" }) : null))
      : [h("li", { class: "muted small", text: people.length ? "No match." : "No people in Immich yet." })]));
  };
  search.addEventListener("input", render);
  close = modal({
    title: "Import from Immich",
    wide: true,
    body: h("div", {}, h("p", { text: "Pick an existing Immich person. Up to 20 evenly spread single-subject photos become its reference photos." }), search, list),
    buttons: [{ label: "Close", class: "btn-ghost" }],
  });
  try {
    people = await api("GET", "/api/immich/people");
    people.sort((a, b) => (a.name ? 0 : 1) - (b.name ? 0 : 1) || a.name.localeCompare(b.name));
    render();
  } catch (e) {
    list.replaceChildren(h("li", { class: "muted small", text: e.message }));
  }
}

/* ---------------------------------------------------------------- scan */

function readScanFrom() {
  const input = $("#scan-from");
  const iso = dmyToIso(input.value);
  input.classList.toggle("invalid", !iso);
  return iso;
}

async function startScan() {
  const iso = readScanFrom();
  if (!iso) { toast("Enter the scan-from date as dd/mm/yyyy", "error"); return; }
  S.scanFromEditing = false;
  await startJob("POST", "/api/scan", { scan_from: iso }, (job) => {
    if (job.state === "done" && job.result) {
      const r = job.result;
      undoToast(`Scan finished: tagged ${r.tagged} photo${r.tagged === 1 ? "" : "s"}, ${r.low_conf} low confidence`, r.batch_id);
    }
    loadPets();
    loadAlbumRow();
  });
}

/* ---------------------------------------------------------------- history / undo */

const SOURCE_ICON = { scan: "◎", poller: "⟳", manual: "✋", review: "✓", import: "↓", album_sync: "▣" };
const SOURCE_NAME = { scan: "Scan", poller: "Auto-scan", manual: "Manual", review: "Review", import: "Import", album_sync: "Album sync" };
const PAGE = 30;

function plural(n, word) { return `${n} ${word}${n === 1 ? "" : "s"}`; }

function summaryText(b) {
  const s = b.summary || {};
  const bits = [SOURCE_NAME[b.source] || b.source];
  if (s.tagged) bits.push(`${s.tagged} tagged`);
  if (s.pets > 1) bits.push(plural(s.pets, "pet"));
  if (s.videos) bits.push(plural(s.videos, "video"));
  if (s.album_added) bits.push(`${s.album_added} added to albums`);
  if (s.refs) bits.push(plural(s.refs, "ref"));
  if (s.negatives) bits.push(`${s.negatives} not-my-pet`);
  if (s.people && !s.tagged) bits.push(plural(s.people, "new person"));
  if (s.undone) bits.push(`${s.undone} undone`);
  return bits.join(" · ");
}

function historyQuery(extra = {}) {
  const f = { ...S.history.filters, ...extra };
  const q = new URLSearchParams();
  for (const [k, v] of Object.entries(f)) if (v !== undefined && v !== null && v !== "" && v !== false) q.set(k, v);
  return q.toString();
}

async function openHistory(filters) {
  S.history = { filters: { ...filters }, batches: [], open: {}, offset: 0, more: false, actions: {} };
  setMid("history", [], {});
  await loadHistory(false);
}

async function loadHistory(append) {
  const offset = append ? S.history.offset : 0;
  try {
    const rows = await api("GET", `/api/history?${historyQuery({ limit: PAGE, offset })}`);
    S.history.batches = append ? S.history.batches.concat(rows) : rows;
    S.history.offset = offset + rows.length;
    S.history.more = rows.length === PAGE;
    if (!append) S.history.actions = {};
  } catch (e) { toast(e.message, "error"); }
  if (S.mid.mode === "history") renderHistory();
}

function historyFilters() {
  const f = S.history.filters;
  const pet = h("select", { class: "input", "aria-label": "Filter by pet" },
    h("option", { value: "" }, "All pets"),
    ...S.pets.map((p) => h("option", { value: p.id, selected: f.pet_id === p.id }, p.name)));
  const src = h("select", { class: "input", "aria-label": "Filter by source" },
    h("option", { value: "" }, "All sources"),
    ...Object.entries(SOURCE_NAME).map(([k, v]) => h("option", { value: k, selected: f.source === k }, v)));
  const from = h("input", { class: "input", type: "date", value: f.start || "", "aria-label": "From date" });
  const to = h("input", { class: "input", type: "date", value: f.end || "", "aria-label": "To date" });
  const undone = h("input", { type: "checkbox", checked: !!f.only_undone });
  const apply = () => {
    S.history.filters = {
      pet_id: pet.value ? +pet.value : undefined, source: src.value || undefined,
      start: from.value || undefined, end: to.value || undefined, only_undone: undone.checked || undefined,
    };
    $("#mid-title").textContent = midTitle();
    loadHistory(false);
  };
  [pet, src, from, to, undone].forEach((el) => el.addEventListener("change", apply));
  return h("div", { class: "filters" }, pet, src, from, h("span", { class: "muted small" }, "to"), to,
    h("label", { class: "check-label" }, undone, "Only undone"),
    h("span", { class: "spacer" }),
    h("button", { class: "btn btn-danger-outline btn-small", onclick: undoRangeModal }, "Undo date range…"),
    h("a", { class: "btn btn-ghost-outline btn-small", href: "/api/history/export.csv", download: "" }, "Export CSV"));
}

function renderHistory() {
  const view = $("#history-view");
  const list = h("div", { class: "batches" });
  if (!S.history.batches.length) {
    list.append(h("div", { class: "empty", text: "No changes yet. Every scan, tag and album change will show up here." }));
  }
  for (const b of S.history.batches) list.append(batchRow(b));
  const children = [historyFilters(), list];
  if (S.history.more) {
    children.push(h("div", { class: "more-row" },
      h("button", { class: "btn btn-ghost-outline", onclick: () => loadHistory(true) }, "Load older")));
  }
  view.replaceChildren(...children);
}

function batchRow(b) {
  const open = !!S.history.open[b.id];
  const when = new Date(b.started_at * 1000).toLocaleString(undefined,
    { day: "numeric", month: "short", year: "numeric", hour: "2-digit", minute: "2-digit" });
  const scoped = S.history.filters.pet_id ? { batch_id: b.id, pet_id: S.history.filters.pet_id } : { batch_id: b.id };
  let btn = null;
  if (b.undoable > 0) {
    btn = h("button", { class: "btn btn-danger-outline btn-small", onclick: () => undoScope(scoped) }, "Undo");
  } else if (b.redoable > 0) {
    btn = h("button", { class: "btn btn-ghost-outline btn-small", onclick: () => undoScope(scoped, true) }, "Redo");
  }
  const sub = h("div", { class: "batch-sub" }, summaryText(b));
  if (b.errors) sub.append(" · ", h("span", { class: "err" }, `${b.errors} failed (retry with Undo/Redo)`));
  const row = h("div", { class: `batch${open ? " open" : ""}${b.undoable === 0 && b.redoable > 0 ? " undone" : ""}` },
    h("div", { class: "batch-head" },
      h("div", { class: "batch-icon", title: SOURCE_NAME[b.source] }, SOURCE_ICON[b.source] || "•"),
      h("div", { class: "batch-main" },
        h("div", { class: "batch-title", text: `${b.label || SOURCE_NAME[b.source]} · ${when}` }), sub),
      btn,
      h("button", { class: "expand", "aria-label": open ? "Collapse" : "Expand", "aria-expanded": String(open),
        onclick: () => toggleBatch(b.id) }, "›")));
  if (open) {
    const body = h("div", { class: "batch-body" });
    const acts = S.history.actions[b.id];
    if (!acts) body.append(h("div", { class: "muted small", text: "Loading…" }));
    else body.append(h("div", { class: "mini-grid" }, ...acts.map(actionTile)));
    row.append(body);
  }
  return row;
}

async function toggleBatch(id) {
  S.history.open[id] = !S.history.open[id];
  renderHistory();
  if (S.history.open[id] && !S.history.actions[id]) {
    const q = S.history.filters.pet_id ? `?pet_id=${S.history.filters.pet_id}` : "";
    try { S.history.actions[id] = await api("GET", `/api/history/batches/${id}${q}`); } catch (e) { toast(e.message, "error"); S.history.actions[id] = []; }
    renderHistory();
  }
}

function actionLabel(a) {
  const d = a.details || {};
  const pet = a.pet_name || d.pet_name || "deleted pet";
  switch (a.action_type) {
    case "face_created": case "person_assigned": return pet;
    case "tag_added": return d.pet_tag ? pet : `Tag “${d.tag_name || "tag"}”`;
    case "album_added": return `Album “${d.album_name || "album"}”`;
    case "ref_added": return `Ref · ${pet}`;
    case "negative_added": return a.pet_id ? `Not ${pet}` : "Not my pet";
    case "person_created": return `New person · ${pet}`;
    default: return a.action_type;
  }
}

function actionThumb(a) {
  const d = a.details || {};
  if (!a.asset_id) return h("div", { class: "avatar", style: "width:100%;height:100%;border-radius:0;font-size:28px" }, "👤");
  const src = d.box ? cropUrl(a.asset_id, d.box, d.frame) : `/api/assets/${encodeURIComponent(a.asset_id)}/thumb?size=thumbnail`;
  const img = h("img", { loading: "lazy", alt: "", src });
  if (d.media !== "video") return img;
  const hits = d.frames_total ? ` ${d.hits ?? "?"}/${d.frames_total}` : "";
  return h("div", { style: "display:contents" }, img, h("span", { class: "vmark", title: "Video" }, `▶${hits}`));
}

function actionTile(a) {
  const undone = !!a.undone_at;
  const undoable = a.action_type !== "person_created" && !(a.details || {}).from_action;
  const tile = h("div", { class: `mini${undone ? " undone" : ""}`, title: a.undo_error ? `Failed: ${a.undo_error}` : "" },
    actionThumb(a),
    h("div", { class: "mini-label", text: actionLabel(a) }));
  if (a.confidence !== null && a.confidence !== undefined) {
    tile.append(h("div", { class: `badge ${badgeClass(a.confidence)}`, text: `${pct(a.confidence)}%` }));
  }
  if (a.undo_error) tile.append(h("div", { class: "mini-state err", text: "failed" }));
  else if (undone) tile.append(h("div", { class: "mini-state", text: "undone" }));
  if (undoable) {
    tile.append(h("button", { class: "mini-x", title: undone ? "Redo this change" : "Undo this change",
      "aria-label": undone ? "Redo this change" : "Undo this change",
      onclick: () => undoScope({ action_ids: [a.id] }, undone) }, undone ? "↻" : "×"));
  }
  if (a.asset_id) {
    tile.style.cursor = "pointer";
    tile.addEventListener("click", (e) => { if (!e.target.closest("button")) window.open(immichLink(a.asset_id), "_blank", "noopener"); });
  }
  return tile;
}

/** Undo (or redo) a scope: preview → confirm if > 25 changes (or a date range) → run as a job. */
async function undoScope(scope, redo = false, forceConfirm = false) {
  const path = redo ? "/api/history/redo" : "/api/history/undo";
  let pv;
  try { pv = await api("POST", path, { ...scope, dry_run: true }); } catch (e) { toast(e.message, "error"); return; }
  if (!pv.count) { toast(`Nothing to ${redo ? "redo" : "undo"}`); return; }
  const run = () => startJob("POST", path, scope, (job) => {
    const r = job.result;
    if (job.state === "done" && r) {
      const verb = redo ? "Redid" : "Undid";
      if (r.failed) {
        toast(`${verb} ${r.done} of ${r.total}, ${r.failed} failed`, "error",
          { label: "Retry", onClick: () => undoScope(scope, redo), timeout: 30000 });
      } else {
        toast(`${verb} ${plural(r.done, "change")}`, "ok");
      }
    }
    refreshAfterUndo();
  });
  if (pv.confirm || forceConfirm) {
    modal({
      title: redo ? `Redo ${plural(pv.count, "change")}?` : `Undo ${plural(pv.count, "change")}?`,
      body: h("div", {},
        h("p", { text: redo ? "This will put these changes back in Immich:"
          : "This will change Immich as follows (photos and videos themselves are never deleted):" }),
        h("ul", { class: "confirm-list" }, ...pv.lines.map((l) => h("li", { text: l })))),
      buttons: [{ label: "Cancel", class: "btn-ghost" },
        { label: redo ? "Redo" : "Undo", class: redo ? "btn-primary" : "btn-danger", onclick: run }],
    });
  } else {
    run();
  }
}

function refreshAfterUndo() {
  loadPets().then(loadRefs).catch(() => {});
  loadNegatives().catch(() => {});
  if (S.mid.mode === "history") {
    const open = { ...S.history.open };
    loadHistory(false).then(async () => {
      S.history.open = open;
      for (const id of Object.keys(open)) {
        if (!open[id]) continue;
        const q = S.history.filters.pet_id ? `?pet_id=${S.history.filters.pet_id}` : "";
        try { S.history.actions[id] = await api("GET", `/api/history/batches/${id}${q}`); } catch (_) { /* ignore */ }
      }
      renderHistory();
    });
  }
}

function undoRangeModal() {
  const f = S.history.filters;
  const from = h("input", { class: "input", type: "date", value: f.start || "" });
  const to = h("input", { class: "input", type: "date", value: f.end || "" });
  const pet = S.pets.find((p) => p.id === f.pet_id);
  modal({
    title: "Undo everything in a date range",
    body: h("div", {},
      h("p", { text: pet ? `Undo every change for ${pet.name} made between these dates (inclusive).`
        : "Undo every change Pet Tagger made between these dates (inclusive). You'll see exactly what will change first." }),
      h("label", { class: "field" }, h("span", { text: "From" }), from),
      h("label", { class: "field" }, h("span", { text: "To" }), to)),
    buttons: [
      { label: "Cancel", class: "btn-ghost" },
      { label: "Review changes", class: "btn-danger", onclick: () => {
        if (!from.value || !to.value || from.value > to.value) { toast("Pick a valid from and to date", "error"); return false; }
        setTimeout(() => undoScope({ start: from.value, end: to.value, pet_id: f.pet_id }, false, true), 0);
        return undefined;
      } },
    ],
  });
}

/* ---------------------------------------------------------------- settings */

function toggleRow(title, help, checked, onChange, extra = null) {
  const input = h("input", { type: "checkbox", checked });
  input.addEventListener("change", () => onChange(input.checked));
  return h("div", { class: "setting" },
    h("div", { class: "setting-text" }, h("div", { text: title }), help ? h("div", { class: "muted", text: help }) : null, extra),
    h("label", { class: "toggle", "aria-label": title }, input, h("span", { class: "track" })));
}

async function settingsModal() {
  let prefs;
  try { prefs = await api("GET", "/api/prefs"); } catch (e) { toast(e.message, "error"); return; }
  const save = async (changes) => {
    try { prefs = await api("PATCH", "/api/prefs", changes); } catch (e) { toast(e.message, "error"); }
  };
  modal({ title: "Settings", wide: true, body: h("div", {}, ...settingsRows(prefs, save)),
    buttons: [{ label: "Done", class: "btn-primary" }] });
}

function settingsRows(prefs, save) {
  const allName = h("input", { class: "input", maxlength: "120", value: prefs.all_pets_album_name });
  allName.addEventListener("change", () => { if (allName.value.trim()) save({ all_pets_album_name: allName.value.trim() }); });
  return [
    toggleRow("All pets album",
      "Also keep one combined album with every pet's photos.",
      prefs.all_pets_album, (v) => save({ all_pets_album: v }), allName),
    toggleRow("Album cover",
      "Set each pet's album cover to its highest-confidence photo.",
      prefs.album_cover, (v) => save({ album_cover: v })),
    toggleRow("Learn from undos",
      "When you undo a tag, add that photo as “not this pet” so the model learns and won't tag it again.",
      prefs.undo_adds_negative, (v) => save({ undo_adds_negative: v })),
  ];
}

/* ---------------------------------------------------------------- auto albums */

let albumReq = 0;
async function loadAlbumRow() {
  const row = $("#album-row");
  const pet = currentPet();
  if (!pet) { row.classList.add("hidden"); return; }
  const req = ++albumReq;
  let info;
  try { info = await api("GET", `/api/pets/${pet.id}/album`); } catch (e) { info = { enabled: !!pet.album_enabled, name: pet.album_name || pet.name, error: e.message }; }
  if (req !== albumReq || S.selectedPet !== pet.id) return;
  S.album = info;
  const toggle = h("input", { type: "checkbox", checked: info.enabled });
  toggle.addEventListener("change", async () => {
    try { await api("PATCH", `/api/pets/${pet.id}/album`, { enabled: toggle.checked }); } catch (e) { toast(e.message, "error"); }
    await loadPets();
    loadAlbumRow();
  });
  const nameEl = info.url
    ? h("a", { class: "album-name", href: info.url, target: "_blank", rel: "noopener", title: "Open album in Immich" }, info.name)
    : h("span", { class: "album-name muted", title: "The album is created the first time a photo is tagged" }, info.name);
  const count = info.exists && info.count !== null && info.count !== undefined
    ? h("span", { class: "album-count", text: plural(info.count, "item") })
    : h("span", { class: "album-count", text: info.enabled ? "not created yet" : "off" });
  row.replaceChildren(
    h("span", { class: "album-icon", "aria-hidden": "true" }, "▣"),
    nameEl,
    h("button", { class: "icon-btn small", title: "Rename album", "aria-label": "Rename album", onclick: () => albumNameModal(pet, info) }, "✎"),
    count,
    h("span", { class: "spacer" }),
    h("label", { class: "toggle", title: "Auto album", "aria-label": "Auto album" }, toggle, h("span", { class: "track" })),
    h("button", { class: "btn btn-ghost-outline btn-small", disabled: !info.enabled, onclick: () => syncAlbum(pet) }, "Sync now"));
  row.classList.remove("hidden");
}

function albumNameModal(pet, info) {
  const input = h("input", { class: "input", maxlength: "120", value: info.name });
  const save = async () => {
    const name = input.value.trim();
    if (!name) { input.classList.add("invalid"); return false; }
    try { await api("PATCH", `/api/pets/${pet.id}/album`, { name }); } catch (e) { toast(e.message, "error"); return false; }
    await loadPets(); loadAlbumRow();
    return undefined;
  };
  const close = modal({ title: "Album name", body: h("div", {},
    h("p", { text: info.exists ? "Renames the album in Immich too." : "Used when the album is created." }),
    h("label", { class: "field" }, h("span", { text: "Name" }), input)),
  buttons: [{ label: "Cancel", class: "btn-ghost" }, { label: "Save", class: "btn-primary", onclick: save }] });
  input.addEventListener("keydown", async (e) => { if (e.key === "Enter" && (await save()) !== false) close(); });
}

function syncAlbum(pet) {
  startJob("POST", `/api/pets/${pet.id}/album/sync`, undefined, (job) => {
    if (job.state === "done" && job.result) {
      undoToast(`Album “${job.result.album}”: added ${job.result.added}, already there ${job.result.already}`, job.result.batch_id);
    }
    loadAlbumRow();
  });
}

/* ---------------------------------------------------------------- wiring */

function wire() {
  $("#add-pet").addEventListener("click", addPetModal);
  $("#import-btn").addEventListener("click", importModal);
  $("#scan-btn").addEventListener("click", startScan);
  $("#scan-stop").addEventListener("click", () => api("POST", "/api/jobs/stop"));
  $("#mid-stop").addEventListener("click", () => api("POST", "/api/jobs/stop"));
  $("#review-btn").addEventListener("click", openReview);
  $("#history-btn").addEventListener("click", () => openHistory({}));
  $("#recent-link").addEventListener("click", () => { const p = currentPet(); if (p) openHistory({ pet_id: p.id }); });
  $("#settings-btn").addEventListener("click", settingsModal);

  const sf = $("#scan-from");
  sf.addEventListener("focus", () => { S.scanFromEditing = true; });
  sf.addEventListener("input", () => {
    const digits = sf.value.replace(/\D/g, "").slice(0, 8);
    let out = digits.slice(0, 2);
    if (digits.length > 2) out += "/" + digits.slice(2, 4);
    if (digits.length > 4) out += "/" + digits.slice(4);
    sf.value = out;
    sf.classList.remove("invalid");
  });
  sf.addEventListener("change", async () => {
    const iso = readScanFrom();
    if (iso) await api("PUT", "/api/settings", { scan_from: iso }).catch((e) => toast(e.message, "error"));
  });
  sf.addEventListener("keydown", (e) => { if (e.key === "Enter") startScan(); });

  $("#find-refs").addEventListener("click", () => {
    const pet = currentPet();
    if (!pet) return;
    startJob("POST", `/api/pets/${pet.id}/find-references`, undefined, (job) => {
      if (job.state === "done" && job.result) setMid("refs", job.result.items, job.result);
    });
  });
  $("#find-cands").addEventListener("click", () => {
    startJob("POST", "/api/find-candidates", undefined, (job) => {
      if (job.state === "done" && job.result) setMid("candidates", job.result.items, job.result);
    });
  });
  $("#clear-refs").addEventListener("click", () => {
    const pet = currentPet();
    if (!pet) return;
    confirmModal(`Clear all refs for ${pet.name}?`,
      `This removes all ${pet.ref_count} reference photos of ${pet.name} from Pet Tagger. Nothing changes in Immich.`,
      "Clear all", async () => {
        await api("DELETE", `/api/pets/${pet.id}/refs`).catch((e) => toast(e.message, "error"));
        loadPets(); loadRefs();
      });
  });
  $("#clear-negs").addEventListener("click", () => {
    confirmModal("Clear all Not my pets?",
      `This removes all ${$("#neg-count").textContent} negative photos from Pet Tagger. Nothing changes in Immich.`,
      "Clear all", async () => {
        await api("DELETE", "/api/negatives").catch((e) => toast(e.message, "error"));
        loadNegatives();
      });
  });

  $("#act-refs").addEventListener("click", actAddRefs);
  $("#act-neg").addEventListener("click", actNegatives);
  $("#act-tag").addEventListener("click", actTag);
  $("#act-clear").addEventListener("click", () => {
    S.selection.clear();
    document.querySelectorAll(".card.selected").forEach((c) => c.classList.remove("selected"));
    updateActionBar();
  });

  if ("ResizeObserver" in window) {
    new ResizeObserver(() => document.querySelectorAll("#grid .card").forEach((c) => c._place && c._place()))
      .observe($("#grid"));
  }
}

async function init() {
  wire();
  try { S.config = await api("GET", "/api/config"); } catch (_) { /* keep defaults */ }
  try { await loadPets(); } catch (e) { toast(e.message, "error"); }
  loadRefs().catch(() => {});
  loadAlbumRow().catch(() => {});
  loadNegatives().catch(() => {});
  renderMid();
  pollStatus();
  api("GET", "/api/health").then((hl) => showHealth(hl.error || "")).catch(() => {});
}

init();
