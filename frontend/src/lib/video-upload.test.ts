import { http, HttpResponse } from "msw";

import { uploadVideoFile } from "@/lib/video-upload";
import { server } from "@/test/setup";

describe("uploadVideoFile", () => {
  it("names the file in the link", async () => {
    let name: string | null = null;
    server.use(
      http.post("*/api/upload/authorization", () => HttpResponse.json({ directUpload: false })),
      http.post("*/api/upload", ({ request }) => {
        name = new URL(request.url).searchParams.get("name");
        return HttpResponse.json({ video_path: "upload://a.mp4" });
      }),
    );
    expect(await uploadVideoFile(new File(["video"], "Marky's día & co.mp4"))).toBe("upload://a.mp4");
    expect(name).toBe("Marky's día & co.mp4"); // jsdom can't send a File's bytes
  });

  it("says why the backend refused it", async () => {
    server.use(
      http.post("*/api/upload/authorization", () => HttpResponse.json({ directUpload: false })),
      http.post("*/api/upload", () => HttpResponse.json({ detail: "Not enough disk space" }, { status: 507 })),
    );
    await expect(uploadVideoFile(new File(["video"], "a.mp4"))).rejects.toThrow("Not enough disk space");
  });
});
