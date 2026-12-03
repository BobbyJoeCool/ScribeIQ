import { expect, test } from "@playwright/test";
import { openApp, openTab, pickFile, transcriptView } from "./helpers";

// The E2E server's ElevenLabs is a fake (tests/e2e_server.py): 2 h 50 min left
// this month, and any file named "long..." is too long to fit. Nothing is sent
// to ElevenLabs.

test.beforeEach(async ({ page }) => {
  await openApp(page);
  await openTab(page, "Transcribe a file");
});

test("transcribe a file with ElevenLabs, then find it labeled in History", async ({ page }) => {
  const engine = page.getByLabel("Engine");
  await expect(engine).toHaveValue("local");
  await expect(page.getByRole("combobox", { name: "Whisper model" })).toBeVisible();

  await engine.selectOption("elevenlabs");
  await expect(page.getByText(/7,000 of 10,000 credits left this month · about 2 h 50 min of ElevenLabs time \(resets \w+ \d+\)\./)).toBeVisible();
  await expect(page.getByRole("combobox", { name: "Whisper model" })).toHaveCount(0);
  await expect(page.getByText("ElevenLabs labels the speakers; no HF_TOKEN needed.")).toBeVisible();

  await pickFile(page, "e2e-cloud-episode.mp3");
  await page.getByRole("button", { name: "Transcribe", exact: true }).click();
  await expect(page.getByText("Transcribing with ElevenLabs (this can take a few minutes)...")).toBeVisible();

  const view = transcriptView(page);
  await expect(view.getByRole("heading", { name: "e2e-cloud-episode" })).toBeVisible({ timeout: 15_000 });
  await expect(view.getByText("Welcome to e2e-cloud-episode.mp3, via ElevenLabs.")).toBeVisible();
  await expect(view.getByRole("button", { name: "Speaker 1" })).toBeVisible();

  await openTab(page, "History");
  const item = page.getByRole("list", { name: "Transcripts" }).getByRole("button", { name: /e2e-cloud-episode/ });
  await expect(item).toContainText("File · ElevenLabs");
});

test("a file too long for this month's credits is refused, and Local is offered", async ({ page }) => {
  await page.getByLabel("Engine").selectOption("elevenlabs");
  await pickFile(page, "long-episode.mp3");
  await page.getByRole("button", { name: "Transcribe", exact: true }).click();

  const refusal = page.getByRole("alert").filter({ hasText: "ElevenLabs credits" });
  await expect(refusal).toContainText("This file needs about 12,000 ElevenLabs credits, but only 6,800 are left this month");
  await expect(page.getByRole("progressbar")).toHaveCount(0);

  await page.getByRole("button", { name: "Use Local instead" }).click();
  await expect(page.getByLabel("Engine")).toHaveValue("local");
  await expect(refusal).toHaveCount(0);
  await expect(page.getByRole("combobox", { name: "Whisper model" })).toBeVisible();
});
