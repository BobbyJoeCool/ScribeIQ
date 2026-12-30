/**
 * Browser coverage for cloud engine selection, History labels, saved preferences, and Local
 * fallback using stubbed HailIQ.
 * @module
 */

import { expect, type Page, test } from "@playwright/test";
import { openApp, openTab, pickFile, transcriptView } from "./helpers";

// The E2E server has HailIQ "set up" with a fake client (tests/e2e_server.py), so the
// cloud engines are offered, but nothing is sent anywhere: stubs answer.
// A name containing "nocredits" fails like HailIQ's 402, and "offline" like HailIQ
// being unreachable.

// Both tabs stay mounted; the role query sees only the one on screen.
/**
 * Find the Engine select on the visible tab.
 *
 * @param page - Playwright page showing ScribeIQ.
 * @returns Locator for the visible engine picker.
 */
const engine = (page: Page) => page.getByRole("combobox", { name: "Engine" });
/**
 * Find helper text only on the active tab because both forms stay mounted.
 *
 * @param page - Playwright page showing ScribeIQ.
 * @param text - Text to locate.
 * @returns Locator restricted to visible matches.
 */
const shown = (page: Page, text: string) => page.getByText(text).filter({ visible: true });
/**
 * Find the Local Whisper model picker.
 *
 * @param page - Playwright page showing ScribeIQ.
 * @returns Locator for the visible model picker.
 */
const whisperModel = (page: Page) => page.getByRole("combobox", { name: "Whisper model" });

/**
 * Capture a short fake call and stop it so the test can choose Finish settings.
 *
 * @param page - Playwright page showing the Record tab.
 * @param session - Recording name to enter.
 * @param myName - Microphone speaker label.
 * @returns A promise that resolves when the session reaches Stopped.
 * @throws Error if the expected recording or stopped state fails to appear.
 */
async function recordAndStop(page: Page, session: string, myName: string) {
  await page.getByLabel("Session name").fill(session);
  await page.getByLabel("Your name in the transcript").fill(myName);
  await page.getByRole("button", { name: "● Record" }).click();
  await expect(page.getByText("Recording", { exact: true })).toBeVisible();
  await page.getByRole("button", { name: /Stop/ }).click();
  await expect(page.getByText("Stopped", { exact: true })).toBeVisible();
}

/** Open the app and wait for the simulated live feed before each cloud-engine scenario. */
test.beforeEach(async ({ page }) => {
  await openApp(page);
});

test("transcribe a file with Groq, then find it labeled in History", async ({ page }) => {
  await openTab(page, "Transcribe a file");
  await expect(engine(page)).toHaveValue("local");
  await expect(shown(page, "Private: stays on this Mac.")).toBeVisible();
  await expect(whisperModel(page)).toBeVisible();

  await engine(page).selectOption("groq");
  await expect(shown(page, "Free; the audio goes to Groq through HailIQ.")).toBeVisible();
  await expect(whisperModel(page)).toHaveCount(0);

  await pickFile(page, "e2e-groq-episode.mp3");
  await page.getByRole("button", { name: "Transcribe", exact: true }).click();
  await expect(page.getByText("Transcribing with Groq (this can take a few minutes)...")).toBeVisible();

  const view = transcriptView(page);
  await expect(view.getByRole("heading", { name: "e2e-groq-episode" })).toBeVisible({ timeout: 15_000 });
  await expect(view.getByText("Welcome to e2e-groq-episode.mp3, via Groq.")).toBeVisible();

  await openTab(page, "History");
  const item = page.getByRole("list", { name: "Transcripts" }).getByRole("button", { name: /e2e-groq-episode/ });
  await expect(item).toContainText("File · Groq");
});

test("transcribe a file with ElevenLabs, which labels the speakers", async ({ page }) => {
  await openTab(page, "Transcribe a file");
  await engine(page).selectOption("elevenlabs");
  await expect(shown(page, "Higher accuracy; uses this month's ElevenLabs credits.")).toBeVisible();
  await expect(page.getByText("ElevenLabs labels the speakers; no HF_TOKEN needed.")).toBeVisible();

  await pickFile(page, "e2e-eleven-episode.mp3");
  await page.getByRole("button", { name: "Transcribe", exact: true }).click();
  const view = transcriptView(page);
  await expect(view.getByText("Welcome to e2e-eleven-episode.mp3, via ElevenLabs.")).toBeVisible({ timeout: 15_000 });
  await expect(view.getByRole("button", { name: "Speaker 1" })).toBeVisible();

  await openTab(page, "History");
  const item = page.getByRole("list", { name: "Transcripts" }).getByRole("button", { name: /e2e-eleven-episode/ });
  await expect(item).toContainText("File · ElevenLabs");
});

test("transcribe a file with Gemini, then find it labeled in History", async ({ page }) => {
  await openTab(page, "Transcribe a file");
  await engine(page).selectOption("gemini");
  await expect(shown(page, "Free; Google may use the audio to improve its products.")).toBeVisible();
  await expect(whisperModel(page)).toHaveCount(0);

  await pickFile(page, "e2e-gemini-episode.mp3");
  await page.getByRole("button", { name: "Transcribe", exact: true }).click();
  const view = transcriptView(page);
  await expect(view.getByText("Welcome to e2e-gemini-episode.mp3, via Gemini.")).toBeVisible({ timeout: 15_000 });

  await openTab(page, "History");
  const item = page.getByRole("list", { name: "Transcripts" }).getByRole("button", { name: /e2e-gemini-episode/ });
  await expect(item).toContainText("File · Gemini");
});

test("Gemini needs HF_TOKEN for a long file: the file stays chosen for another engine", async ({ page }) => {
  await openTab(page, "Transcribe a file");
  await engine(page).selectOption("gemini");
  await pickFile(page, "notoken-episode.mp3");
  await page.getByRole("button", { name: "Transcribe", exact: true }).click();
  await expect(page.getByRole("alert").filter({ hasText: "Gemini labels speakers only on audio up to 15 minutes" })).toBeVisible({
    timeout: 15_000,
  });

  await engine(page).selectOption("deepgram");
  await page.getByRole("button", { name: "Transcribe", exact: true }).click();
  await expect(transcriptView(page).getByText("Welcome to notoken-episode.mp3, via Deepgram.")).toBeVisible({ timeout: 15_000 });
});

test("Gemini needs HF_TOKEN for a long call: the recording can be finished again", async ({ page }) => {
  await engine(page).selectOption("gemini");
  await recordAndStop(page, "E2E notoken call", "Notoken Bob");
  await page.getByRole("button", { name: /Finish/ }).click();
  await expect(page.getByRole("alert").filter({ hasText: "Gemini labels speakers only on audio up to 15 minutes" })).toBeVisible({
    timeout: 15_000,
  });
  await expect(page.getByText("Stopped", { exact: true })).toBeVisible();

  await engine(page).selectOption("deepgram");
  await page.getByRole("button", { name: /Finish/ }).click();
  await expect(transcriptView(page).getByRole("heading", { name: "E2E notoken call" })).toBeVisible({ timeout: 15_000 });
});

test("record a call and finish it with Deepgram", async ({ page }) => {
  await engine(page).selectOption("deepgram");
  await expect(shown(page, "Uses your Deepgram credit; the audio goes to Deepgram through HailIQ.")).toBeVisible();
  await recordAndStop(page, "E2E deepgram call", "Bob");
  await page.getByRole("button", { name: /Finish/ }).click();
  await expect(page.getByText("Sending Bob to Deepgram...")).toBeVisible();
  await expect(transcriptView(page).getByRole("heading", { name: "E2E deepgram call" })).toBeVisible({ timeout: 15_000 });

  await openTab(page, "History");
  const item = page.getByRole("list", { name: "Transcripts" }).getByRole("button", { name: /E2E deepgram call/ });
  await expect(item).toContainText("Call · Deepgram");
});

test("out of ElevenLabs credits: Local is offered, and nothing reruns until asked", async ({ page }) => {
  await openTab(page, "Transcribe a file");
  await engine(page).selectOption("elevenlabs");
  await pickFile(page, "nocredits-episode.mp3");
  await page.getByRole("button", { name: "Transcribe", exact: true }).click();

  const failure = page.getByRole("alert").filter({ hasText: "credits left" });
  await expect(failure).toContainText("ElevenLabs has 120 credits left this month; this file needs about 2,000.", {
    timeout: 15_000,
  });
  await page.getByRole("button", { name: "Use Local instead" }).click();
  await expect(engine(page)).toHaveValue("local");
  await expect(failure).toHaveCount(0);
  await expect(whisperModel(page)).toBeVisible();
  await expect(page.getByRole("progressbar")).toHaveCount(0);

  await page.getByRole("button", { name: "Transcribe", exact: true }).click();
  await expect(transcriptView(page).getByText("Welcome to nocredits-episode.mp3.")).toBeVisible({ timeout: 15_000 });
});

test("record a call and finish it with ElevenLabs", async ({ page }) => {
  await engine(page).selectOption("elevenlabs");
  await expect(whisperModel(page)).toHaveCount(0);
  await recordAndStop(page, "E2E cloud call", "Bob");
  await page.getByRole("button", { name: /Finish/ }).click();
  await expect(page.getByText("Sending Bob to ElevenLabs...")).toBeVisible();

  const view = transcriptView(page);
  await expect(view.getByRole("heading", { name: "E2E cloud call" })).toBeVisible({ timeout: 15_000 });
  await expect(view.getByRole("button", { name: "Bob" })).toBeVisible();

  await openTab(page, "History");
  const item = page.getByRole("list", { name: "Transcripts" }).getByRole("button", { name: /E2E cloud call/ });
  await expect(item).toContainText("Call · ElevenLabs");
});

test("HailIQ down while finishing a call: switch to Local and finish again", async ({ page }) => {
  await engine(page).selectOption("groq");
  await recordAndStop(page, "E2E offline call", "Offline Bob");
  await page.getByRole("button", { name: /Finish/ }).click();

  const failure = page.getByRole("alert").filter({ hasText: "Couldn't reach HailIQ" });
  await expect(failure).toBeVisible({ timeout: 15_000 });
  await expect(page.getByText("Stopped", { exact: true })).toBeVisible();
  await page.getByRole("button", { name: "Use Local instead" }).click();
  await expect(engine(page)).toHaveValue("local");
  await expect(failure).toHaveCount(0);

  await page.getByRole("button", { name: /Finish/ }).click();
  await expect(transcriptView(page).getByRole("heading", { name: "E2E offline call" })).toBeVisible({ timeout: 15_000 });
});

test("the engine is remembered across tabs and reloads", async ({ page }) => {
  await engine(page).selectOption("groq");
  await openTab(page, "Transcribe a file");
  await expect(engine(page)).toHaveValue("groq");
  await page.reload();
  await expect(page.getByText("Connected", { exact: true })).toBeVisible();
  await expect(engine(page)).toHaveValue("groq");
});
