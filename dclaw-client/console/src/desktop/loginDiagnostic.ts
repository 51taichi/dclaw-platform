import { invoke } from "@tauri-apps/api/core";

type LoginStage =
  | "start"
  | "fetch_failed"
  | "http_error"
  | "parse_failed"
  | "success"
  | "probe_start"
  | "probe_result";

type LoginProbe =
  | "browser_status_get"
  | "browser_empty_login_post"
  | "browser_simple_post";

type LoginDetails = {
  httpStatus?: number;
  errorCode?: string;
  errorName?: string;
  probe?: LoginProbe;
};

let nextAttemptNumber = 0;

function pageOrigin(): string {
  const origin = window.location.origin;
  return [
    "tauri://localhost",
    "http://tauri.localhost",
    "https://tauri.localhost",
  ].includes(origin)
    ? origin
    : "unknown";
}

export function classifyLoginFetchError(error: unknown): string {
  const message = error instanceof Error ? error.message : "";
  const browserCode = message.match(/\bERR_[A-Z0-9_]{1,48}\b/)?.[0];
  if (browserCode) return browserCode;
  if (error instanceof Error && error.name === "AbortError") return "ABORTED";
  if (/^failed to fetch$/i.test(message)) return "FAILED_TO_FETCH";
  if (/^load failed$/i.test(message)) return "LOAD_FAILED";
  return "FETCH_REJECTED";
}

export function classifyLoginErrorName(error: unknown): string {
  if (!(error instanceof Error)) return "NON_ERROR";
  if (error.name === "TypeError") return "TYPE_ERROR";
  if (error.name === "AbortError") return "ABORT_ERROR";
  if (error.name === "SecurityError") return "SECURITY_ERROR";
  return "OTHER_ERROR";
}

export function createLoginDiagnostics(requestUrl: string) {
  const attemptId = `${Date.now()}-${++nextAttemptNumber}`;
  const startedAt = performance.now();
  let requestHost = "invalid";
  let requestScheme = "unknown";
  try {
    const target = new URL(requestUrl, window.location.href);
    requestHost = target.hostname;
    requestScheme = target.protocol.replace(/:$/, "");
  } catch {
    // The URL is recorded as invalid without retaining its contents.
  }

  const record = async (
    stage: LoginStage,
    details: LoginDetails = {},
  ): Promise<void> => {
    if (typeof window === "undefined" || !("__TAURI_INTERNALS__" in window)) {
      return;
    }

    try {
      void invoke("record_login_diagnostic", {
        event: {
          attemptId,
          stage,
          requestHost,
          requestScheme,
          pageOrigin: pageOrigin(),
          browserMajor:
            Number.parseInt(
              navigator.userAgent.match(/\bChrome\/(\d{2,3})\b/)?.[1] ?? "",
              10,
            ) || null,
          online: navigator.onLine,
          httpStatus: details.httpStatus ?? null,
          errorCode: details.errorCode ?? null,
          errorName: details.errorName ?? null,
          probe: details.probe ?? null,
          elapsedMs: Math.max(0, Math.round(performance.now() - startedAt)),
        },
      }).catch(() => undefined);
    } catch {
      // Diagnostic logging must never prevent login.
    }
  };
  return Object.assign(record, { attemptId });
}

export function probeLoginFailure(
  requestUrl: string,
  record: ReturnType<typeof createLoginDiagnostics>,
): void {
  if (typeof window === "undefined" || !("__TAURI_INTERNALS__" in window)) {
    return;
  }

  try {
    void invoke("probe_login_transport", {
      attemptId: record.attemptId,
      pageOrigin: pageOrigin(),
    }).catch(() => undefined);
  } catch {
    // Native diagnostics must never replace the login error.
  }

  void (async () => {
    const probes: Array<{ name: LoginProbe; init?: RequestInit }> = [
      { name: "browser_status_get" },
      {
        name: "browser_empty_login_post",
        init: {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: "{}",
        },
      },
      {
        name: "browser_simple_post",
        init: {
          method: "POST",
          mode: "no-cors",
          headers: { "Content-Type": "text/plain" },
          body: "{}",
        },
      },
    ];

    for (const probe of probes) {
      await record("probe_start", { probe: probe.name });
      const controller = new AbortController();
      const timer = window.setTimeout(() => controller.abort(), 5_000);
      try {
        const url =
          probe.name === "browser_status_get"
            ? new URL(
                "/api/auth/status",
                new URL(requestUrl, window.location.href),
              ).href
            : requestUrl;
        const response = await fetch(url, {
          ...probe.init,
          signal: controller.signal,
        });
        await record("probe_result", {
          probe: probe.name,
          httpStatus: response.status,
          errorCode:
            response.type === "opaque" ? "OPAQUE_RESPONSE" : "HTTP_RESPONSE",
        });
      } catch (error) {
        await record("probe_result", {
          probe: probe.name,
          errorCode: classifyLoginFetchError(error),
          errorName: classifyLoginErrorName(error),
        });
      } finally {
        window.clearTimeout(timer);
      }
    }
  })();
}
