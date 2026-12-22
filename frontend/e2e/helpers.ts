/**
 * Playwright helpers for opening ScribeIQ, choosing audio, and seeding independent transcript
 * fixtures.
 * @module
 */

import { expect, type APIRequestContext, type Page } from "@playwright/test";

/**
 * Open ScribeIQ and wait for the live feed to connect.
 *
 * @param page - Playwright page to navigate.
 * @returns A promise that resolves when the connection is visible.
 * @throws Error if navigation or the connection wait times out.
 */
export async function openApp(page: Page) {
  await page.goto("/");
  await expect(page.getByText("Connected", { exact: true })).toBeVisible();
}

/**
 * Choose one section from the app's sidebar.
 *
 * @param page - Playwright page showing ScribeIQ.
 * @param name - Accessible name of the section to open.
 * @returns A promise that resolves when the navigation button is clicked.
 * @throws Error if Playwright cannot click the requested section.
 */
export async function openTab(page: Page, name: "Record" | "Transcribe a file" | "History") {
  await page.getByRole("navigation", { name: "Sections" }).getByRole("button", { name }).click();
}

/**
 * Locate the transcript region in the active tab.
 *
 * @param page - Playwright page showing ScribeIQ.
 * @returns A locator for the transcript region.
 */
export const transcriptView = (page: Page) => page.getByRole("region", { name: "Transcript" });

/**
 * Drop a small fixture file onto the File tab using a browser-created DataTransfer.
 *
 * @param page - Playwright page showing the File tab.
 * @param name - Filename used for the dropped audio fixture.
 * @returns A promise that resolves after dispatching the drop.
 * @throws Error if Playwright cannot dispatch the event on the drop zone.
 */
export async function pickFile(page: Page, name: string) {
  // Build the File and DataTransfer in Chromium so the drop uses native browser objects.
  const dataTransfer = await page.evaluateHandle((fileName) => {
    const dt = new DataTransfer();
    dt.items.add(new File(["fake audio bytes"], fileName, { type: "audio/mp4" }));
    return dt;
  }, name);
  await page.getByRole("button", { name: /Drop an audio file|click or drop to replace/ }).dispatchEvent("drop", { dataTransfer });
}

/**
 * Use the stubbed API to save a transcript independently of other browser tests.
 *
 * @param request - Playwright request client bound to the test API.
 * @param name - Title and basename for the fake source.
 * @returns A promise for the new transcript ID.
 * @throws Error if the API does not accept the job or the job does not finish before the polling
 *   timeout.
 */
export async function createTranscript(request: APIRequestContext, name: string): Promise<string> {
  const started = await request.post("/api/files/transcribe", {
    multipart: { url: `https://example.com/${encodeURIComponent(name)}.mp3`, name, identify_speakers: "true", model: "turbo" },
  });
  expect(started.status()).toBe(202);
  const { id } = await started.json();
  let job = { status: "running", transcript_id: null as string | null };
  await expect
    .poll(async () => {
      job = await (await request.get(`/api/jobs/${id}`)).json();
      return job.status;
    }, { timeout: 15_000 })
    .toBe("done");
  return job.transcript_id!;
}
