/**
 * Tests for source selection, file transcription feedback, and cloud engine settings on the
 * File tab.
 * @module
 */

import { act, cleanup, fireEvent, screen, waitFor } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import type { Job } from "../api";
import {
  calls,
  cloudSettings,
  FakeWebSocket,
  installFakeWebSocket,
  mockFetch,
  renderWithProviders,
  settings,
  snap,
} from "../test-utils";
import { ENGINE_KEY } from "./EnginePicker";
import FileTab from "./FileTab";

/**
 * Create a running file job fixture.
 *
 * @param extra - Job fields to override.
 * @returns The simulated file job.
 */
const job = (extra: Partial<Job> = {}): Job => ({
  id: "f1",
  kind: "file",
  status: "running",
  progress: 0.15,
  step: "Transcribing with large-v3...",
  error: null,
  transcript_id: null,
  ...extra,
});

const talk = {
  id: "talk",
  title: "talk",
  labeled: false,
  speakers: [],
  segments: [{ start: 0, end: 3, text: "From talk.m4a." }],
};

/**
 * Install fixture responses for the file workflow.
 *
 * @param extra - Additional or replacement mock routes.
 * @returns The installed fetch spy.
 */
function routes(extra: Record<string, unknown> = {}) {
  return mockFetch({
    "GET /api/session": snap("Idle"),
    "POST /api/files/transcribe": { status: 202, body: job() },
    "GET /api/transcripts/talk": talk,
    ...extra,
  });
}

/**
 * Find the hidden file chooser used by the drop zone.
 *
 * @returns The rendered file input.
 */
const fileInput = () => document.querySelector('input[type="file"]') as HTMLInputElement;
/**
 * Simulate selecting a stub audio file in the browser.
 *
 * @param name - Filename to supply to the picker.
 * @returns Whether the event completed without cancellation.
 */
const choose = (name: string) =>
  fireEvent.change(fileInput(), { target: { files: [new File(["audio"], name, { type: "audio/mp4" })] } });
/**
 * Read the first submitted transcription form.
 *
 * @param spy - Spy that recorded the file transcription request.
 * @returns The request's multipart form.
 */
const sentForm = (spy: ReturnType<typeof mockFetch>) =>
  calls(spy, "POST", "/api/files/transcribe")[0][1]!.body as FormData;
/**
 * Deliver a recording or job snapshot inside React's test update boundary.
 *
 * @param s - Fixture snapshot to send.
 * @returns The React act result for the update.
 */
const push = (s: ReturnType<typeof snap>) => act(() => FakeWebSocket.last.push(s));

beforeEach(installFakeWebSocket);
/** Unmount the form and restore the real browser globals and mocks. */
afterEach(() => {
  cleanup();
  vi.unstubAllGlobals();
  vi.restoreAllMocks();
});

describe("FileTab", () => {
  it("asks for a file or link when there's neither", async () => {
    const spy = routes();
    renderWithProviders(<FileTab settings={settings} />);
    fireEvent.click(screen.getByRole("button", { name: "Transcribe" }));
    expect((await screen.findByRole("alert")).textContent).toContain("Choose an audio file or paste an audio URL first.");
    expect(calls(spy, "POST", "/api/files/transcribe")).toHaveLength(0);
  });

  it("uploads a picked file, names it after the file, and shows progress then the transcript", async () => {
    const spy = routes();
    renderWithProviders(<FileTab settings={settings} />);
    choose("talk.m4a");
    expect(screen.getByText("talk.m4a")).toBeTruthy();
    expect(screen.getByDisplayValue("talk")).toBeTruthy();
    fireEvent.click(screen.getByLabelText(/Identify speakers/));
    fireEvent.click(screen.getByRole("button", { name: "Transcribe" }));
    await waitFor(() => expect(calls(spy, "POST", "/api/files/transcribe")).toHaveLength(1));
    const form = sentForm(spy);
    expect((form.get("file") as File).name).toBe("talk.m4a");
    expect(form.get("name")).toBe("talk");
    expect(form.get("identify_speakers")).toBe("false");
    expect(form.get("num_speakers")).toBeNull();
    expect(form.get("model")).toBe("large-v3");

    await waitFor(() => expect(screen.getByRole("button", { name: "Transcribe" })).toHaveProperty("disabled", true));
    push(snap("Idle", { job: job() }));
    expect(screen.getByRole("progressbar").getAttribute("aria-valuenow")).toBe("15");
    push(snap("Idle", { job: job({ status: "done", progress: 1, transcript_id: "talk" }) }));
    expect(await screen.findByText("From talk.m4a.")).toBeTruthy();
    expect(screen.getByRole("button", { name: "Transcribe" })).toHaveProperty("disabled", false);
  });

  it("sends a pasted link instead of the file, with speakers and a typed name", async () => {
    const spy = routes();
    renderWithProviders(<FileTab settings={settings} />);
    choose("talk.m4a");
    fireEvent.change(screen.getByPlaceholderText(/example\.com/), { target: { value: " https://x.com/My%20Talk.mp3 " } });
    expect(screen.getByDisplayValue("My Talk")).toBeTruthy();
    fireEvent.change(screen.getByDisplayValue("My Talk"), { target: { value: "Episode 1" } });
    fireEvent.change(screen.getByDisplayValue("2"), { target: { value: "3" } });
    fireEvent.click(screen.getByRole("button", { name: "Transcribe" }));
    await waitFor(() => expect(calls(spy, "POST", "/api/files/transcribe")).toHaveLength(1));
    const form = sentForm(spy);
    expect(form.get("url")).toBe("https://x.com/My%20Talk.mp3");
    expect(form.get("file")).toBeNull();
    expect(form.get("name")).toBe("Episode 1");
    expect(form.get("identify_speakers")).toBe("true");
    expect(form.get("num_speakers")).toBe("3");
  });

  it("shows the server's rejection of an unsupported link", async () => {
    routes({
      "POST /api/files/transcribe": { status: 400, body: { detail: "The URL must start with http:// or https://." } },
    });
    renderWithProviders(<FileTab settings={settings} />);
    fireEvent.change(screen.getByPlaceholderText(/example\.com/), { target: { value: "ftp://x.com/a.mp3" } });
    fireEvent.click(screen.getByRole("button", { name: "Transcribe" }));
    expect((await screen.findByRole("alert")).textContent).toContain("The URL must start with http:// or https://.");
  });

  it("reports a failed job and lets the user try again", async () => {
    routes();
    renderWithProviders(<FileTab settings={settings} />);
    choose("bad.m4a");
    fireEvent.click(screen.getByRole("button", { name: "Transcribe" }));
    await waitFor(() => expect(screen.getByRole("button", { name: "Transcribe" })).toHaveProperty("disabled", true));
    push(snap("Idle", { job: job({ status: "failed", error: "Couldn't read bad.m4a as audio (Invalid data)." }) }));
    expect((await screen.findByRole("alert")).textContent).toContain("Couldn't read bad.m4a as audio");
    expect(screen.getByRole("button", { name: "Transcribe" })).toHaveProperty("disabled", false);
  });

  it("waits while another transcription is running", () => {
    routes();
    renderWithProviders(<FileTab settings={settings} />);
    push(snap("Processing", { job: job({ id: "other", kind: "call" }) }));
    expect(screen.getByText("Another transcription is running.")).toBeTruthy();
    expect(screen.getByRole("button", { name: "Transcribe" })).toHaveProperty("disabled", true);
  });

  it("warns that identifying speakers needs HF_TOKEN", () => {
    routes();
    renderWithProviders(<FileTab settings={{ ...settings, hf_token: false }} />);
    expect(screen.getByText("Needs HF_TOKEN in .env (see README).")).toBeTruthy();
  });
});

describe("FileTab with the cloud engines", () => {
  /**
   * Locate the mounted File tab's engine chooser.
   *
   * @returns The engine select element.
   */
  const engine = () => screen.getByLabelText("Engine") as HTMLSelectElement;
  /**
   * Simulate changing the transcription engine.
   *
   * @param value - Engine ID to select.
   * @returns Whether the change event completed without cancellation.
   */
  const pick = (value: string) => fireEvent.change(engine(), { target: { value } });
  /**
   * Submit a fake audio file and wait for the request.
   *
   * @param spy - Fetch spy used to verify the submission.
   * @returns A promise that resolves after a file transcription request.
   */
  const start = async (spy: ReturnType<typeof mockFetch>) => {
    choose("talk.m4a");
    fireEvent.click(screen.getByRole("button", { name: "Transcribe" }));
    await waitFor(() => expect(calls(spy, "POST", "/api/files/transcribe")).toHaveLength(1));
  };

  /** Clear the saved engine so each test can choose independently. */
  afterEach(() => localStorage.clear());

  it("hides the engine picker when HailIQ isn't set up", () => {
    routes();
    renderWithProviders(<FileTab settings={settings} />);
    expect(screen.queryByLabelText("Engine")).toBeNull();
    expect(screen.getByLabelText("Whisper model")).toBeTruthy();
  });

  it("offers Local and every cloud engine, defaulting to Local", async () => {
    const spy = routes();
    renderWithProviders(<FileTab settings={cloudSettings} />);
    expect([...engine().options].map((o) => o.text)).toEqual(["Local", "Groq", "Gemini", "ElevenLabs", "Deepgram"]);
    expect(engine().value).toBe("local");
    expect(screen.getByText("Private: stays on this Mac.")).toBeTruthy();
    await start(spy);
    expect(sentForm(spy).get("engine")).toBe("local");
  });

  it("sends Groq, hides the Whisper model, and still needs HF_TOKEN for speakers", async () => {
    const spy = routes();
    renderWithProviders(<FileTab settings={{ ...cloudSettings, hf_token: false }} />);
    pick("groq");
    expect(screen.getByText("Free; the audio goes to Groq through HailIQ.")).toBeTruthy();
    expect(screen.queryByLabelText("Whisper model")).toBeNull();
    expect(screen.getByText("Needs HF_TOKEN in .env (see README).")).toBeTruthy();
    await start(spy);
    expect(sentForm(spy).get("engine")).toBe("groq");
  });

  it("sends ElevenLabs, which labels speakers itself", async () => {
    const spy = routes();
    renderWithProviders(<FileTab settings={{ ...cloudSettings, hf_token: false }} />);
    pick("elevenlabs");
    expect(screen.getByText("Higher accuracy; uses this month's ElevenLabs credits.")).toBeTruthy();
    expect(screen.getByText("ElevenLabs labels the speakers; no HF_TOKEN needed.")).toBeTruthy();
    await start(spy);
    expect(sentForm(spy).get("engine")).toBe("elevenlabs");
  });

  it("sends Gemini, and says when speakers need HF_TOKEN", async () => {
    const spy = routes();
    renderWithProviders(<FileTab settings={{ ...cloudSettings, hf_token: false }} />);
    pick("gemini");
    expect(screen.getByText("Used only for audio over 15 minutes.")).toBeTruthy();
    expect(screen.getByText("Free; Google may use the audio to improve its products.")).toBeTruthy();
    expect(screen.getByText("Gemini labels speakers up to 15 minutes; longer audio needs HF_TOKEN.")).toBeTruthy();
    await start(spy);
    expect(sentForm(spy).get("engine")).toBe("gemini");
  });

  it("sends Deepgram, which uses credit and labels speakers itself", async () => {
    const spy = routes();
    renderWithProviders(<FileTab settings={{ ...cloudSettings, hf_token: false }} />);
    pick("deepgram");
    expect(screen.getByText("Uses your Deepgram credit; the audio goes to Deepgram through HailIQ.")).toBeTruthy();
    expect(screen.getByText("Deepgram labels the speakers; no HF_TOKEN needed.")).toBeTruthy();
    expect((screen.getByLabelText(/Expected number of speakers/) as HTMLInputElement).disabled).toBe(true);
    await start(spy);
    expect(sentForm(spy).get("engine")).toBe("deepgram");
    expect(sentForm(spy).get("num_speakers")).toBeNull(); // Deepgram takes no count
  });

  it("remembers the engine, and falls back to Local when it's no longer offered", () => {
    routes();
    const { unmount } = renderWithProviders(<FileTab settings={cloudSettings} />);
    pick("groq");
    expect(localStorage.getItem(ENGINE_KEY)).toBe("groq");
    unmount();
    renderWithProviders(<FileTab settings={cloudSettings} />);
    expect(engine().value).toBe("groq");
    cleanup();
    renderWithProviders(<FileTab settings={settings} />);
    expect(screen.queryByLabelText("Engine")).toBeNull();
    expect(screen.getByLabelText("Whisper model")).toBeTruthy(); // Local again
  });

  it("follows a pick made on the other tab, which stays mounted", () => {
    routes();
    renderWithProviders(
      <>
        <FileTab settings={cloudSettings} />
        <FileTab settings={cloudSettings} />
      </>,
    );
    const [first, second] = screen.getAllByLabelText("Engine") as HTMLSelectElement[];
    fireEvent.change(first, { target: { value: "elevenlabs" } });
    expect(second.value).toBe("elevenlabs");
  });

  it("offers Local after a cloud failure, without rerunning anything", async () => {
    const spy = routes();
    renderWithProviders(<FileTab settings={cloudSettings} />);
    pick("elevenlabs");
    await start(spy);
    const message = "ElevenLabs has 120 credits left this month; this file needs about 2,000.";
    push(snap("Idle", { job: job({ status: "failed", error: message, offer_local: true }) }));
    expect((await screen.findByRole("alert")).textContent).toContain(message);
    fireEvent.click(screen.getByRole("button", { name: "Use Local instead" }));
    expect(engine().value).toBe("local");
    expect(screen.queryByRole("button", { name: "Use Local instead" })).toBeNull();
    expect(calls(spy, "POST", "/api/files/transcribe")).toHaveLength(1); // nothing reran
  });

  it("shows a failure that Local can't fix as a toast, without the offer", async () => {
    const spy = routes();
    renderWithProviders(<FileTab settings={cloudSettings} />);
    pick("groq");
    await start(spy);
    push(snap("Idle", { job: job({ status: "failed", error: "HailIQ couldn't transcribe this with Groq (HTTP 400)." }) }));
    expect((await screen.findByRole("alert")).textContent).toContain("HTTP 400");
    expect(screen.queryByRole("button", { name: "Use Local instead" })).toBeNull();
  });
});
