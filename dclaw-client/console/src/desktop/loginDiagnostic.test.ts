import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { invoke } from "@tauri-apps/api/core";
import {
  classifyLoginErrorName,
  classifyLoginFetchError,
  createLoginDiagnostics,
  probeLoginFailure,
} from "./loginDiagnostic";

vi.mock("@tauri-apps/api/core", () => ({ invoke: vi.fn() }));

describe("login diagnostics", () => {
  beforeEach(() => {
    Object.defineProperty(window, "__TAURI_INTERNALS__", {
      configurable: true,
      value: {},
    });
    vi.mocked(invoke).mockResolvedValue(undefined);
  });

  afterEach(() => {
    delete (window as Window & { __TAURI_INTERNALS__?: unknown })
      .__TAURI_INTERNALS__;
    vi.clearAllMocks();
  });

  it("records bounded login stages without credentials or request bodies", async () => {
    const record = createLoginDiagnostics(
      "https://dclaw.deepmega.cn/api/auth/login",
    );
    await record("start");
    await record("fetch_failed", { errorCode: "ERR_CONNECTION_RESET" });

    const calls = vi.mocked(invoke).mock.calls;
    expect(calls).toHaveLength(2);
    expect(calls[0][0]).toBe("record_login_diagnostic");
    const start = (calls[0][1] as { event: Record<string, unknown> }).event;
    const failure = (calls[1][1] as { event: Record<string, unknown> }).event;
    expect(start).toMatchObject({
      stage: "start",
      requestHost: "dclaw.deepmega.cn",
      requestScheme: "https",
      pageOrigin: "unknown",
      httpStatus: null,
    });
    expect(failure).toMatchObject({
      attemptId: start.attemptId,
      stage: "fetch_failed",
      errorCode: "ERR_CONNECTION_RESET",
    });
    expect(Object.keys(start)).not.toContain("username");
    expect(Object.keys(start)).not.toContain("password");
    expect(Object.keys(start)).not.toContain("body");
  });

  it("extracts only a stable browser error code", () => {
    expect(
      classifyLoginFetchError(
        new TypeError("Failed to fetch: net::ERR_CONNECTION_RESET"),
      ),
    ).toBe("ERR_CONNECTION_RESET");
    expect(classifyLoginFetchError(new TypeError("password=secret"))).toBe(
      "FETCH_REJECTED",
    );
    expect(classifyLoginFetchError(new TypeError("Failed to fetch"))).toBe(
      "FAILED_TO_FETCH",
    );
    expect(classifyLoginErrorName(new TypeError("Failed to fetch"))).toBe(
      "TYPE_ERROR",
    );
  });

  it("probes browser GET and two credential-free POST paths after a failed login", async () => {
    const browserFetch = vi
      .fn()
      .mockResolvedValueOnce({ status: 200 })
      .mockResolvedValueOnce({ status: 422 })
      .mockResolvedValueOnce({ status: 0, type: "opaque" });
    global.fetch = browserFetch;
    const record = createLoginDiagnostics(
      "https://dclaw.deepmega.cn/api/auth/login",
    );

    probeLoginFailure("https://dclaw.deepmega.cn/api/auth/login", record);

    await vi.waitFor(() => {
      expect(
        vi
          .mocked(invoke)
          .mock.calls.filter(
            ([command]) => command === "record_login_diagnostic",
          ),
      ).toHaveLength(6);
    });
    expect(browserFetch).toHaveBeenNthCalledWith(
      2,
      "https://dclaw.deepmega.cn/api/auth/login",
      expect.objectContaining({ method: "POST", body: "{}" }),
    );
    expect(browserFetch).toHaveBeenNthCalledWith(
      3,
      "https://dclaw.deepmega.cn/api/auth/login",
      expect.objectContaining({ method: "POST", mode: "no-cors", body: "{}" }),
    );
    const events = vi
      .mocked(invoke)
      .mock.calls.filter(([command]) => command === "record_login_diagnostic")
      .map(([, args]) => (args as { event: Record<string, unknown> }).event);
    expect(
      events.map((event) => [event.stage, event.probe, event.httpStatus]),
    ).toEqual([
      ["probe_start", "browser_status_get", null],
      ["probe_result", "browser_status_get", 200],
      ["probe_start", "browser_empty_login_post", null],
      ["probe_result", "browser_empty_login_post", 422],
      ["probe_start", "browser_simple_post", null],
      ["probe_result", "browser_simple_post", 0],
    ]);
    expect(events[5].errorCode).toBe("OPAQUE_RESPONSE");
    expect(JSON.stringify(vi.mocked(invoke).mock.calls)).not.toContain(
      "password",
    );
  });

  it("does not invoke native logging in the web build", async () => {
    delete (window as Window & { __TAURI_INTERNALS__?: unknown })
      .__TAURI_INTERNALS__;
    await createLoginDiagnostics("/api/auth/login")("start");
    expect(invoke).not.toHaveBeenCalled();
  });

  it("keeps login diagnostics best-effort when native probing throws", async () => {
    vi.mocked(invoke).mockImplementationOnce(() => {
      throw new Error("native command unavailable");
    });
    global.fetch = vi.fn().mockResolvedValue({ status: 200 });
    const record = createLoginDiagnostics(
      "https://dclaw.deepmega.cn/api/auth/login",
    );

    expect(() =>
      probeLoginFailure("https://dclaw.deepmega.cn/api/auth/login", record),
    ).not.toThrow();
    await vi.waitFor(() => {
      expect(
        vi
          .mocked(invoke)
          .mock.calls.filter(
            ([command]) => command === "record_login_diagnostic",
          ),
      ).toHaveLength(6);
    });
  });
});
