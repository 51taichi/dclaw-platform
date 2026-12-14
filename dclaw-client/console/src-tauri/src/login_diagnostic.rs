use serde::Deserialize;
use std::{
    net::SocketAddr,
    time::{Duration, Instant},
};

const LOGIN_HOST: &str = "dclaw.deepmega.cn";

fn safe_attempt_id(value: &str) -> bool {
    !value.is_empty()
        && value.len() <= 40
        && value
            .bytes()
            .all(|byte| byte.is_ascii_digit() || byte == b'-')
}

fn safe_page_origin(value: &str) -> bool {
    matches!(
        value,
        "tauri://localhost" | "http://tauri.localhost" | "https://tauri.localhost" | "unknown"
    )
}

#[derive(Deserialize)]
#[serde(rename_all = "snake_case")]
enum LoginStage {
    Start,
    FetchFailed,
    HttpError,
    ParseFailed,
    Success,
    ProbeStart,
    ProbeResult,
}

impl LoginStage {
    fn as_str(&self) -> &'static str {
        match self {
            Self::Start => "start",
            Self::FetchFailed => "fetch_failed",
            Self::HttpError => "http_error",
            Self::ParseFailed => "parse_failed",
            Self::Success => "success",
            Self::ProbeStart => "probe_start",
            Self::ProbeResult => "probe_result",
        }
    }
}

#[derive(Deserialize)]
#[serde(rename_all = "camelCase")]
pub(crate) struct LoginDiagnostic {
    attempt_id: String,
    stage: LoginStage,
    request_host: String,
    request_scheme: String,
    page_origin: String,
    browser_major: Option<u16>,
    online: bool,
    http_status: Option<u16>,
    error_code: Option<String>,
    error_name: Option<String>,
    probe: Option<String>,
    elapsed_ms: u64,
}

fn safe_log_line(event: &LoginDiagnostic) -> Option<String> {
    let safe_attempt = safe_attempt_id(&event.attempt_id);
    let safe_host = !event.request_host.is_empty()
        && event.request_host.len() <= 253
        && event
            .request_host
            .bytes()
            .all(|byte| byte.is_ascii_alphanumeric() || matches!(byte, b'.' | b'-'));
    let safe_scheme = matches!(event.request_scheme.as_str(), "http" | "https" | "unknown");
    let safe_status = event
        .http_status
        .map_or(true, |status| (100..=599).contains(&status));
    let error_code = event.error_code.as_deref().unwrap_or("none");
    let safe_error_code = error_code == "none"
        || (error_code.len() <= 64
            && error_code
                .bytes()
                .all(|byte| byte.is_ascii_uppercase() || byte.is_ascii_digit() || byte == b'_'));
    let error_name = event.error_name.as_deref().unwrap_or("none");
    let safe_error_name = matches!(
        error_name,
        "none" | "TYPE_ERROR" | "ABORT_ERROR" | "SECURITY_ERROR" | "OTHER_ERROR" | "NON_ERROR"
    );
    let probe = event.probe.as_deref().unwrap_or("none");
    let safe_probe = matches!(
        probe,
        "none" | "browser_status_get" | "browser_empty_login_post" | "browser_simple_post"
    );

    if !safe_attempt
        || !safe_host
        || !safe_scheme
        || !safe_page_origin(&event.page_origin)
        || event
            .browser_major
            .is_some_and(|major| !(50..=500).contains(&major))
        || !safe_status
        || !safe_error_code
        || !safe_error_name
        || !safe_probe
        || event.elapsed_ms > 600_000
    {
        return None;
    }

    Some(format!(
        "attempt={} stage={} version={} scheme={} host={} page_origin={} browser_major={} online={} probe={} status={} error_code={} error_name={} elapsed_ms={}",
        event.attempt_id,
        event.stage.as_str(),
        env!("CARGO_PKG_VERSION"),
        event.request_scheme,
        event.request_host,
        event.page_origin,
        event.browser_major.map_or_else(|| "none".to_owned(), |value| value.to_string()),
        event.online,
        probe,
        event
            .http_status
            .map_or_else(|| "none".to_owned(), |status| status.to_string()),
        error_code,
        error_name,
        event.elapsed_ms,
    ))
}

#[tauri::command]
pub(crate) fn record_login_diagnostic(event: LoginDiagnostic) {
    if let Some(line) = safe_log_line(&event) {
        log::info!(target: "dclaw_login", "{line}");
    }
}

fn native_probe_log(
    attempt_id: &str,
    probe: &str,
    result: &str,
    status: Option<u16>,
    elapsed: Duration,
) {
    log::info!(
        target: "dclaw_login",
        "attempt={} stage=native_probe probe={} result={} status={} elapsed_ms={}",
        attempt_id,
        probe,
        result,
        status.map_or_else(|| "none".to_owned(), |value| value.to_string()),
        elapsed.as_millis(),
    );
}

fn native_http_error_code(error: &reqwest::Error) -> &'static str {
    let description = error.to_string().to_ascii_lowercase();
    if description.contains("certificate") || description.contains("cert ") {
        "TLS_CERT_ERROR"
    } else if description.contains("proxy") {
        "PROXY_ERROR"
    } else if description.contains("dns") {
        "DNS_ERROR"
    } else if description.contains("tls") {
        "TLS_ERROR"
    } else if error.is_timeout() {
        "TIMEOUT"
    } else if error.is_connect() {
        "CONNECT_ERROR"
    } else if error.is_request() {
        "REQUEST_ERROR"
    } else {
        "HTTP_CLIENT_ERROR"
    }
}

async fn probe_tcp(attempt_id: &str, probe: &str, address: Option<SocketAddr>) {
    let started = Instant::now();
    let Some(address) = address else {
        native_probe_log(attempt_id, probe, "NO_ADDRESS", None, started.elapsed());
        return;
    };
    let result = tokio::time::timeout(
        Duration::from_secs(4),
        tokio::net::TcpStream::connect(address),
    )
    .await;
    let code = match result {
        Ok(Ok(_)) => "CONNECTED",
        Ok(Err(error)) if error.kind() == std::io::ErrorKind::ConnectionRefused => {
            "CONNECTION_REFUSED"
        }
        Ok(Err(error)) if error.kind() == std::io::ErrorKind::NetworkUnreachable => {
            "NETWORK_UNREACHABLE"
        }
        Ok(Err(_)) => "CONNECT_ERROR",
        Err(_) => "TIMEOUT",
    };
    native_probe_log(attempt_id, probe, code, None, started.elapsed());
}

#[tauri::command]
pub(crate) async fn probe_login_transport(attempt_id: String, page_origin: String) {
    if !safe_attempt_id(&attempt_id) || !safe_page_origin(&page_origin) {
        return;
    }

    let started = Instant::now();
    native_probe_log(&attempt_id, "dns", "START", None, started.elapsed());
    let addresses = match tokio::time::timeout(
        Duration::from_secs(4),
        tokio::net::lookup_host((LOGIN_HOST, 443)),
    )
    .await
    {
        Ok(Ok(addresses)) => {
            native_probe_log(&attempt_id, "dns", "RESOLVED", None, started.elapsed());
            addresses.collect::<Vec<_>>()
        }
        Ok(Err(_)) => {
            native_probe_log(&attempt_id, "dns", "DNS_ERROR", None, started.elapsed());
            Vec::new()
        }
        Err(_) => {
            native_probe_log(&attempt_id, "dns", "TIMEOUT", None, started.elapsed());
            Vec::new()
        }
    };
    probe_tcp(
        &attempt_id,
        "tcp_ipv4",
        addresses.iter().copied().find(SocketAddr::is_ipv4),
    )
    .await;
    probe_tcp(
        &attempt_id,
        "tcp_ipv6",
        addresses.iter().copied().find(SocketAddr::is_ipv6),
    )
    .await;

    let client = match reqwest::Client::builder()
        .timeout(Duration::from_secs(6))
        .build()
    {
        Ok(client) => client,
        Err(_) => {
            native_probe_log(
                &attempt_id,
                "http_client",
                "BUILD_ERROR",
                None,
                started.elapsed(),
            );
            return;
        }
    };

    let probes = [
        (
            "native_status_get",
            reqwest::Method::GET,
            "/api/auth/status",
        ),
        (
            "native_login_preflight",
            reqwest::Method::OPTIONS,
            "/api/auth/login",
        ),
        (
            "native_empty_login_post",
            reqwest::Method::POST,
            "/api/auth/login",
        ),
    ];
    for (probe, method, path) in probes {
        let probe_started = Instant::now();
        native_probe_log(&attempt_id, probe, "START", None, started.elapsed());
        let mut request = client.request(method, format!("https://{LOGIN_HOST}{path}"));
        if page_origin != "unknown" {
            request = request.header(reqwest::header::ORIGIN, &page_origin);
        }
        if probe == "native_login_preflight" {
            request = request
                .header(reqwest::header::ACCESS_CONTROL_REQUEST_METHOD, "POST")
                .header(
                    reqwest::header::ACCESS_CONTROL_REQUEST_HEADERS,
                    "content-type",
                );
        } else if probe == "native_empty_login_post" {
            request = request
                .header(reqwest::header::CONTENT_TYPE, "application/json")
                .body("{}");
        }
        match request.send().await {
            Ok(response) => {
                let status = response.status().as_u16();
                let cors_result = if page_origin == "unknown" {
                    "HTTP_RESPONSE_ORIGIN_UNKNOWN"
                } else if response
                    .headers()
                    .get(reqwest::header::ACCESS_CONTROL_ALLOW_ORIGIN)
                    .and_then(|value| value.to_str().ok())
                    == Some(page_origin.as_str())
                {
                    "HTTP_RESPONSE_CORS_ALLOWED"
                } else {
                    "HTTP_RESPONSE_CORS_MISSING"
                };
                native_probe_log(
                    &attempt_id,
                    probe,
                    cors_result,
                    Some(status),
                    probe_started.elapsed(),
                );
            }
            Err(error) => native_probe_log(
                &attempt_id,
                probe,
                native_http_error_code(&error),
                None,
                probe_started.elapsed(),
            ),
        }
    }
}

#[cfg(test)]
mod tests {
    use super::{safe_attempt_id, safe_log_line, safe_page_origin, LoginDiagnostic, LoginStage};

    fn event() -> LoginDiagnostic {
        LoginDiagnostic {
            attempt_id: "1796790000000-1".into(),
            stage: LoginStage::FetchFailed,
            request_host: "dclaw.deepmega.cn".into(),
            request_scheme: "https".into(),
            page_origin: "http://tauri.localhost".into(),
            browser_major: Some(131),
            online: true,
            http_status: None,
            error_code: Some("ERR_CONNECTION_RESET".into()),
            error_name: Some("TYPE_ERROR".into()),
            probe: None,
            elapsed_ms: 32,
        }
    }

    #[test]
    fn logs_only_bounded_structural_fields() {
        let line = safe_log_line(&event()).expect("valid diagnostic");
        assert!(line.contains("stage=fetch_failed"));
        assert!(line.contains("host=dclaw.deepmega.cn"));
        assert!(line.contains("error_code=ERR_CONNECTION_RESET"));
    }

    #[test]
    fn rejects_fields_that_could_contain_credentials_or_log_injection() {
        let mut diagnostic = event();
        diagnostic.request_host = "dclaw.deepmega.cn/path?password=secret".into();
        assert!(safe_log_line(&diagnostic).is_none());

        diagnostic = event();
        diagnostic.error_code = Some("password=secret\nnext-line".into());
        assert!(safe_log_line(&diagnostic).is_none());

        diagnostic = event();
        diagnostic.page_origin = "http://tauri.localhost\npassword=secret".into();
        assert!(safe_log_line(&diagnostic).is_none());
        assert!(!safe_page_origin("http://untrusted.example"));
        assert!(!safe_attempt_id("123\npassword=secret"));
    }

    #[test]
    fn accepts_frontend_camel_case_event_contract() {
        let diagnostic: LoginDiagnostic = serde_json::from_value(serde_json::json!({
            "attemptId": "1796790000000-1",
            "stage": "fetch_failed",
            "requestHost": "dclaw.deepmega.cn",
            "requestScheme": "https",
            "pageOrigin": "http://tauri.localhost",
            "browserMajor": 131,
            "online": true,
            "httpStatus": null,
            "errorCode": "FETCH_REJECTED",
            "errorName": "TYPE_ERROR",
            "probe": null,
            "elapsedMs": 35
        }))
        .expect("frontend event must deserialize");

        assert!(safe_log_line(&diagnostic)
            .expect("safe diagnostic")
            .contains("stage=fetch_failed"));
    }
}
