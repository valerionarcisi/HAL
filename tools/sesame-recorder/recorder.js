// Records each Sesame call into one stereo file: left channel = microphone, right = Sesame's voice.
// Runs in the page (MAIN world) because it must wrap getUserMedia and RTCPeerConnection before the app uses them.
// Nothing leaves the computer: the file is saved to Downloads, where a local script transcribes it.
(() => {
  "use strict";
  const MIN_SECONDS = 20;
  const log = (...args) => console.debug("[sesame-recorder]", ...args);
  let micStream = null;
  let voice = "sesame";
  let call = null;

  document.addEventListener("click", (event) => {
    const text = (event.target && event.target.closest && event.target.closest("button, a, div")?.textContent) || "";
    const match = text.match(/\b(Maya|Miles)\b/);
    if (match) voice = match[1].toLowerCase();
  }, true);

  const originalGetUserMedia = navigator.mediaDevices && navigator.mediaDevices.getUserMedia;
  if (originalGetUserMedia) {
    navigator.mediaDevices.getUserMedia = async function (constraints) {
      const stream = await originalGetUserMedia.call(this, constraints);
      if (stream.getAudioTracks().length) {
        micStream = stream;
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
    recorder.onstop = () => {
      context.close();
      const seconds = (Date.now() - startedAt.getTime()) / 1000;
      if (seconds < MIN_SECONDS) return log("call too short, not saved");
      const link = document.createElement("a");
      link.href = URL.createObjectURL(new Blob(chunks, { type: mimeType }));
      link.download = `sesame_${stamp(startedAt)}_${voice}.webm`;
      document.documentElement.appendChild(link);
      link.click();
      link.remove();
      setTimeout(() => URL.revokeObjectURL(link.href), 60000);
      log("saved", link.download);
    };
    recorder.start(1000);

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
    log("recording");
    return current;
  }

  const NativePeerConnection = window.RTCPeerConnection;
  if (!NativePeerConnection) return;
  class RecordingPeerConnection extends NativePeerConnection {
    constructor(...args) {
      super(...args);
      this.addEventListener("track", (event) => {
        if (event.track.kind !== "audio") return;
        if (!call) call = startCall();
        call.addRemote(event.streams[0] || new MediaStream([event.track]));
        const owner = call;
        event.track.addEventListener("ended", () => owner.stop());
      });
      const finish = () => {
        if (["closed", "failed"].includes(this.connectionState) || this.signalingState === "closed") call && call.stop();
      };
      this.addEventListener("connectionstatechange", finish);
      this.addEventListener("signalingstatechange", finish);
    }
    close() {
      if (call) call.stop();
      return super.close();
    }
  }
  window.RTCPeerConnection = RecordingPeerConnection;
})();
