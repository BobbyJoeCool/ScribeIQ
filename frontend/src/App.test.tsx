/**
 * Tests for the one-time notification about a legacy ElevenLabs credential.
 * @module
 */

import { cleanup, screen, waitFor } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import App, { LEGACY_KEY_NOTICE } from "./App";
import { calls, installFakeWebSocket, mockFetch, renderWithProviders, settings, snap } from "./test-utils";

/**
 * Stub the settings, session, and audio sources used by the app shell.
 *
 * @param legacy - Whether the server reports a leftover ElevenLabs credential.
 * @returns The fetch spy installed for the test.
 */
function routes(legacy: boolean) {
  return mockFetch({
    "GET /api/config": { ...settings, legacy_elevenlabs_key: legacy },
    "GET /api/session": snap("Idle"),
    "GET /api/apps": { apps: [{ id: "system", name: "All system audio" }], default: "system" },
  });
}

beforeEach(installFakeWebSocket);
/** Unmount the app and restore browser globals and storage for the next test. */
afterEach(() => {
  cleanup();
  localStorage.clear();
  vi.unstubAllGlobals();
  vi.restoreAllMocks();
});

describe("App: the old ElevenLabs key", () => {
  it("says once that ELEVENLABS_API_KEY is no longer used", async () => {
    routes(true);
    renderWithProviders(<App />);
    expect(await screen.findByText(LEGACY_KEY_NOTICE)).toBeTruthy();
    cleanup();
    vi.restoreAllMocks();
    const spy = routes(true);
    renderWithProviders(<App />);
    await waitFor(() => expect(calls(spy, "GET", "/api/config")).toHaveLength(1));
    await screen.findByDisplayValue("All system audio");
    expect(screen.queryByText(LEGACY_KEY_NOTICE)).toBeNull();
  });

  it("says nothing without the old key", async () => {
    const spy = routes(false);
    renderWithProviders(<App />);
    await waitFor(() => expect(calls(spy, "GET", "/api/config")).toHaveLength(1));
    await screen.findByDisplayValue("All system audio");
    expect(screen.queryByText(LEGACY_KEY_NOTICE)).toBeNull();
  });
});
