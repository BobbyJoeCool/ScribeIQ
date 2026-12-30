# ScribeIQ

Record a call from Zoom, a browser, or any other app and get a speaker-labeled transcript, on your Mac. Recording and transcription run locally on Apple Silicon, and by default audio is never uploaded: the only network use is downloading the models the first time. When you'd rather have speed or accuracy, you can choose to send a recording or a file to Groq, Gemini, [ElevenLabs](https://elevenlabs.io/speech-to-text) or Deepgram instead, through a self-hosted [HailIQ](https://github.com/BobbyJoeCool/HailIQ) gateway (optional).

![Recording a call: live timer and level meters for your mic and the other side](docs/screenshots/recording.png)

The saved transcript reads like this:

```text
[00:00:02] Me:
Thanks for making time today. Did you get a chance to look at the draft?

[00:00:06] Dave:
I did. Most of it looks good, I just had questions about the timeline.

[00:02:41] (recording paused for 1m 12s)

[00:02:43] Me:
Okay, back. So for the timeline...
```

## Status

| | |
|---|---|
| **Implemented** | Two-track call recording (mic + one app or all system audio) through a Swift ScreenCaptureKit helper; pause and resume with markers; on-device MLX Whisper transcription after recording; pyannote speaker labels on group calls; click-to-rename speakers; History; transcription of existing audio files or links; optional Groq, Gemini, ElevenLabs and Deepgram engines for calls and files, through HailIQ; `.json`, `.txt` and `.md` output. |
| **Tested** | Python unit and API tests (`python -m unittest discover tests`) for the `scribeiq` package, the command line and every endpoint; Vitest + Testing Library tests for every front-end component (`cd frontend && npm test`); Playwright end-to-end tests for every screen and flow (`cd frontend && npm run test:e2e`). All of them use a fake recorder and stubbed transcription. Recording itself is checked by hand on macOS. |
| **Planned** | Nothing scheduled; v1.3.0 is stable. Known limits are listed under [Limitations](#limitations). |

## How it works

Most transcription tools record one mixed audio stream and then guess who said what. ScribeIQ records **your microphone and the call as two separate, synced tracks**, so your lines are labeled by which track they came from rather than by guessing. Speaker identification only runs on the other side of the call, and only when more than one person is on it.

```mermaid
flowchart LR
    UI[React UI<br/>native window via pywebview] -- REST + WebSocket --> API[FastAPI<br/>127.0.0.1 only]
    API --> CORE[scribeiq package<br/>pipeline · calls · transcripts]
    API -- stdin commands --> REC[Native recorder<br/>Swift + ScreenCaptureKit]
    REC -- status + levels --> API
    REC --> ME[name_me.wav]
    REC --> THEM[name_them.wav]
    ME --> W1[Whisper<br/>MLX, on-device]
    THEM --> W2[Whisper<br/>MLX, on-device]
    THEM -. group calls only .-> D[pyannote<br/>speaker ID]
    W1 --> M[Merge by timestamp]
    W2 --> M
    D --> M
    M --> OUT[Transcript<br/>.json + .txt + .md]
```

- **Interface:** a React + TypeScript front end (built with Vite) in its own native window. It talks to a local FastAPI server that wraps the `scribeiq` package: REST for actions, and a WebSocket that pushes the timer, level meters, and job progress five times a second. The server owns the recording state machine, so the buttons are enabled by the server, not by rules duplicated in the browser.
- **Capture:** a small Swift helper uses Apple's ScreenCaptureKit to record the mic and one chosen app's audio (or all system audio) in one stream, so both tracks share a clock. No BlackHole or virtual audio devices. Gaps are filled with silence so the two files stay aligned sample-for-sample.
- **Control:** the server runs the helper as a subprocess and talks to it over stdin/stdout (`pause`, `resume`, `stop` / `READY`, `LEVEL`, `SAVED`). If the app crashes, the helper sees its input close, saves, and exits, so it can never keep recording in the background.
- **Transcription:** [MLX Whisper](https://github.com/ml-explore/mlx-examples/tree/main/whisper) `large-v3`, Metal-accelerated on Apple Silicon. Each call track is mostly silence, so long silent stretches are skipped to stop Whisper from inventing text.
- **Speakers:** [pyannote.audio](https://github.com/pyannote/pyannote-audio) splits the other side into Speaker 1, Speaker 2, … for group calls. Click a name in the transcript to rename that speaker everywhere.
- **Storage:** each transcript is saved as `.json` (the source of truth) plus `.txt` and `.md` copies regenerated from it, so renames and the History list work on transcripts from earlier sessions too.

It also transcribes ordinary audio files or links, with optional speaker labels. Calls and files can go to a cloud engine instead (Groq, Gemini, ElevenLabs or Deepgram) through HailIQ (`scribeiq/hailiq.py`, see [Cloud engines](#cloud-engines-through-hailiq-optional)). A cloud transcript comes back as the same segments the local engine produces, so merging, saving, renaming and History work the same.

## Screenshots

**A finished call.** Each speaker gets a color; click a name to rename that person everywhere, including the saved files. Pauses are marked where they happened.

![Transcript of a three-person call with named speakers and a pause marker](docs/screenshots/transcript.png)

**Before recording.** Pick the app the call is in (Zoom, a browser, Teams…) or all system audio.

![The Record tab before starting, with the app picker and session settings](docs/screenshots/record-idle.png)

**History.** Every transcript, newest first, ready to reopen, rename, download, or delete.

![The History tab with a call transcript open](docs/screenshots/history.png)

**Transcribe a file.** Drop in an audio file or paste a link, with optional speaker labels. Transcribe it on-device, or pick a cloud engine when HailIQ is set up.

![The Transcribe a file tab with the engine picker and a finished two-speaker transcript](docs/screenshots/file-tab.png)

## Features

- Record the other side from any running app (Zoom, Teams, a browser running Google Meet, …) or all system audio
- Record, pause, resume, and stop a call; both tracks stay in sync across pauses
- Live level meters for your mic and the call, so you know both are coming through
- Pauses are marked in the transcript
- Click a speaker's name to rename them everywhere, including the saved files
- History of every transcript: reopen, rename, download, or delete (deleted files go to the Trash)
- Light and dark mode, following the system
- One-on-one calls need no account or token at all
- Transcripts saved as plain text and Markdown (plus JSON), never overwriting earlier ones
- File and URL transcription, from the UI or the command line
- Optional cloud engines through HailIQ, for calls and files: Groq and Gemini (free tiers), ElevenLabs and Deepgram (account credit), with **Use Local instead** when one fails

## Requirements

- Apple Silicon Mac, macOS 15 or later (developed on macOS 27, M2, 24 GB)
- Python 3.12+ and [ffmpeg](https://ffmpeg.org/) (`brew install ffmpeg`)
- [Node.js](https://nodejs.org/) 20+ to build the interface (`brew install node`)
- Xcode command line tools, to build the recorder (`xcode-select --install`)
- About 10 GB free for the `large-v3` model (or use `turbo`, about 1.6 GB)

## Setup

```bash
git clone https://github.com/BobbyJoeCool/ScribeIQ.git
cd ScribeIQ
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
./recorder/build.sh
(cd frontend && npm install && npm run build)
cp .env.example .env
```

The built interface (`frontend/dist`) isn't committed: it's generated output, and keeping it out of git keeps the history readable. The trade-off is that Node is needed once, to build it. `python app.py` tells you if the build is missing.

### Hugging Face token (only for group calls and multi-speaker files)

1. Create a free account at <https://huggingface.co/join>.
2. Accept the model terms at <https://huggingface.co/pyannote/speaker-diarization-3.1>.
3. Create a read token at <https://huggingface.co/settings/tokens>.
4. Put it in `.env` as `HF_TOKEN=hf_...`.

### Cloud engines through HailIQ (optional)

Everything above runs on this Mac. For speed or accuracy, ScribeIQ can also send a recording or a file to a cloud engine, through [HailIQ](https://github.com/BobbyJoeCool/HailIQ), a self-hosted AI gateway. HailIQ holds the provider keys, applies its own key rules, and checks credits, so ScribeIQ only needs HailIQ's address and a key:

1. On the HailIQ server, create a key for ScribeIQ. Mode `free` and privacy `open` cover Groq, Gemini and ElevenLabs. HailIQ counts Deepgram as a paid model, so to use it, also allow paid use on the key (a small monthly budget for the app keeps it in check). ScribeIQ asks for a paid model only when Deepgram is picked.

   ScribeIQ uses four aliases from the `transcription:` section of HailIQ's `config/models.yaml`: `whisper`, `scribe`, `nova` and `gemini-transcribe`. HailIQ's example config has the first three; add the last one for Gemini:

   ```yaml
   gemini-transcribe:
     - { model: gemini/gemini-transcribe-1, tier: free, credential: gemini_free, capabilities: [diarization] }
   ```

2. Put it in `.env` as `HAILIQ_KEY=...`, plus `HAILIQ_URL=...` if HailIQ isn't at `http://voyager:8080/v1`, and restart ScribeIQ.

An **Engine** picker then appears on both tabs:

| Engine | Where the audio goes | Speakers | Good for |
|---|---|---|---|
| **Local** (default) | Nowhere: stays on this Mac | pyannote, on this Mac | Anything private |
| **Groq** | Groq's hosted Whisper, through HailIQ (free tier) | pyannote, on this Mac (needs `HF_TOKEN`) | Speed |
| **Gemini** | Google's Gemini Transcribe, through HailIQ (free tier) | Gemini up to 15 minutes; pyannote on this Mac for longer audio (needs `HF_TOKEN`) | A second free option |
| **ElevenLabs** | ElevenLabs Scribe, through HailIQ | ElevenLabs labels them (no `HF_TOKEN`) | Accuracy; uses the month's ElevenLabs credits |
| **Deepgram** | Deepgram Nova, through HailIQ | Deepgram labels them (no `HF_TOKEN`) | Speaker labels without `HF_TOKEN`; uses the Deepgram account's credit |

ScribeIQ compresses the audio (mono Opus, 24 kbps) before sending it. HailIQ takes 25 MB per upload, about 2 h 15 min of audio: a longer file goes to Groq in parts that are stitched back together, while ElevenLabs and Deepgram refuse it (their speaker numbers would restart in every part), so use Local, Groq or Gemini for those. Gemini takes up to an hour per upload, so longer audio goes in parts too, about a minute apart to stay inside the free tier. On a call sent to Groq or Gemini, long silences on each track are cut out first, because these models can invent text in silence, and the timestamps are mapped back afterwards.

If a cloud engine fails in a way Local can fix (HailIQ unreachable, out of ElevenLabs credits, the provider down), ScribeIQ says why and offers **Use Local instead**. Nothing reruns on its own. ElevenLabs' free plan is for non-commercial use only, and its terms let it train on uploads unless the account opts out. Google may use audio sent to Gemini's free tier to improve its products. A cloud engine sends the audio off your Mac, so check that you're allowed to upload it (for example, work recordings).

### macOS permissions

The first time you record, macOS asks for **Screen & System Audio Recording** (needed to capture call audio) and **Microphone** access. These are granted to the app you launch ScribeIQ from, such as Terminal or VS Code. Listing running apps for the picker needs no permission. After allowing Screen Recording, quit and reopen that app.

## Usage

```bash
source .venv/bin/activate
python app.py              # opens the ScribeIQ window
python app.py --browser    # or use your default browser instead
```

**Record a call**

1. Put on headphones. Without them, the other side plays through your speakers into your mic track.
2. Start the call. In **Record the other side from**, pick the app the call is in (it defaults to Zoom when Zoom is running), or **All system audio**. Click ↻ if you opened the app after ScribeIQ.
3. Click **Record** and check that both level meters move.
4. Use **Pause** / **Resume** as needed, and **Stop** when the call ends. Stop saves the two tracks to `Outputs/recordings`.
5. Set how many people were on the other end (and the **Engine**, if HailIQ is set up), then click **Finish**. Locally, expect a few minutes per hour of audio.
6. Click a speaker's name to rename them (`Speaker 1` → `Dave`). Transcripts are saved to `Outputs/transcripts`.

Closing the window while recording or transcribing asks first. A recording in progress is saved before ScribeIQ quits.

**Transcribe a file:** drop an audio file on the **Transcribe a file** tab, or paste a direct link to one. If HailIQ is set up, pick **Local**, **Groq**, **Gemini**, **ElevenLabs** or **Deepgram** under **Engine**; the choice is remembered for both tabs. Or use the command line:

```bash
python transcribe.py interview.m4a --speakers 2
python transcribe.py --me call_me.wav --them call_them.wav --their-count 3
python transcribe.py interview.m4a --engine groq    # or gemini, elevenlabs, deepgram; through HailIQ
```

**History** lists every transcript, newest first, including ones made from the command line. Delete moves a transcript's files to the macOS Trash.

**Where files go:** everything is saved in `Outputs/` inside the project folder, so it's right there in your editor: `Outputs/recordings` for the audio tracks and `Outputs/transcripts` for transcripts. `Outputs/` is gitignored, so recordings and transcripts never get committed. To save somewhere else, set `SCRIBEIQ_HOME` in `.env`.

**Language:** transcripts are in English by default. For audio in another language, set `SCRIBEIQ_LANGUAGE` in `.env` to its code (e.g. `es`), or to `auto` to let Whisper detect it.

## Development

Run the API and the Vite dev server (with hot reload) in two terminals:

```bash
python app.py --dev            # API on 127.0.0.1:8765, opens a window on the dev UI
cd frontend && npm run dev     # UI on localhost:5173, forwards /api to the API
```

Add `--browser` to the first command to use a browser tab instead of a window. After changing the front end, run `npm run build` so `python app.py` serves the new version.

The server only listens on 127.0.0.1 and refuses requests from other web pages (it checks the `Host` and `Origin` headers), so a site open in your browser can't start or stop a recording.

## Tests

```bash
python -m unittest discover tests     # Python: core, recorder protocol, CLI, and API
cd frontend && npm test               # front end: every component, the API client, live feed
cd frontend && npm run test:e2e       # end to end: the real app in Chromium (Playwright)
```

The Python tests cover track merging, the recording state machine, the Python ↔ recorder protocol, saved transcripts, the transcript formats (against golden files in `tests/golden/`), the command line, and every API endpoint. They use a fake recorder and stubbed transcription, so no audio, permissions, or models are needed. The front-end tests use Vitest and Testing Library.

The E2E suite builds the front end and starts `tests/e2e_server.py`: the real app with the fake recorder, stubbed transcription and a throwaway output folder. That server refuses to start unless `SCRIBEIQ_E2E=1` is set, which the Playwright config does for you. It expects the Python virtual environment at `.venv`. First time only: `cd frontend && npx playwright install chromium`.

## Project layout

```text
app.py                    Launcher: local server + native window (or --browser / --dev)
transcribe.py             Command line
scribeiq/api.py           FastAPI server: session, jobs, transcripts, live WebSocket
scribeiq/pipeline.py      Audio prep, Whisper, pyannote, formatting
scribeiq/hailiq.py        Optional cloud engines through HailIQ: compress, trim, split, upload
scribeiq/calls.py         Two-track call transcription and merging
scribeiq/transcripts.py   Saved transcripts (.json + .txt + .md): list, rename, delete
scribeiq/recorder.py      Controls the recorder helper; recording state machine
scribeiq/config.py        Paths and .env settings
recorder/                 Swift recorder helper (ScreenCaptureKit)
frontend/                 React + TypeScript interface (Vite, CSS Modules)
tests/                    Python unit and API tests
docs/screenshots/         README images
Outputs/                  Your recordings and transcripts (gitignored)
```

Styling uses plain CSS Modules: Vite supports them out of the box, so there's no extra dependency, and each component's styles stay scoped to it.

## Limitations

- macOS only, and it relies on ScreenCaptureKit's microphone capture (macOS 15+).
- Transcription runs after the call, not live.
- The cloud engines need a running HailIQ. ElevenLabs and Deepgram take files up to about 2 h 15 min, and ElevenLabs' free plan allows non-commercial use only.
- Speaker labels on the other side can slip during fast back-and-forth or overlapping speech. Your own lines stay correctly labeled as long as you wear headphones.

## Recording consent

Laws on recording calls vary, and some places require everyone's consent. Let people know before you record.
