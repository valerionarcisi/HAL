// Records each Sesame or Nuance Labs call into one stereo file: left channel = microphone, right = the AI voice.
// Runs in the page (MAIN world) because it must wrap getUserMedia and RTCPeerConnection before the app uses them.
// Nothing leaves the computer: the file is saved to Downloads, where a local script transcribes it.
(() => {
  "use strict";
  const MIN_SECONDS = 20;
  // Last steps kept in localStorage (no audio, no text): lets a failed recording be diagnosed afterwards.
  const log = (...args) => {
    const line = `${new Date().toISOString()} ${args.join(" ")}`;
    console.info("[sesame-recorder]", line);
    try {
      const lines = JSON.parse(localStorage.getItem("sesameRecorderLog") || "[]").slice(-49);
      lines.push(line);
      localStorage.setItem("sesameRecorderLog", JSON.stringify(lines));
    } catch (e) { /* storage full or blocked: logging is best effort */ }
  };
  let badge = null;
  const showBadge = (text, color) => {
    if (!document.body) return;
    if (!badge) {
      badge = document.createElement("div");
      badge.style.cssText = "position:fixed;top:12px;left:50%;transform:translateX(-50%);z-index:2147483647;" +
        "padding:4px 10px;border-radius:12px;font:600 12px system-ui;color:#fff;pointer-events:none";
      document.body.appendChild(badge);
    }
    badge.textContent = text;
    badge.style.background = color;
    badge.style.display = text ? "block" : "none";
  };
  log("loaded in", location.href.split("?")[0], window === window.top ? "top" : "frame");
  let micStream = null;
  const site = location.hostname === "app.nuancelabs.ai" ? "nuance" : "sesame";
  let voice = site;
  // The call screen names only the voice you are talking to; the home page names both.
  const voiceOnScreen = () => {
    const text = (document.body && document.body.innerText) || "";
    const found = ["Maya", "Miles"].filter((name) => new RegExp(`\\b${name}\\b`).test(text));
    return found.length === 1 ? found[0].toLowerCase() : null;
  };
  let call = null;

  // Nuance shows one face at a time: the stage button and the line under it name it, and the app
  // keeps the picked face's key in localStorage, which outlives the swap to the call screen.
  const nuanceVoice = () => {
    const stage = document.getElementById("home-stage");
    const match = /conversation with (\w+)/.exec((stage && stage.getAttribute("aria-label")) || "") ||
      /connect with (\w+)\./.exec((document.body && document.body.innerText) || "");
    if (match) return match[1].toLowerCase();
    try {
      const key = localStorage.getItem("nuance:face") || "";
      return /^[a-z]+$/.test(key) && key !== "random" ? key : null;
    } catch (e) { return null; }
  };
  const rememberNuanceVoice = () => {
    if (call) return;
    const found = nuanceVoice();
    if (found && found !== voice) {
      voice = found;
      log("voice", voice);
    }
  };

  // The app starts the call on press and swaps the screen, so a later "click" may never come.
  // Walk up from the pressed element to the first one that names exactly one voice.
  const rememberVoice = (event) => {
    if (call) return;
    for (let el = event.target; el && el !== document.body; el = el.parentElement) {
      const names = ["Maya", "Miles"].filter((name) => (el.textContent || "").includes(name));
      if (names.length === 1) {
        voice = names[0].toLowerCase();
        log("voice", voice);
        return;
      }
      if (names.length > 1) break;
    }
    // Pressed on the card but off its label: the card is half of a box holding both voices,
    // so take the label nearest to the pointer.
    if (event.clientX === undefined) return;
    let best = null;
    for (const label of document.querySelectorAll("p")) {
      const name = (label.textContent || "").trim();
      if (!/^(Maya|Miles)$/.test(name)) continue;
      const box = label.getBoundingClientRect();
      const distance = Math.hypot(event.clientX - (box.left + box.width / 2), event.clientY - (box.top + box.height / 2));
      if (!best || distance < best.distance) best = { name, distance };
    }
    if (best && best.distance < 400) {
      voice = best.name.toLowerCase();
      log("voice", voice);
    }
  };
  for (const type of ["pointerdown", "keydown"]) {
    document.addEventListener(type, site === "nuance" ? rememberNuanceVoice : rememberVoice, true);
  }

  const originalGetUserMedia = navigator.mediaDevices && navigator.mediaDevices.getUserMedia;
  if (originalGetUserMedia) {
    navigator.mediaDevices.getUserMedia = async function (constraints) {
      const stream = await originalGetUserMedia.call(this, constraints);
      if (stream.getAudioTracks().length) {
        micStream = stream;
        log("microphone captured");
        if (call) call.addMic(stream);
      }
      return stream;
    };
  }

  function stamp(date) {
    const pad = (n) => String(n).padStart(2, "0");
    return `${date.getFullYear()}-${pad(date.getMonth() + 1)}-${pad(date.getDate())}_${pad(date.getHours())}${pad(date.getMinutes())}${pad(date.getSeconds())}`;
  }

  function startCall() {
    const context = new AudioContext();
    const merger = context.createChannelMerger(2);
    const destination = context.createMediaStreamDestination();
    destination.channelCount = 2;
    merger.connect(destination);
    const mimeType = "audio/webm;codecs=opus";
    const recorder = new MediaRecorder(destination.stream, { mimeType, audioBitsPerSecond: 96000 });
    const chunks = [];
    const startedAt = new Date();
    const sources = new Set();
    let stopped = false;
    recorder.ondataavailable = (event) => event.data.size && chunks.push(event.data);
    recorder.onerror = (event) => log("recorder error", event.error && event.error.name);
    if (site === "nuance") rememberNuanceVoice();
    const voiceTimer = site === "sesame" ? setInterval(() => { voice = voiceOnScreen() || voice; }, 2000) : null;
    recorder.onstop = () => {
      clearInterval(voiceTimer);
      context.close();
      const seconds = (Date.now() - startedAt.getTime()) / 1000;
      const bytes = chunks.reduce((sum, chunk) => sum + chunk.size, 0);
      log("stopped after", Math.round(seconds), "s,", bytes, "bytes");
      if (seconds < MIN_SECONDS) {
        showBadge("");
        return log("call too short, not saved");
      }
      const link = document.createElement("a");
      link.href = URL.createObjectURL(new Blob(chunks, { type: mimeType }));
      link.download = `${site}_${stamp(startedAt)}_${voice}.webm`;
      document.documentElement.appendChild(link);
      link.click();
      link.remove();
      setTimeout(() => URL.revokeObjectURL(link.href), 60000);
      log("saved", link.download);
      showBadge("✓ Salvata per la trascrizione", "#2e7d32");
      setTimeout(() => showBadge(""), 6000);
    };
    if (context.state !== "running") context.resume().catch((e) => log("audio context", e.name));
    recorder.start(1000);
    showBadge("● REC", "#c62828");

    const connect = (stream, channel) => {
      const track = stream.getAudioTracks()[0];
      if (!track || sources.has(track.id)) return;
      sources.add(track.id);
      const source = context.createMediaStreamSource(new MediaStream([track]));
      const mono = context.createGain();
      mono.channelCount = 1;
      mono.channelCountMode = "explicit";
      source.connect(mono).connect(merger, 0, channel);
    };
    const current = {
      addMic: (stream) => connect(stream, 0),
      addRemote: (stream) => connect(stream, 1),
      stop: () => {
        if (stopped) return;
        stopped = true;
        call = null;
        if (recorder.state !== "inactive") recorder.stop();
      },
    };
    if (micStream) current.addMic(micStream);
    log("recording started");
    return current;
  }

  window.addEventListener("pagehide", () => call && call.stop());

  const NativePeerConnection = window.RTCPeerConnection;
  if (!NativePeerConnection) return;
  class RecordingPeerConnection extends NativePeerConnection {
    constructor(...args) {
      super(...args);
      this.addEventListener("track", (event) => {
        log("remote track", event.track.kind);
        if (event.track.kind !== "audio") return;
        if (!call) call = startCall();
        call.addRemote(event.streams[0] || new MediaStream([event.track]));
        const owner = call;
        event.track.addEventListener("ended", () => owner.stop());
      });
      log("peer connection created");
      let dropTimer = null;
      const finish = () => {
        log("state", this.connectionState, this.iceConnectionState, this.signalingState);
        clearTimeout(dropTimer);
        if (!this.remoteDescription) return;
        if (["closed", "failed"].includes(this.connectionState) || this.signalingState === "closed") {
          if (call) call.stop();
        } else if (this.connectionState === "disconnected" || this.iceConnectionState === "disconnected") {
          // A hang-up often only shows up as a connection that never comes back.
          dropTimer = setTimeout(() => call && call.stop(), 5000);
        }
      };
      this.addEventListener("connectionstatechange", finish);
      this.addEventListener("iceconnectionstatechange", finish);
      this.addEventListener("signalingstatechange", finish);
    }
    // Only a connection that reached the server can end the call: Nuance's LiveKit opens and
    // closes a throwaway one to probe the network while the call is starting.
    close() {
      if (call && this.remoteDescription) call.stop();
      return super.close();
    }
  }
  window.RTCPeerConnection = RecordingPeerConnection;
})();
