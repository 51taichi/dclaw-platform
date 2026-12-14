import { describe, it, expect, vi, beforeEach, afterEach } from "vitest";
import { invoke } from "@tauri-apps/api/core";
import { AuthApiError, AuthNetworkError, authApi } from "./auth";

vi.mock("@tauri-apps/api/core", () => ({ invoke: vi.fn() }));

// auth.ts uses fetch directly (not the request wrapper), so mock global fetch
vi.mock("../config", () => ({
  getApiUrl: (path: string) => `/api${path}`,
}));

function mockFetch(
  status: number,
  body: unknown,
  headers: Record<string, string> = {},
) {
  global.fetch = vi.fn().mockResolvedValue({
    ok: status >= 200 && status < 300,
    status,
    statusText: status === 200 ? "OK" : "Bad Request",
    json: () => Promise.resolve(body),
    text: () =>
      Promise.resolve(typeof body === "string" ? body : JSON.stringify(body)),
    headers: new Headers(headers),
  } as unknown as Response);
}

function getLastFetchInit(): RequestInit {
  const calls = vi.mocked(global.fetch).mock.calls;
  const call = calls[calls.length - 1];
  expect(call).toBeDefined();
  return call?.[1] ?? {};
}

function getLastJsonBody(): Record<string, unknown> {
  const body = getLastFetchInit().body;
  expect(typeof body).toBe("string");
  return JSON.parse(body as string) as Record<string, unknown>;
}

describe("authApi.login", () => {
  afterEach(() => vi.clearAllMocks());

  it("returns token and username on successful login", async () => {
    mockFetch(200, { token: "tok-123", username: "alice" });
    const result = await authApi.login("alice", "pass");
    expect(result).toEqual({ token: "tok-123", username: "alice" });
  });

  it("sends POST to /api/auth/login", async () => {
    mockFetch(200, { token: "tok", username: "alice" });
    await authApi.login("alice", "pass");
    expect(fetch).toHaveBeenCalledWith(
      "/api/auth/login",
      expect.objectContaining({ method: "POST" }),
    );
  });

  it("request body contains username and password", async () => {
    mockFetch(200, { token: "tok", username: "alice" });
    await authApi.login("alice", "secret");
    const body = getLastJsonBody();
    expect(body).toEqual({ username: "alice", password: "secret" });
  });

  it("throws error with detail on login failure", async () => {
    mockFetch(401, { detail: "Invalid username or password" });
    await expect(authApi.login("alice", "wrong")).rejects.toMatchObject({
      name: "AuthApiError",
      message: "Invalid username or password",
      status: 401,
    } satisfies Partial<AuthApiError>);
  });

  it("throws default error when response has no detail", async () => {
    mockFetch(401, {});
    await expect(authApi.login("alice", "wrong")).rejects.toThrow(
      "Login failed",
    );
  });

  it("preserves retry-after metadata for rate limits", async () => {
    mockFetch(
      429,
      { detail: "Too many failed login attempts" },
      {
        "Retry-After": "37",
      },
    );

    await expect(authApi.login("alice", "wrong")).rejects.toMatchObject({
      status: 429,
      retryAfterSeconds: 37,
    } satisfies Partial<AuthApiError>);
  });

  it("distinguishes network failures from credential failures", async () => {
    global.fetch = vi.fn().mockRejectedValue(new TypeError("Load failed"));

    await expect(authApi.login("alice", "pass")).rejects.toBeInstanceOf(
      AuthNetworkError,
    );
  });

  it("records a desktop fetch failure without logging credentials", async () => {
    Object.defineProperty(window, "__TAURI_INTERNALS__", {
      configurable: true,
      value: {},
    });
    const nativeLog = vi.mocked(invoke).mockResolvedValue(undefined);
    global.fetch = vi
      .fn()
      .mockRejectedValue(new TypeError("net::ERR_CONNECTION_RESET"));

    try {
      await expect(
        authApi.login("alice", "secret-password"),
      ).rejects.toBeInstanceOf(AuthNetworkError);
      await vi.waitFor(() => {
        expect(
          nativeLog.mock.calls.filter(
            ([command]) => command === "record_login_diagnostic",
          ),
        ).toHaveLength(8);
      });
      const events = nativeLog.mock.calls
        .filter(([command]) => command === "record_login_diagnostic")
        .map(([, args]) => (args as { event: Record<string, unknown> }).event);
      expect(events.map((event) => event.stage)).toEqual([
        "start",
        "fetch_failed",
        "probe_start",
        "probe_result",
        "probe_start",
        "probe_result",
        "probe_start",
        "probe_result",
      ]);
      expect(events[1].errorCode).toBe("ERR_CONNECTION_RESET");
      expect(events[1].errorName).toBe("TYPE_ERROR");
      expect(events[2].probe).toBe("browser_status_get");
      expect(events[4].probe).toBe("browser_empty_login_post");
      expect(events[6].probe).toBe("browser_simple_post");
      expect(nativeLog).toHaveBeenCalledWith(
        "probe_login_transport",
        expect.objectContaining({ attemptId: events[0].attemptId }),
      );
      expect(JSON.stringify(nativeLog.mock.calls)).not.toContain("alice");
      expect(JSON.stringify(nativeLog.mock.calls)).not.toContain(
        "secret-password",
      );
    } finally {
      delete (window as Window & { __TAURI_INTERNALS__?: unknown })
        .__TAURI_INTERNALS__;
    }
  });
});

describe("authApi.register", () => {
  afterEach(() => vi.clearAllMocks());

  it("returns token and username on successful registration", async () => {
    mockFetch(200, { token: "tok-new", username: "bob" });
    const result = await authApi.register("bob", "pass123");
    expect(result.token).toBe("tok-new");
  });

  it("sends POST to /api/auth/register", async () => {
    mockFetch(200, { token: "t", username: "bob" });
    await authApi.register("bob", "pass");
    expect(fetch).toHaveBeenCalledWith("/api/auth/register", expect.anything());
  });

  it("throws detail error on registration failure", async () => {
    mockFetch(409, { detail: "Username already exists" });
    await expect(authApi.register("bob", "pass")).rejects.toThrow(
      "Username already exists",
    );
  });

  it('throws "Registration failed" when response has no detail', async () => {
    mockFetch(500, {});
    await expect(authApi.register("bob", "pass")).rejects.toThrow(
      "Registration failed",
    );
  });
});

describe("authApi.getStatus", () => {
  afterEach(() => vi.clearAllMocks());

  it("returns enabled and has_users fields", async () => {
    mockFetch(200, { enabled: true, has_users: false });
    const result = await authApi.getStatus();
    expect(result).toEqual({ enabled: true, has_users: false });
  });

  it("throws error when request fails", async () => {
    global.fetch = vi.fn().mockResolvedValue({
      ok: false,
      status: 500,
      json: () => Promise.resolve({}),
    } as unknown as Response);
    await expect(authApi.getStatus()).rejects.toThrow(
      "Failed to check auth status",
    );
  });
});

describe("authApi.updateProfile", () => {
  beforeEach(() => {
    localStorage.clear();
  });
  afterEach(() => vi.clearAllMocks());

  it("sends POST to /api/auth/update-profile", async () => {
    mockFetch(200, { token: "t", username: "alice" });
    await authApi.updateProfile("oldpass", "newname");
    expect(fetch).toHaveBeenCalledWith(
      "/api/auth/update-profile",
      expect.anything(),
    );
  });

  it("request body contains current password and new username", async () => {
    mockFetch(200, { token: "t", username: "newname" });
    await authApi.updateProfile("oldpass", "newname");
    const body = getLastJsonBody();
    expect(body.current_password).toBe("oldpass");
    expect(body.new_username).toBe("newname");
    expect(body.new_password).toBeNull();
  });

  it("reads token from localStorage and injects Authorization header", async () => {
    localStorage.setItem("qwenpaw_auth_token", "my-token");
    mockFetch(200, { token: "t", username: "alice" });
    await authApi.updateProfile("oldpass");
    const headers = getLastFetchInit().headers as Record<string, string>;
    expect(headers.Authorization).toBe("Bearer my-token");
  });

  it("throws detail error on update failure", async () => {
    mockFetch(400, { detail: "Incorrect password" });
    await expect(authApi.updateProfile("wrong")).rejects.toThrow(
      "Incorrect password",
    );
  });
});
