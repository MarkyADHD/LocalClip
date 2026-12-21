import { expect, test } from "@playwright/test";

const generation = { id: "one", user_id: "user", source_title: "A conversation worth sharing", source_type: "youtube", status: "completed", clips_count: 1, created_at: "2026-09-16T10:00:00Z", updated_at: "2026-09-16T10:00:00Z" };
const clip = { id: "clip", filename: "clip.mp4", clip_order: 1, duration: 12, start_time: "00:10", end_time: "00:22", text: "A clear idea deserves a clear explanation.", video_url: "/tasks/one/clips/clip/file", relevance_score: 0.8, virality_score: 75 };

test.beforeEach(async ({ page }) => {
  await page.route("**/api/auth/get-session**", (route) => route.fulfill({ json: { session: { id: "session", userId: "user", expiresAt: "2099-01-01T00:00:00Z" }, user: { id: "user", name: "Alex", email: "alex@example.com", emailVerified: true } } }));
  await page.route("**/api/fonts", (route) => route.fulfill({ json: { fonts: [] } }));
  await page.route("**/api/caption-templates", (route) => route.fulfill({ json: { templates: [{ id: "default", name: "Default", description: "Word captions" }] } }));
  await page.route("**/api/tasks/one", (route) => route.fulfill({ json: generation }));
  await page.route("**/api/tasks/one/clips", (route) => route.fulfill({ json: { clips: [clip] } }));
  await page.route("**/api/tasks/one/clips/clip/file**", (route) => route.fulfill({ status: 404 }));
});


test("results send editing to the selected clip and expose one status badge", async ({ page }) => {
  await page.goto("/tasks/one");
  await expect(page.getByRole("heading", { name: generation.source_title })).toBeVisible();
  await expect(page.getByText("Completed", { exact: true })).toBeVisible();
  await expect(page.getByRole("link", { name: "Edit", exact: true })).toHaveAttribute("href", "/tasks/one/edit?clip=clip");
  await expect(page.getByPlaceholder("Start trim (sec)")).toHaveCount(0);
  await page.screenshot({ path: "test-results/results-polish.png", fullPage: true });
  await page.setViewportSize({ width: 390, height: 844 });
  expect(await page.evaluate(() => document.documentElement.scrollWidth <= window.innerWidth)).toBe(true);
});

test("generation list refreshes active jobs without losing selection", async ({ page }) => {
  let reads = 0;
  await page.route(/\/api\/tasks\/?$/, (route) => route.fulfill({ json: { tasks: [{ ...generation, status: ++reads <= 2 ? "processing" : "completed" }] } }));
  await page.goto("/list");
  await expect(page.getByText("Processing", { exact: true })).toBeVisible();
  await page.getByRole("checkbox").last().check();
  await expect(page.getByText("Completed", { exact: true })).toBeVisible({ timeout: 10_000 });
  await expect(page.getByRole("checkbox").last()).toBeChecked();
});




test("select all under a filter only deletes the videos that filter shows", async ({ page }) => {
  const failed = { ...generation, id: "failed", source_title: "Failed stream", status: "error" };
  await page.route(/\/api\/tasks\/?$/, (route) => route.fulfill({ json: { tasks: [generation, failed] } }));
  const deleted: string[] = [];
  await page.route(/\/api\/tasks\/(one|failed)$/, (route) => {
    if (route.request().method() !== "DELETE") return route.fallback();
    deleted.push(new URL(route.request().url()).pathname);
    return route.fulfill({ json: {} });
  });
  await page.goto("/list");
  await page.getByRole("tab", { name: /Needs attention/ }).click();
  await page.getByLabel("Select all generations").check();
  await expect(page.getByText("1 of 1 selected")).toBeVisible();
  await page.getByRole("button", { name: "Delete" }).click();
  await page.getByRole("alertdialog").getByRole("button", { name: "Delete" }).click();
  await expect.poll(() => deleted).toEqual(["/api/tasks/failed"]);
});

test("task completion retries a transient clip-read failure", async ({ page }) => {
  let taskReads = 0;
  let clipReads = 0;
  await page.route("**/api/tasks/one", route => route.fulfill({ json: { ...generation, status: ++taskReads === 1 ? "processing" : "completed" } }));
  await page.route("**/api/tasks/one/clips", route => {
    clipReads++;
    if (clipReads === 2) return route.fulfill({ status: 503, json: { detail: "Temporary clip lookup failure" } });
    return route.fulfill({ json: { clips: clipReads === 1 ? [] : [clip] } });
  });
  await page.route("**/api/tasks/one/progress", route => route.fulfill({ status: 503 }));
  await page.goto("/tasks/one");
  await expect(page.getByText("Completed", { exact: true })).toBeVisible({ timeout: 15_000 });
  await expect(page.getByRole("link", { name: "Edit", exact: true })).toHaveAttribute("href", "/tasks/one/edit?clip=clip");
  expect(taskReads).toBeGreaterThanOrEqual(3);
  expect(clipReads).toBeGreaterThanOrEqual(3);
  await expect(page.getByRole("heading", { name: "Something went wrong" })).toHaveCount(0);
});


test("signed-in settings waits for preferences before showing the form", async ({ page }) => {
  let finish!: () => void;
  let started!: () => void;
  const pending = new Promise<void>(resolve => finish = resolve);
  const loading = new Promise<void>(resolve => started = resolve);
  await page.route("**/api/tasks/billing-summary", route => route.fulfill({ json: { monetization_enabled: false } }));
  await page.route("**/api/preferences", async route => {
    started();
    await pending;
    await route.fulfill({ json: { fontFamily: "TikTokSans-Regular", fontSize: 24, fontColor: "#FFFFFF", notifyOnCompletion: true } });
  });
  await page.goto("/settings");
  await loading;
  await expect(page.getByRole("button", { name: /save preferences/i })).toHaveCount(0);
  finish();
  await expect(page.getByRole("heading", { name: "Caption defaults" })).toBeVisible();
  // Nothing to save until a preference changes.
  await expect(page.getByRole("button", { name: /save preferences/i })).toHaveCount(0);
});

test("settings builds a problem report the user can read before posting it", async ({ page }) => {
  await page.route("**/api/tasks/billing-summary", route => route.fulfill({ json: { monetization_enabled: false } }));
  await page.route("**/api/preferences", route => route.fulfill({ json: { fontFamily: "TikTokSans-Regular", fontSize: 24, fontColor: "#FFFFFF", notifyOnCompletion: true } }));
  await page.route("**/api/problem-report", route => route.fulfill({ json: { report: "**What happened?**\n\n- GPU: NVIDIA GeForce RTX 4070, 12282 MiB\n- AI model: claude-code:sonnet\n\nworker.err.log\nRuntimeError: Claude Code CLI not found." } }));
  await page.goto("/settings");
  await page.getByRole("button", { name: "Report a problem" }).click();
  await expect(page.getByRole("textbox", { name: "Problem report" })).toHaveValue(/RTX 4070[\s\S]*CLI not found/);
  await expect(page.getByRole("link", { name: "Open GitHub and paste" })).toHaveAttribute("href", "https://github.com/MarkyADHD/LocalClip/issues/new");
  if (process.env.SHOT) await page.locator("#help").screenshot({ path: process.env.SHOT });
});

test("font info stays open in a real selector and preserves the selected font", async ({ page }) => {
  await page.route("**/api/fonts", route => route.fulfill({ json: { fonts: [
    { name: "TikTokSans-Regular", display_name: "TikTok Sans Regular", scope: "system", supported_languages: ["en", "pt", "es", "fr", "de", "it", "pl", "tr", "vi", "el", "ru", "uk", "af"] },
    { name: "custom", display_name: "Custom Font", scope: "user", supported_languages: ["hi"] },
  ] } }));
  await page.route("**/api/tasks/billing-summary", route => route.fulfill({ json: { monetization_enabled: false } }));
  await page.route("**/api/preferences", route => route.fulfill({ json: { fontFamily: "TikTokSans-Regular", fontSize: 24, fontColor: "#FFFFFF", notifyOnCompletion: true } }));
  await page.goto("/settings");
  const selector = page.getByRole("combobox").last();
  await selector.click();
  await page.keyboard.press("ArrowRight");
  await expect(page.getByRole("button", { name: "Language support for TikTok Sans Regular" })).toBeFocused();
  await page.keyboard.press("Enter");
  await expect(page.getByRole("heading", { name: "TikTok Sans Regular: language support" })).toBeVisible();
  await page.keyboard.press("Escape");
  await expect(page.getByRole("option", { name: "TikTok Sans Regular", exact: true })).toHaveAttribute("data-state", "checked");
  await page.getByRole("button", { name: "Language support for Custom Font" }).click();
  await expect(page.getByRole("heading", { name: "Custom Font: language support" })).toBeVisible();
  await expect(page.getByText(/^Supported:\s*Hindi$/)).toBeVisible();
  await page.keyboard.press("Escape");
  await expect(page.getByRole("heading", { name: "Custom Font: language support" })).toHaveCount(0);
  await expect(page.getByRole("listbox")).toBeVisible();
  await page.getByRole("option", { name: "Custom Font", exact: true }).click();
  await expect(selector).toHaveText("Custom Font");
  await expect(page.getByRole("button", { name: /save preferences/i })).toBeVisible();

  await page.setViewportSize({ width: 390, height: 844 });
  await selector.click();
  await page.getByRole("button", { name: "Language support for TikTok Sans Regular" }).click();
  await expect(page.getByRole("heading", { name: "TikTok Sans Regular: language support" })).toBeVisible();
  await page.screenshot({ path: "test-results/font-language-info.png" });
  expect(await page.evaluate(() => document.documentElement.scrollWidth <= window.innerWidth)).toBe(true);
});

for (const path of ["/", "/tasks/one"]) {
  test(`font info works inside caption controls at ${path}`, async ({ page }) => {
    await page.route("**/api/fonts", route => route.fulfill({ json: { fonts: [
      { name: "Inter", display_name: "Inter", scope: "system", supported_languages: ["en", "pt"] },
    ] } }));
    await page.route("**/api/tasks/billing-summary", route => route.fulfill({ json: { monetization_enabled: false } }));
    await page.route(/\/api\/tasks\/?(\?.*)?$/, route => route.fulfill({ json: { tasks: [] } }));
    await page.goto(path);
    await page.getByRole("button", { name: path === "/" ? "Default" : "Restyle", exact: true }).click();
    await page.getByRole("combobox").first().click();
    await page.getByRole("button", { name: "Language support for Inter" }).click();
    await expect(page.getByRole("heading", { name: "Inter: language support" })).toBeVisible();
    await page.keyboard.press("Escape");
    await expect(page.getByRole("listbox")).toBeVisible();
    await page.getByRole("option", { name: "Inter", exact: true }).click();
    await expect(page.getByRole("combobox").first()).toHaveText("Inter");
  });
}

test("the Twitch follow bar can be dismissed and stays dismissed", async ({ page }) => {
  await page.route(/\/api\/tasks\/?$/, (route) => route.fulfill({ json: { tasks: [generation] } }));
  await page.goto("/list");
  const bar = page.getByRole("region", { name: "Announcement" });
  const link = bar.getByRole("link", { name: "following me on Twitch" });
  await expect(link).toHaveAttribute("href", "https://twitch.tv/markyadhd");
  await expect(link).toHaveAttribute("target", "_blank");
  await bar.getByRole("button", { name: "Dismiss" }).click();
  await expect(bar).toHaveCount(0);
  await page.reload();
  await expect(page.getByRole("heading", { level: 1 })).toBeVisible();
  await expect(bar).toHaveCount(0);
});

test("home shows setup problems; warnings can be hidden, errors cannot", async ({ page }) => {
  await page.route("**/api/tasks/billing-summary", route => route.fulfill({ json: { monetization_enabled: false } }));
  await page.route("**/api/preferences", route => route.fulfill({ json: { fontFamily: "TikTokSans-Regular", fontSize: 24, fontColor: "#FFFFFF", notifyOnCompletion: true } }));
  await page.route(/\/api\/tasks\/?$/, route => route.fulfill({ json: { tasks: [] } }));
  await page.route("**/api/setup-check", route => route.fulfill({ json: { problems: [
    { id: "ai", level: "error", title: "No AI model to pick clips", detail: 'Claude Code is installed but not signed in. Open a terminal, run "claude" and sign in. Or pick a model that runs on this PC (Ollama, LM Studio) in Settings > AI model.', link: "/settings" },
    { id: "gpu", level: "warning", title: "No NVIDIA graphics card found", detail: "LocalClip still works, but transcribing and rendering run on the processor and take much longer." },
  ] } }));
  await page.goto("/");
  const problems = page.getByRole("region", { name: "Setup problems" });
  await expect(problems.getByText("No AI model to pick clips")).toBeVisible();
  await expect(problems.getByRole("link", { name: "Open Settings" })).toHaveAttribute("href", "/settings");
  if (process.env.SHOT) await page.screenshot({ path: process.env.SHOT });
  await problems.getByRole("button", { name: "Hide: No NVIDIA graphics card found" }).click();
  await page.reload();
  await expect(problems.getByText("No AI model to pick clips")).toBeVisible();
  await expect(problems.getByText("No NVIDIA graphics card found")).toHaveCount(0);
});

test("search the stream finds a phrase and clips around it", async ({ page }) => {
  let asked = "";
  let range: unknown;
  await page.route("**/api/tasks/one/transcript/search**", (route) => {
    asked = new URL(route.request().url()).searchParams.get("q") ?? "";
    return route.fulfill({ json: { hits: [
      { start: 1325, end: 1331, label: "22:05", text: "oh my God, he did NOT just do that" },
      { start: 6005, end: 6011, label: "100:05", text: "no way, no way, clip that" },
    ] } });
  });
  await page.route("**/api/tasks/one/clips/from-range", (route) => {
    range = route.request().postDataJSON();
    return route.fulfill({ json: { message: "Task resumed" } });
  });
  await page.goto("/tasks/one");
  await page.getByRole("button", { name: "Search the stream" }).click();
  await page.getByLabel("Words to find").fill("no way");
  await page.getByRole("button", { name: "Search", exact: true }).click();
  await expect(page.getByRole("list", { name: "Search results" }).getByRole("listitem")).toHaveCount(2);
  expect(asked).toBe("no way");
  if (process.env.SHOT) await page.screenshot({ path: process.env.SHOT });
  await page.getByRole("button", { name: "Clip the moment at 100:05" }).click();
  // 20 seconds before the phrase to 10 seconds after it.
  await expect.poll(() => range).toEqual({ start: 5985, end: 6021 });
  await expect(page.getByRole("dialog")).toBeHidden();
});

test("a clip can be handed to a site's upload page with its caption", async ({ page }) => {
  await page.route("**/api/tasks/one/clips", (route) => route.fulfill({ json: { clips: [{ ...clip, hook_title: "He did NOT see that coming", hashtags: ["valorant", "clutch"] }] } }));
  let revealed = 0;
  await page.route("**/api/tasks/one/clips/clip/reveal", (route) => {
    revealed++;
    return route.fulfill({ json: { revealed: true, path: "C:\clips\clip.mp4" } });
  });
  await page.addInitScript(() => {
    window.open = (url) => { (window as unknown as { opened: unknown }).opened = url; return null; };
  });
  await page.goto("/tasks/one");
  await page.getByRole("button", { name: "Post He did NOT see that coming" }).click();
  await expect(page.getByLabel("YouTube title")).toHaveValue("He did NOT see that coming #valorant #clutch");
  await expect(page.getByRole("button", { name: "Open TikTok" })).toBeVisible();
  await expect(page.getByRole("button", { name: "Open Instagram" })).toBeVisible();
  await page.route("**/api/tasks/one/clips/clip/captions", (route) => route.fulfill({ json: {
    youtube: "Last one alive against four and my hands won't stop shaking #valorant #shorts",
    tiktok: "last one alive, four of them... chat was NOT ready #valorant #clutch #ranked",
    instagram: "Last one standing against four. How would you have played this round?\n\n#valorant #clutch #ranked #1v4 #fps",
  } }));
  await page.getByRole("button", { name: "Write with AI" }).click();
  await expect(page.getByLabel("YouTube title")).toHaveValue(/hands won't stop shaking/);
  await page.getByRole("tab", { name: "TikTok" }).click();
  await page.getByLabel("TikTok caption").fill("my own words #valorant");
  await page.getByRole("tab", { name: "Instagram" }).click();
  await expect(page.getByLabel("Instagram caption")).toHaveValue(/How would you have played/);
  await page.waitForTimeout(400);
  await page.screenshot({ path: "test-results/post-clip.png" });
  // Closing and reopening keeps what the AI wrote and what was typed over it.
  await page.keyboard.press("Escape");
  await page.getByRole("button", { name: "Post He did NOT see that coming" }).click();
  await page.getByRole("tab", { name: "TikTok" }).click();
  await expect(page.getByLabel("TikTok caption")).toHaveValue("my own words #valorant");
  await page.getByRole("button", { name: "Open YouTube" }).click();
  await expect(page.getByText("File: C:\clips\clip.mp4")).toBeVisible();
  expect(revealed).toBe(1);
  expect(await page.evaluate(() => (window as unknown as { opened: unknown }).opened)).toBe("https://www.youtube.com/upload");
});

test("ticked clips are exported to one folder with their captions ready", async ({ page }) => {
  const clips = [
    { ...clip, id: "a", clip_order: 1, hook_title: "He did NOT see that coming", hashtags: ["valorant"] },
    { ...clip, id: "b", clip_order: 2, hook_title: "1v4 clutch" },
    { ...clip, id: "c", clip_order: 3, hook_title: "Chat lost it" },
  ];
  await page.route("**/api/tasks/one/clips", (route) => route.fulfill({ json: { clips } }));
  const exported: string[] = [];
  await page.route("**/api/tasks/one/clips/*/export-to-folder**", (route) => {
    const url = new URL(route.request().url());
    exported.push(`${url.pathname.split("/")[5]}:${url.searchParams.get("preset")}`);
    return url.pathname.includes("/b/")
      ? route.fulfill({ status: 409, json: { detail: "Could not write 02 1v4 clutch.mp4: in use" } })
      : route.fulfill({ json: { folder: "C:\\Users\\me\\Videos\\LocalClip\\Ranked", path: "x" } });
  });
  let opened = 0;
  await page.route("**/api/tasks/one/export-folder/open", (route) => {
    opened++;
    return route.fulfill({ json: { opened: true, folder: "C:\\Users\\me\\Videos\\LocalClip\\Ranked" } });
  });
  await page.goto("/tasks/one");
  await page.getByRole("checkbox", { name: "Select 1v4 clutch" }).click();
  await expect(page.getByRole("region", { name: "Selected clips" })).toContainText("1 selected");
  await page.getByRole("button", { name: "Select all" }).click();
  if (process.env.SHOT) await page.screenshot({ path: process.env.SHOT });
  await page.getByRole("button", { name: "Export all 3" }).click();
  const dialog = page.getByRole("dialog");
  await expect(dialog.getByRole("heading")).toHaveText("2 clips exported");
  await expect(dialog.getByRole("alert")).toContainText("1v4 clutch: Could not write");
  await expect(dialog.getByText("He did NOT see that coming #valorant")).toBeVisible();
  await expect(dialog.getByRole("link", { name: "Open TikTok" })).toHaveAttribute("href", "https://www.tiktok.com/tiktokstudio/upload");
  expect(exported).toEqual(["a:original", "b:original", "c:original"]);
  expect(opened).toBe(1);
  if (process.env.SHOT) await page.screenshot({ path: process.env.SHOT.replace(".png", "-done.png") });
  await page.keyboard.press("Escape");
  await expect(page.getByRole("region", { name: "Selected clips" })).toBeHidden();
});

test("on a phone the Export bar sits above the tab bar", async ({ page }) => {
  await page.setViewportSize({ width: 390, height: 844 });
  await page.goto("/tasks/one");
  await page.getByRole("checkbox", { name: /^Select / }).check();
  const bar = await page.getByRole("region", { name: "Selected clips" }).boundingBox();
  const tabs = await page.getByRole("navigation", { name: "Mobile navigation" }).boundingBox();
  expect(bar!.y + bar!.height).toBeLessThanOrEqual(tabs!.y);
});

test("the clip request box goes with a new generation and with Find more clips", async ({ page }) => {
  const sent: Record<string, unknown>[] = [];
  await page.route("**/api/tasks/billing-summary", route => route.fulfill({ json: { monetization_enabled: false } }));
  await page.route("**/api/tasks/create", route => { sent.push(route.request().postDataJSON()); return route.fulfill({ status: 500, json: { detail: "stop here" } }); });
  await page.route("**/api/tasks/one/find-more", route => { sent.push(route.request().postDataJSON()); return route.fulfill({ json: { message: "queued" } }); });
  await page.goto("/");
  await page.getByLabel("Video link").fill("https://www.twitch.tv/videos/123");
  await page.getByLabel("What clips do you want?").fill("only the funny deaths");
  await page.screenshot({ path: "test-results/clip-request-home.png" });
  await page.getByRole("button", { name: /get clips/i }).click();
  await expect.poll(() => sent[0]?.clip_request).toBe("only the funny deaths");

  await page.goto("/tasks/one");
  await page.getByRole("button", { name: /find more clips/i }).click();
  await page.getByLabel("What clips do you want?").fill("rage moments");
  await page.screenshot({ path: "test-results/clip-request-find-more.png" });
  await page.getByRole("button", { name: /find more clips/i }).last().click();
  await expect.poll(() => sent[1]?.clip_request).toBe("rage moments");
});

test("Settings caption defaults go with a new generation", async ({ page }) => {
  const sent: Record<string, unknown>[] = [];
  await page.route("**/api/tasks/billing-summary", route => route.fulfill({ json: { monetization_enabled: false } }));
  await page.route("**/api/preferences", route => route.fulfill({ json: { fontFamily: "Inter", fontSize: 40, fontColor: "#FFD700", notifyOnCompletion: true } }));
  await page.route("**/api/tasks/create", route => { sent.push(route.request().postDataJSON()); return route.fulfill({ status: 500, json: { detail: "stop here" } }); });
  await page.goto("/");
  await page.getByLabel("Video link").fill("https://www.twitch.tv/videos/123");
  await page.getByRole("button", { name: /get clips/i }).click();
  await expect.poll(() => sent[0]?.font_options).toEqual({ font_family: "Inter", font_size: 40, font_color: "#FFD700" });
});

test("a link pasted without https:// still starts clipping", async ({ page }) => {
  const sent: { source?: { url?: string } }[] = [];
  await page.route("**/api/tasks/billing-summary", route => route.fulfill({ json: { monetization_enabled: false } }));
  await page.route("**/api/tasks/create", route => { sent.push(route.request().postDataJSON()); return route.fulfill({ status: 500, json: { detail: "stop here" } }); });
  await page.goto("/");
  await page.getByLabel("Video link").fill("twitch.tv/videos/123");
  await page.getByRole("button", { name: /get clips/i }).click();
  await expect.poll(() => sent[0]?.source?.url).toBe("https://twitch.tv/videos/123");
});

test("clips made before a failure stay on the page", async ({ page }) => {
  await page.route("**/api/tasks/one", route => route.fulfill({ json: { ...generation, status: "error", progress_message: "LocalClip was closed while this was clipping." } }));
  await page.goto("/tasks/one");
  await expect(page.getByRole("heading", { name: "This one hit a problem" })).toBeVisible();
  await expect(page.getByRole("button", { name: /^Download / })).toBeVisible();
});

test("the open clip stays open when a better clip renders meanwhile", async ({ page }) => {
  let reads = 0;
  const later = { ...clip, id: "later", clip_order: 2, hook_title: "Even better", virality_score: 99 };
  await page.route("**/api/tasks/one", route => route.fulfill({ json: { ...generation, status: "processing" } }));
  await page.route("**/api/tasks/one/clips", route => route.fulfill({ json: { clips: ++reads < 3 ? [clip] : [clip, later] } }));
  await page.route("**/api/tasks/one/progress", route => route.fulfill({ status: 503 }));
  await page.goto("/tasks/one");
  await page.getByRole("button", { name: /^Preview / }).first().click();
  const title = page.getByRole("dialog").getByRole("heading").first();
  const first = await title.textContent();
  await expect(page.getByRole("dialog")).toContainText("Clip 2 of 2", { timeout: 15_000 });
  await expect(title).toHaveText(first!);
});

test("Report this problem on a failed video opens Settings at Help", async ({ page }) => {
  await page.setViewportSize({ width: 1280, height: 720 });
  await page.route("**/api/tasks/billing-summary", route => route.fulfill({ json: { monetization_enabled: false } }));
  await page.route("**/api/preferences", route => route.fulfill({ json: { fontFamily: "TikTokSans-Regular", fontSize: 24, fontColor: "#FFFFFF", notifyOnCompletion: true } }));
  await page.route("**/api/tasks/one", route => route.fulfill({ json: { ...generation, status: "error", progress_message: "Download failed" } }));
  await page.goto("/tasks/one");
  await page.getByRole("link", { name: "Report this problem" }).click();
  await expect(page.getByRole("button", { name: /report a problem/i })).toBeInViewport();
});

test("a clip from a Twitch VOD can be clipped on Twitch, logging in first", async ({ page }) => {
  await page.route("**/api/tasks/one", (route) => route.fulfill({ json: { ...generation, source_type: "twitch", source_url: "https://www.twitch.tv/videos/42" } }));
  await page.route("**/api/tasks/one/clips", (route) => route.fulfill({ json: { clips: [{ ...clip, hook_title: "He did NOT see that coming" }] } }));
  let asks = 0;
  await page.route("**/api/tasks/one/clips/clip/twitch-clip", (route) => route.fulfill({ json: ++asks === 1
    ? { need_login: true }
    : { id: "FunnyClip", url: "https://clips.twitch.tv/FunnyClip", duration: 12 } }));
  await page.route("**/api/tasks/twitch/login", (route) => route.fulfill({ json: { user_code: "WXYZ1234", verification_uri: "https://www.twitch.tv/activate?device-code=WXYZ1234", interval: 1 } }));
  let polls = 0;
  await page.route("**/api/tasks/twitch/login/poll", (route) => route.fulfill({ json: { logged_in: ++polls >= 2 } }));
  await page.addInitScript(() => { window.open = () => null; });
  await page.goto("/tasks/one");
  await page.getByRole("button", { name: "Preview He did NOT see that coming" }).click();
  await page.getByRole("button", { name: "Clip on Twitch" }).click();
  await expect(page.getByText("WXYZ1234")).toBeVisible();
  if (process.env.SHOT) await page.screenshot({ path: `${process.env.SHOT}-login.png` });
  // Approved on Twitch: the clip is made without another click.
  await expect(page.getByRole("link", { name: "Twitch clip" })).toHaveAttribute("href", "https://clips.twitch.tv/FunnyClip");
  expect(asks).toBe(2);
  await expect(page.getByRole("button", { name: "Post", exact: true })).toBeVisible(); // not in the Post window any more
  await page.waitForTimeout(400);
  if (process.env.SHOT) await page.screenshot({ path: `${process.env.SHOT}-done.png` });
});

test("clips from a YouTube video have no Clip on Twitch button", async ({ page }) => {
  await page.route("**/api/tasks/one/clips", (route) => route.fulfill({ json: { clips: [{ ...clip, hook_title: "He did NOT see that coming" }] } }));
  await page.goto("/tasks/one");
  await page.getByRole("button", { name: "Preview He did NOT see that coming" }).click();
  await expect(page.getByText("Clip 1 of 1")).toBeVisible();
  await expect(page.getByRole("button", { name: "Clip on Twitch" })).toHaveCount(0);
});

test("Twitch clips can be picked to import, and show as Twitch clips beside the AI's", async ({ page }) => {
  await page.route("**/api/tasks/billing-summary", (route) => route.fulfill({ json: { monetization_enabled: false } }));
  const vod = { id: "42", title: "ranked grind", url: "https://www.twitch.tv/videos/42", thumbnail: "", duration: "3h2m1s", created_at: "2026-11-20T18:00:00Z", type: "archive" };
  const twitchClip = { id: "FunnyClip", title: "HE DID IT", url: "https://clips.twitch.tv/FunnyClip", thumbnail: "", duration: 28.4, created_at: "2026-11-21T18:00:00Z", views: 1234, creator: "viewer" };
  await page.route("**/api/tasks/twitch/vods**", (route) => route.fulfill({ json: { configured: true, logged_in: true, name: "Marky", vods: [vod] } }));
  await page.route("**/api/tasks/twitch/clips**", (route) => route.fulfill({ json: { configured: true, logged_in: true, name: "Marky", clips: [twitchClip] } }));
  await page.goto("/");
  await page.getByRole("button", { name: "Pick one of your Twitch VODs or clips" }).click();
  await expect(page.getByText("ranked grind")).toBeVisible();
  await page.getByRole("tab", { name: "Clips" }).click();
  await expect(page.getByText("1,234 views", { exact: false })).toBeVisible();
  if (process.env.SHOT) await page.screenshot({ path: `${process.env.SHOT}-picker.png` });
  await page.getByRole("button", { name: /HE DID IT/ }).click();
  await expect(page.getByLabel("Video link")).toHaveValue("https://clips.twitch.tv/FunnyClip");

  await page.route("**/api/tasks/one", (route) => route.fulfill({ json: { ...generation, source_type: "twitch", source_url: "https://www.twitch.tv/videos/42", clips_count: 2 } }));
  await page.route("**/api/tasks/one/clips", (route) => route.fulfill({ json: { clips: [
    { ...clip, hook_title: "He did NOT see that coming", hook_type: "reaction" },
    { ...clip, id: "tw", clip_order: 2, virality_score: 0, hook_title: "HE DID IT", hook_type: "twitch_clip", reasoning: "Clipped on Twitch by viewer (1234 views)." },
  ] } }));
  await page.goto("/tasks/one");
  await expect(page.getByText("Twitch clip", { exact: true })).toHaveCount(1);
  if (process.env.SHOT) await page.screenshot({ path: `${process.env.SHOT}-results.png` });
  await page.getByRole("button", { name: "Preview HE DID IT" }).click();
  await expect(page.getByText("Clipped on Twitch by viewer (1234 views).")).toBeVisible();
  await expect(page.getByRole("button", { name: "Clip on Twitch" })).toHaveCount(0);
  await page.waitForTimeout(400);
  if (process.env.SHOT) await page.screenshot({ path: `${process.env.SHOT}-preview.png` });
});

test("new streams can be set to clip themselves, and a switch that did not save flips back", async ({ page }) => {
  await page.route("**/api/tasks/billing-summary", (route) => route.fulfill({ json: { monetization_enabled: false } }));
  const vod = { id: "42", title: "ranked grind", url: "https://www.twitch.tv/videos/42", thumbnail: "", duration: "3h2m1s", created_at: "2026-11-20T18:00:00Z", type: "archive" };
  await page.route("**/api/tasks/twitch/vods**", (route) => route.fulfill({ json: { configured: true, logged_in: true, name: "Marky", vods: [vod] } }));
  let twitchDown = false;
  const sent: unknown[] = [];
  await page.route("**/api/tasks/twitch/auto-clip", (route) => {
    if (route.request().method() === "GET") return route.fulfill({ json: { enabled: false } });
    if (twitchDown) return route.fulfill({ status: 502, json: { detail: "Could not reach Twitch" } });
    sent.push(route.request().postDataJSON());
    return route.fulfill({ json: route.request().postDataJSON() });
  });
  await page.goto("/");
  await page.getByRole("button", { name: "Pick one of your Twitch VODs or clips" }).click();
  const autoClip = page.getByRole("switch", { name: "Clip my new streams automatically" });
  await autoClip.click();
  await expect(autoClip).toBeChecked();
  expect(sent).toEqual([{ enabled: true }]);
  await page.waitForTimeout(400);
  if (process.env.SHOT) await page.screenshot({ path: `${process.env.SHOT}-auto-clip.png` });

  twitchDown = true;
  await autoClip.click();
  await expect(page.getByText("Could not reach Twitch")).toBeVisible();
  await expect(autoClip).toBeChecked();
});

test("typing N in an open drop-down picks an option instead of leaving the page", async ({ page }) => {
  await page.goto("/tasks/one");
  await page.getByRole("combobox", { name: "Download format" }).click();
  await page.keyboard.press("n");
  await page.waitForTimeout(500);
  await expect(page).toHaveURL(/\/tasks\/one$/);
});

test("video editor list: fits a phone, and a failed delete says why", async ({ page }) => {
  await page.setViewportSize({ width: 390, height: 844 });
  await page.route("**/api/projects", (route) => route.fulfill({ json: { projects: [
    { id: "p1", name: "My long highlight video from the Saturday marathon stream with a long name", updated_at: 1_700_000_000, duration: 1234 },
  ] } }));
  await page.route("**/api/projects/p1", (route) => route.fulfill({ status: 500, json: { detail: "The project folder is in use" } }));
  await page.goto("/projects");
  await expect(page.getByRole("button", { name: /^Delete My long/ })).toBeInViewport();
  expect(await page.evaluate(() => document.documentElement.scrollWidth <= window.innerWidth)).toBe(true);
  await page.getByRole("button", { name: /^Delete My long/ }).click();
  await page.getByRole("alertdialog").getByRole("button", { name: "Delete" }).click();
  await expect(page.getByText("The project folder is in use")).toBeVisible();
});

test("a setting LocalClip could not read says so instead of looking switched off", async ({ page }) => {
  await page.route("**/api/tasks/billing-summary", route => route.fulfill({ json: { monetization_enabled: false } }));
  await page.route("**/api/preferences", route => route.fulfill({ json: { fontFamily: "TikTokSans-Regular", fontSize: 24, fontColor: "#FFFFFF", notifyOnCompletion: true } }));
  await page.route("**/api/auto-blur", route => route.fulfill({ status: 502, body: "Bad Gateway" }));
  await page.route("**/api/usage-count", route => route.fulfill({ json: { enabled: true } }));
  await page.goto("/settings");
  await expect(page.locator("#auto-blur")).toBeDisabled();
  await expect(page.getByRole("alert").filter({ hasText: "Could not read this setting" })).toHaveCount(1);
  await expect(page.locator("#usage-count")).toBeChecked();
});

test("the library says how to recover when it cannot load, and Try again loads it", async ({ page }) => {
  let fail = true;
  await page.route(/\/api\/tasks\/?$/, (route) => fail ? route.fulfill({ status: 502, body: "Bad Gateway" }) : route.fulfill({ json: { tasks: [generation] } }));
  await page.goto("/list");
  await expect(page.getByText(/Could not load your videos.*Is LocalClip still running/)).toBeVisible();
  fail = false;
  await page.getByRole("button", { name: "Try again" }).click();
  await expect(page.getByRole("heading", { name: generation.source_title })).toBeVisible();
});

test("home does not call a library it could not load empty", async ({ page }) => {
  await page.route("**/api/tasks/billing-summary", route => route.fulfill({ json: { monetization_enabled: false } }));
  await page.route(/\/api\/tasks\/?$/, (route) => route.fulfill({ status: 502, body: "Bad Gateway" }));
  await page.goto("/");
  await expect(page.getByText(/Could not load your videos/)).toBeVisible();
  await expect(page.getByText(/make your first batch/)).toHaveCount(0);
});

test("cancelling a Find more says the search was cancelled, once", async ({ page }) => {
  let state = { ...generation, status: "processing", progress: 50, progress_message: "Analyzing content with AI..." };
  await page.route("**/api/tasks/one", (route) => route.fulfill({ json: state }));
  await page.route("**/api/tasks/one/progress", (route) => route.fulfill({ status: 503 }));
  await page.route("**/api/tasks/one/cancel", (route) => {
    state = { ...generation, status: "completed", progress: 100, progress_message: "Search cancelled" };
    return route.fulfill({ json: {} });
  });
  await page.goto("/tasks/one");
  await page.getByRole("button", { name: "Cancel" }).click();
  await expect(page.getByText("Search cancelled")).toBeVisible();
  await expect(page.getByText("Generation cancelled")).toHaveCount(0);
});

test("cancelling a generation says so", async ({ page }) => {
  let state = { ...generation, status: "processing", progress: 30, progress_message: "Generating transcript..." };
  await page.route("**/api/tasks/one", (route) => route.fulfill({ json: state }));
  await page.route("**/api/tasks/one/clips", (route) => route.fulfill({ json: { clips: [] } }));
  await page.route("**/api/tasks/one/progress", (route) => route.fulfill({ status: 503 }));
  await page.route("**/api/tasks/one/cancel", (route) => {
    state = { ...generation, status: "cancelled", progress: 0, progress_message: "Cancelled by user" };
    return route.fulfill({ json: {} });
  });
  await page.goto("/tasks/one");
  await page.getByRole("button", { name: "Cancel" }).click();
  await expect(page.getByText("Generation cancelled", { exact: true }).first()).toBeVisible();
});

test("captions the AI writes after the Post window moved on go to their own clip", async ({ page }) => {
  await page.route("**/api/tasks/one/clips", (route) => route.fulfill({ json: { clips: [
    { ...clip, id: "a", hook_title: "First clip", virality_score: 90 },
    { ...clip, id: "b", clip_order: 2, hook_title: "Second clip", virality_score: 80 },
  ] } }));
  let answer!: () => void;
  const answered = new Promise<void>((resolve) => answer = resolve);
  await page.route("**/api/tasks/one/clips/a/captions", async (route) => {
    await answered;
    await route.fulfill({ json: { youtube: "AI words for the first clip", tiktok: "t", instagram: "i" } });
  });
  await page.goto("/tasks/one");
  await page.getByRole("button", { name: "Post First clip" }).click();
  await page.getByRole("button", { name: "Write with AI" }).click();
  await page.keyboard.press("Escape");
  await page.getByRole("button", { name: "Post Second clip" }).click();
  answer();
  await page.waitForTimeout(500);
  await expect(page.getByLabel("YouTube title")).toHaveValue("Second clip");
  await expect(page.getByLabel("YouTube title")).toBeEnabled();
  await page.keyboard.press("Escape");
  await page.getByRole("button", { name: "Post First clip" }).click();
  await expect(page.getByLabel("YouTube title")).toHaveValue("AI words for the first clip");
});

test("a deleted generation's page says it is gone and leads to the Library", async ({ page }) => {
  await page.route("**/api/tasks/gone", (route) => route.fulfill({ status: 404, json: { detail: "Task not found" } }));
  await page.goto("/tasks/gone");
  await expect(page.getByRole("heading", { name: "This video is not here any more" })).toBeVisible({ timeout: 15_000 });
  await expect(page.getByRole("link", { name: "Library" }).last()).toHaveAttribute("href", "/list");
  await expect(page.getByRole("button", { name: "Try again" })).toHaveCount(0);
});

test("switching Streams and Clips quickly never shows streams under Clips", async ({ page }) => {
  await page.route("**/api/tasks/billing-summary", (route) => route.fulfill({ json: { monetization_enabled: false } }));
  const vod = { id: "42", title: "ranked grind", url: "https://www.twitch.tv/videos/42", thumbnail: "", duration: "3h2m1s", created_at: "2026-11-20T18:00:00Z", type: "archive" };
  const twitchClip = { id: "FunnyClip", title: "HE DID IT", url: "https://clips.twitch.tv/FunnyClip", thumbnail: "", duration: 28.4, created_at: "2026-11-21T18:00:00Z", views: 1234, creator: "viewer" };
  let vodReads = 0;
  await page.route("**/api/tasks/twitch/vods**", async (route) => {
    if (++vodReads === 2) await new Promise((resolve) => setTimeout(resolve, 1500)); // Twitch is slow this time
    await route.fulfill({ json: { configured: true, logged_in: true, name: "Marky", vods: [vod] } });
  });
  await page.route("**/api/tasks/twitch/clips**", (route) => route.fulfill({ json: { configured: true, logged_in: true, name: "Marky", clips: [twitchClip] } }));
  await page.goto("/");
  await page.getByRole("button", { name: "Pick one of your Twitch VODs or clips" }).click();
  await expect(page.getByText("ranked grind")).toBeVisible();
  await page.getByRole("tab", { name: "Clips" }).click();
  await page.getByRole("tab", { name: "Streams" }).click();
  await page.getByRole("tab", { name: "Clips" }).click();
  await expect(page.getByText("HE DID IT")).toBeVisible();
  await page.waitForTimeout(2000);
  await expect(page.getByText("ranked grind")).toHaveCount(0);
});

test("notifications can be turned off in settings", async ({ page }) => {
  await page.route("**/api/tasks/billing-summary", route => route.fulfill({ json: { monetization_enabled: false } }));
  const saved: { notifyOnCompletion?: boolean }[] = [];
  await page.route("**/api/preferences", route => {
    if (route.request().method() !== "GET") saved.push(route.request().postDataJSON());
    return route.fulfill({ json: { fontFamily: "TikTokSans-Regular", fontSize: 24, fontColor: "#FFFFFF", notifyOnCompletion: true } });
  });
  await page.goto("/settings");
  const notify = page.getByRole("switch", { name: "Tell me when clips are ready" });
  await expect(notify).toBeChecked();
  await notify.click();
  await page.getByRole("button", { name: "Save preferences" }).click();
  await expect.poll(() => saved[0]?.notifyOnCompletion).toBe(false);
});
