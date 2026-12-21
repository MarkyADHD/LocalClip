// @vitest-environment node
import { createServer } from "node:http";
import { http, passthrough } from "msw";

import { fetchBackend } from "@/server/backend-api";
import { server as mockServer } from "@/test/setup";

describe("fetchBackend", () => {
  afterEach(() => { vi.unstubAllEnvs(); vi.restoreAllMocks(); });

  it("sends writes without fetch, whose 300 s header timeout cut off long re-renders", async () => {
    mockServer.use(http.all(/http:\/\/127\.0\.0\.1/, () => passthrough()));
    const backend = createServer((request, response) => {
      let body = "";
      request.on("data", (chunk) => { body += chunk; });
      request.on("end", () => {
        response.writeHead(201, { "Content-Type": "application/json", "x-trace-id": "t1" });
        response.end(JSON.stringify({ body, user: request.headers["x-localclip-user-id"], method: request.method }));
      });
    });
    await new Promise<void>((resolve) => backend.listen(0, "127.0.0.1", resolve));
    const address = backend.address();
    if (!address || typeof address === "string") throw new Error("Missing test port");
    vi.stubEnv("BACKEND_INTERNAL_URL", `http://127.0.0.1:${address.port}`);
    vi.stubEnv("BACKEND_AUTH_SECRET", "backend-api-test-secret");
    const fetchSpy = vi.spyOn(globalThis, "fetch");
    try {
      const response = await fetchBackend("/tasks/t/settings", {
        method: "POST", userId: "user-1", body: '{"a":1}', extraHeaders: { "Content-Type": "application/json" },
      });
      expect(response.status).toBe(201);
      expect(response.headers.get("x-trace-id")).toBe("t1");
      expect(await response.json()).toEqual({ body: '{"a":1}', user: "user-1", method: "POST" });
      expect(fetchSpy).not.toHaveBeenCalled();
    } finally {
      backend.closeAllConnections();
      await new Promise((resolve) => backend.close(resolve));
    }
  });
});
