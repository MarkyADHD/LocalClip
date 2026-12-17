import { describe, expect, it } from "vitest";
import { errorBody } from "@/lib/generations";

describe("errorBody", () => {
  it("ends the reason with a full stop before the Resume hint", () => {
    expect(errorBody("This video is only available to subscribers")).toBe(
      "This video is only available to subscribers. Resume to retry from where it stopped, or try another video.");
  });
  it("does not repeat Resume when the reason already says it", () => {
    const signedOut = "Claude Code is signed out. Open a terminal, run claude, type /login and sign in, then press Resume.";
    expect(errorBody(signedOut)).toBe(signedOut);
  });
  it("has a fallback for an empty reason", () => {
    expect(errorBody("  ")).toMatch(/^There was an error processing your video\. Resume/);
  });
});
