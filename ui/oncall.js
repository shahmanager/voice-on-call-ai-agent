/* AI On-Call Engineer — the Call Simulator.
 *
 * Self-contained (no bundler, no imports), matching the other Vantage desks. The server sends
 * a strict CSP (script-src 'self'), so this is an external module and every value reaches the
 * DOM through textContent — never innerHTML. A customer's words containing markup stay text.
 *
 * The same session token as the other screens (sessionStorage), so a login on the renewal desk
 * carries here and dies with the tab.
 */

const TOKEN_KEY = "vantage.renew.token";
const state = { token: sessionStorage.getItem(TOKEN_KEY) || "", user: null, busy: false };

const el = (id) => document.getElementById(id);

function node(tag, cls = "", text = "") {
  const created = document.createElement(tag);
  if (cls) created.className = cls;
  if (text !== "") created.textContent = String(text);
  return created;
}

/* ------------------------------------------------------------------ transport */

async function api(path, payload) {
  const options = {
    method: payload === undefined ? "GET" : "POST",
    headers: { "Content-Type": "application/json" },
  };
  if (state.token) options.headers.Authorization = `Bearer ${state.token}`;
  if (payload !== undefined) options.body = JSON.stringify(payload);

  let response;
  try {
    response = await fetch(path, options);
  } catch {
    throw new Error(`Cannot reach the server at ${location.origin}. Is it running?`);
  }

  const body = await response.json().catch(() => ({}));
  const serverMessage = body?.error?.message;

  if (response.status === 401) {
    if (path === "/api/v1/auth/login") throw new Error(serverMessage || "Invalid username or password.");
    signOut();
    throw new Error(serverMessage || "Session expired. Sign in again.");
  }
  if (response.status === 403) throw new Error(serverMessage || "Your role does not permit that action.");
  if (response.status === 404 && body?.error?.code === "MODULE_DISABLED") {
    throw new Error("The On-Call module is not enabled on this deployment.");
  }
  if (!response.ok) throw new Error(serverMessage || `Request failed (${response.status}).`);
  return body.data;
}

/* ------------------------------------------------------------------ auth */

async function signIn(username, password) {
  const data = await api("/api/v1/auth/login", { username, password });
  state.token = data.token;
  state.user = data;
  sessionStorage.setItem(TOKEN_KEY, data.token);
  return data;
}

function signOut() {
  state.token = "";
  state.user = null;
  sessionStorage.removeItem(TOKEN_KEY);
  el("desk-view").hidden = true;
  el("login-view").hidden = false;
}

function banner(message) {
  const b = el("banner");
  b.textContent = message || "";
  b.hidden = !message;
}

/* ------------------------------------------------------------------ knowledge base */

async function loadStatus() {
  const status = await api("/api/v1/oncall/status");

  const provider = status.provider || {};
  el("provider").textContent = provider.configured
    ? `model: ${provider.model}`
    : "no model configured — deterministic answers";

  const knowledge = status.knowledge || {};
  const stats = el("kb-stats");
  stats.textContent = "";
  stats.appendChild(node("div", "", `${knowledge.documents || 0} document(s) · ${knowledge.chunks || 0} passages`));
  stats.appendChild(node("div", "oc-muted oc-small", knowledge.note || ""));

  const docs = el("kb-docs");
  docs.textContent = "";
  for (const doc of status.documents || []) {
    docs.appendChild(node("div", "oc-kb__doc",
      `${doc.device_family} · ${doc.doc_title} (${doc.chunk_count})`));
  }
  el("seed-btn").disabled = (knowledge.documents || 0) > 0;
}

async function seed() {
  await api("/api/v1/oncall/seed", {});
  await loadStatus();
  banner("Demo manual ingested. Ask the agent something.");
}

/* ------------------------------------------------------------------ conversation */

function emptyHint() {
  const t = el("transcript");
  if (!t.children.length) t.appendChild(node("p", "oc-empty", "No calls yet — ask something below."));
}

function addBubble(kind, text, meta) {
  const t = el("transcript");
  const hint = t.querySelector(".oc-empty");
  if (hint) hint.remove();

  const bubble = node("div", `oc-bubble oc-bubble--${kind}`);
  bubble.appendChild(node("div", "", text));

  if (meta) {
    const line = node("div", "oc-cite");
    for (const badge of meta.badges || []) {
      line.appendChild(node("span", `oc-badge oc-badge--${badge.kind}`, badge.text));
    }
    if (meta.cite) line.appendChild(node("span", "", meta.cite));
    bubble.appendChild(line);
  }
  t.appendChild(bubble);
  t.scrollTop = t.scrollHeight;
}

async function ask(utterance) {
  utterance = (utterance || "").trim();
  if (!utterance || state.busy) return;

  state.busy = true;
  el("ask-btn").disabled = true;
  addBubble("caller", utterance);
  el("utterance").value = "";

  const thinking = node("div", "oc-bubble oc-bubble--agent oc-muted", "…");
  el("transcript").appendChild(thinking);

  try {
    const result = await api("/api/v1/oncall/turn", {
      utterance,
      device_model: el("device-model").value.trim(),
      device_family: el("device-family").value.trim(),
      call_id: "sim",
    });
    const mode = result.reasoning?.synthesis_mode || "deterministic";
    const top = (result.retrieval?.results || [])[0];
    const badges = [{ kind: mode === "model" ? "model" : "deterministic", text: mode }];
    const cite = top?.citation ? `— ${top.citation}` : "";

    // Speak it with real Bulbul (and translate to the chosen language). Text stays visible even
    // if voice fails, so the demo never goes silent-and-blank.
    let shownText = result.reply, audio = null;
    if (el("speak-replies").checked) {
      try {
        const tts = await api("/api/v1/oncall/tts", { text: result.reply, language: el("lang").value });
        shownText = tts.spoken_text || result.reply;
        audio = tts.audio_b64;
      } catch (e) { banner("Voice unavailable: " + e.message); }
    }
    thinking.remove();
    addBubble("agent", shownText, { badges, cite });
    if (audio) playAudio(audio);
  } catch (error) {
    thinking.remove();
    addBubble("error", `⚠ ${error.message}`);
  } finally {
    state.busy = false;
    el("ask-btn").disabled = false;
    el("utterance").focus();
  }
}

/* ------------------------------------------------------------------ voice (browser Web Speech API)
 *
 * A real spoken loop for the demo, using only the browser's built-in speech — no telephony,
 * no GPU, no extra keys. Production voice is VEXYL-STT/TTS + Pipecat on the deployment box;
 * this is the same brain, spoken through the laptop. Requires localhost or HTTPS (we are on
 * localhost) and a Chromium browser for recognition. */

/* Real recording → /voice-turn → play the Bulbul reply. We record raw PCM and encode WAV
 * ourselves rather than use MediaRecorder's webm/opus, because WAV is the format we verified
 * Saaras accepts. Press the mic to start, press again to stop and send. */

const rec = { ctx: null, stream: null, source: null, proc: null, chunks: [], on: false };
// Every spoken reply goes through real Bulbul via the server (/tts or /voice-turn) — the
// browser's own speech synthesizer was robotic and non-Indian, so it is gone entirely.

function encodeWav(samples, sampleRate) {
  const buffer = new ArrayBuffer(44 + samples.length * 2);
  const view = new DataView(buffer);
  const writeStr = (offset, str) => { for (let i = 0; i < str.length; i++) view.setUint8(offset + i, str.charCodeAt(i)); };
  writeStr(0, "RIFF"); view.setUint32(4, 36 + samples.length * 2, true); writeStr(8, "WAVE");
  writeStr(12, "fmt "); view.setUint32(16, 16, true); view.setUint16(20, 1, true);
  view.setUint16(22, 1, true); view.setUint32(24, sampleRate, true);
  view.setUint32(28, sampleRate * 2, true); view.setUint16(32, 2, true); view.setUint16(34, 16, true);
  writeStr(36, "data"); view.setUint32(40, samples.length * 2, true);
  let offset = 44;
  for (let i = 0; i < samples.length; i++) {
    const s = Math.max(-1, Math.min(1, samples[i]));
    view.setInt16(offset, s < 0 ? s * 0x8000 : s * 0x7fff, true);
    offset += 2;
  }
  return buffer;
}

function toBase64(buffer) {
  let binary = "";
  const bytes = new Uint8Array(buffer);
  for (let i = 0; i < bytes.length; i += 0x8000) {
    binary += String.fromCharCode.apply(null, bytes.subarray(i, i + 0x8000));
  }
  return btoa(binary);
}

function playAudio(b64) {
  try { new Audio("data:audio/wav;base64," + b64).play(); } catch { /* autoplay may be blocked */ }
}

async function startRecording() {
  if (!navigator.mediaDevices || !navigator.mediaDevices.getUserMedia) {
    throw new Error("microphone needs a secure page — open http://localhost:8766 in Chrome (not an IP address)");
  }
  rec.stream = await navigator.mediaDevices.getUserMedia({ audio: true });
  rec.ctx = new (window.AudioContext || window.webkitAudioContext)();
  rec.source = rec.ctx.createMediaStreamSource(rec.stream);
  rec.proc = rec.ctx.createScriptProcessor(4096, 1, 1);
  rec.chunks = [];
  rec.on = true;
  rec.proc.addEventListener("audioprocess", (event) => {
    if (rec.on) rec.chunks.push(new Float32Array(event.inputBuffer.getChannelData(0)));
  });
  rec.source.connect(rec.proc);
  rec.proc.connect(rec.ctx.destination);   // silent (we never write output) — no feedback
  el("mic-btn").textContent = "● Stop & send";
  banner("Recording — press again to send.");
}

function stopRecording() {
  rec.on = false;
  try { rec.proc.disconnect(); rec.source.disconnect(); rec.stream.getTracks().forEach((t) => t.stop()); } catch { /* */ }
  const rate = rec.ctx.sampleRate;
  const total = rec.chunks.reduce((n, c) => n + c.length, 0);
  const pcm = new Float32Array(total);
  let offset = 0;
  for (const chunk of rec.chunks) { pcm.set(chunk, offset); offset += chunk.length; }
  try { rec.ctx.close(); } catch { /* */ }
  el("mic-btn").textContent = "🎤 Speak";
  banner("");
  return total ? encodeWav(pcm, rate) : null;
}

function toggleMic() {
  if (rec.on) {
    const wav = stopRecording();
    if (wav) voiceTurn(wav); else banner("No audio captured — try again.");
  } else {
    startRecording().catch((e) => banner(`Mic blocked: ${e.message}. Use Chrome and allow the microphone.`));
  }
}

async function voiceTurn(wavBuffer) {
  if (state.busy) return;
  state.busy = true;
  el("mic-btn").disabled = true;
  el("ask-btn").disabled = true;
  const thinking = node("div", "oc-bubble oc-bubble--agent oc-muted", "… transcribing and answering");
  el("transcript").appendChild(thinking);
  try {
    const result = await api("/api/v1/oncall/voice-turn", {
      audio_b64: toBase64(wavBuffer),
      language: el("lang").value,
      content_type: "audio/wav",
      device_model: el("device-model").value.trim(),
      device_family: el("device-family").value.trim(),
      call_id: "sim",
    });
    thinking.remove();
    addBubble("caller", result.transcript || "(couldn't make that out)");
    const mode = result.reasoning?.synthesis_mode || "deterministic";
    const top = (result.retrieval?.results || [])[0];
    addBubble("agent", result.spoken_text || result.reply, {
      badges: [{ kind: mode === "model" ? "model" : "deterministic", text: mode }],
      cite: top?.citation ? `— ${top.citation}` : "",
    });
    if (result.audio_b64) playAudio(result.audio_b64);   // real Bulbul, spoken back
  } catch (error) {
    thinking.remove();
    addBubble("error", `⚠ ${error.message}`);
  } finally {
    state.busy = false;
    el("mic-btn").disabled = false;
    el("ask-btn").disabled = false;
  }
}

const QUICK = [
  "hi",
  "the print is coming out faded",
  "which cartridge should I use for plastic",
  "the screen says cartridge not detected",
];

function wireQuick() {
  const box = el("quick");
  for (const phrase of QUICK) {
    const b = node("button", "", phrase);
    b.type = "button";
    b.addEventListener("click", () => ask(phrase));
    box.appendChild(b);
  }
}

/* ------------------------------------------------------------------ boot */

async function enterDesk() {
  el("login-view").hidden = true;
  el("desk-view").hidden = false;
  emptyHint();
  await loadStatus();
  el("utterance").focus();
}

function boot() {
  wireQuick();

  el("login-form").addEventListener("submit", async (event) => {
    event.preventDefault();
    banner("");
    try {
      await signIn(el("login-user").value.trim(), el("login-pass").value);
      await enterDesk();
    } catch (error) {
      banner(error.message);
    }
  });

  el("ask-form").addEventListener("submit", (event) => {
    event.preventDefault();
    ask(el("utterance").value);
  });

  el("seed-btn").addEventListener("click", () => seed().catch((e) => banner(e.message)));
  el("mic-btn").addEventListener("click", toggleMic);
  el("signout").addEventListener("click", signOut);

  if (state.token) {
    enterDesk().catch((error) => { signOut(); banner(error.message); });
  }
}

boot();
