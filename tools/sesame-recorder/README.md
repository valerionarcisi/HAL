# Sesame & Nuance recorder

Chrome extension (unpacked, Manifest V3) that records voice calls with AI voices and leaves them for a local transcriber. Nothing is uploaded.

Sites: `app.sesame.com` (Maya, Miles) and `app.nuancelabs.ai` (Emma, Nora).

## How it works

- `recorder.js` runs in the page (`world: MAIN`, `document_start`) and wraps `getUserMedia` and `RTCPeerConnection` before the app's code loads. Both sites carry the AI voice as a WebRTC audio track (Nuance through LiveKit).
- A call starts on the first remote audio track and ends when that connection closes, fails or stays disconnected for 5 s, or the page is left. Only a connection with a remote description can end a call: Nuance's LiveKit opens and closes a throwaway one to probe the network while the call starts.
- The recording is one stereo Opus file, left = microphone, right = AI voice, downloaded as `<site>_YYYY-MM-DD_HHMMSS_<voice>.webm` (for example `sesame_2026-12-12_153000_maya.webm`, `nuance_2026-12-18_101500_emma.webm`). Calls under 20 s are dropped. A badge shows `● REC` during the call and `✓ Salvata per la trascrizione` once the file is saved.
- Naming the voice: on Sesame, from the card you press and from the call screen; on Nuance, from the line «…connect with Emma.» on the home page, else the `nuance:face` key the app keeps in `localStorage`. When none of these names it, the voice part is the site name (`sesame`, `nuance`).
- Diagnostics (no audio, no text): `JSON.parse(localStorage.sesameRecorderLog)` in the site's console.

## Transcription

`tools/sesame_trascrivi.py`, started by the `me.valerionarcisi.sesame-trascrivi` LaunchAgent whenever Downloads changes, moves these files into the inbox, transcribes each side with whisper.cpp and writes `YYYY-MM-DD HH.MM - <Voice>.md`. Nuance transcripts are titled «Conversazione con Emma (Nuance Labs)». The recording is deleted once its transcript is written.

## Reload after a change

`chrome://extensions` → the recorder's card → the ↻ reload button, then reload the call site's open tabs.
