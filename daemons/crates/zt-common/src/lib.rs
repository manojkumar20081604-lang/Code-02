//! zt-common: IPC frame protocol + TCP line server (Zero Two spec §2).
//!
//! Wire format is byte-compatible with `code02/ipc.py`:
//! - Request frame:  {id, target_daemon, action, timestamp, payload, auth}
//! - Response frame: {id, ok, result|error, timestamp}
//! - Error:          {code, retryable, message}
//! One connection per request, newline-delimited JSON (matches Python
//! `TcpTransport`). Named pipes can replace TCP later without changes.

use serde::{Deserialize, Serialize};
use serde_json::{json, Value};
use std::future::Future;
use std::sync::Arc;
use tokio::io::{AsyncBufReadExt, AsyncWriteExt, BufReader};
use tokio::net::TcpListener;

/// Structured daemon error (spec: code / retryable / message).
#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct ErrorInfo {
    pub code: String,
    pub retryable: bool,
    pub message: String,
}

impl ErrorInfo {
    pub fn new(code: impl Into<String>, retryable: bool, message: impl Into<String>) -> Self {
        Self { code: code.into(), retryable, message: message.into() }
    }
    pub fn invalid(message: impl Into<String>) -> Self {
        Self::new("invalid_payload", false, message)
    }
    pub fn not_found(message: impl Into<String>) -> Self {
        Self::new("not_found", false, message)
    }
    pub fn unknown_action(action: &str, daemon: &str) -> Self {
        Self::new("unknown_action", false, format!("{daemon} has no action '{action}'"))
    }
}

/// Daemon failure carrying structured error info.
#[derive(Debug)]
pub struct DaemonError(pub ErrorInfo);

impl std::fmt::Display for DaemonError {
    fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        write!(f, "{}: {}", self.0.code, self.0.message)
    }
}

impl std::error::Error for DaemonError {}

impl From<ErrorInfo> for DaemonError {
    fn from(info: ErrorInfo) -> Self {
        DaemonError(info)
    }
}

pub type DaemonResult<T> = Result<T, DaemonError>;

/// Request frame (mirrors Python `Frame`).
#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct Frame {
    pub id: String,
    pub target_daemon: String,
    pub action: String,
    pub timestamp: f64,
    #[serde(default)]
    pub payload: Value,
    #[serde(default)]
    pub auth: String,
}

impl Frame {
    pub fn to_line(&self) -> Vec<u8> {
        let mut s = serde_json::to_string(self).unwrap_or_default();
        s.push('\n');
        s.into_bytes()
    }
}

/// Response frame (mirrors Python `Response`).
#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct Response {
    pub id: String,
    pub ok: bool,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub result: Option<Value>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub error: Option<ErrorInfo>,
    pub timestamp: f64,
}

impl Response {
    pub fn success(id: &str, result: Value) -> Self {
        Self {
            id: id.to_string(), ok: true, result: Some(result), error: None,
            timestamp: now_secs(),
        }
    }
    pub fn failure(id: &str, error: ErrorInfo) -> Self {
        Self {
            id: id.to_string(), ok: false, result: None, error: Some(error),
            timestamp: now_secs(),
        }
    }
    pub fn to_line(&self) -> Vec<u8> {
        let mut s = serde_json::to_string(self).unwrap_or_default();
        s.push('\n');
        s.into_bytes()
    }
}

pub fn now_secs() -> f64 {
    std::time::SystemTime::now()
        .duration_since(std::time::UNIX_EPOCH)
        .map(|d| d.as_secs_f64())
        .unwrap_or(0.0)
}

/// Handler signature: (action, payload) -> result JSON.
pub type Handler = Arc<dyn Fn(String, Value) -> DaemonResult<Value> + Send + Sync>;

/// Serve one daemon on loopback TCP. `token` (CODE02_DAEMON_TOKEN) is
/// enforced when non-empty — same semantics as the Python server.
pub async fn serve(
    daemon: &str,
    port: u16,
    token: String,
    handler: Handler,
) -> anyhow::Result<()> {
    let listener = TcpListener::bind(("127.0.0.1", port)).await?;
    tracing::info!(daemon, port, "daemon listening on 127.0.0.1:{port}");
    loop {
        let (socket, _addr) = listener.accept().await?;
        let handler = handler.clone();
        let token = token.clone();
        let daemon_name = daemon.to_string();
        tokio::spawn(async move {
            let _ = handle_conn(socket, &daemon_name, &token, handler).await;
        });
    }
}

async fn handle_conn(
    socket: tokio::net::TcpStream,
    daemon: &str,
    token: &str,
    handler: Handler,
) -> anyhow::Result<()> {
    let (mut rd, mut wr) = socket.into_split();
    let mut reader = BufReader::new(&mut rd);
    // Python client sends exactly one frame per connection; loop anyway
    // so persistent connections also work.
    loop {
        let mut line = String::new();
        let n = reader.read_line(&mut line).await?;
        if n == 0 {
            break;
        }
        let resp = dispatch(&line, daemon, token, &handler);
        wr.write_all(&resp.to_line()).await?;
        wr.flush().await?;
        if !line.ends_with('\n') {
            break;
        }
    }
    Ok(())
}

fn dispatch(line: &str, daemon: &str, token: &str, handler: &Handler) -> Response {
    let frame: Frame = match serde_json::from_str(line) {
        Ok(f) => f,
        Err(e) => {
            return Response::failure(
                "unknown",
                ErrorInfo::invalid(format!("malformed frame: {e}")),
            )
        }
    };
    if !token.is_empty() && frame.auth != token {
        return Response::failure(
            &frame.id,
            ErrorInfo::new("unauthorized", false, "daemon token mismatch"),
        );
    }
    if frame.target_daemon != daemon {
        return Response::failure(
            &frame.id,
            ErrorInfo::new(
                "unknown_daemon",
                false,
                format!("frame targets {} but this is {}", frame.target_daemon, daemon),
            ),
        );
    }
    let payload = if frame.payload.is_null() {
        json!({})
    } else {
        frame.payload
    };
    match handler(frame.action.clone(), payload) {
        Ok(result) => Response::success(&frame.id, result),
        Err(DaemonError(info)) => Response::failure(&frame.id, info),
    }
}

/// Standard ping payload reply.
pub fn ping_result(daemon: &str) -> Value {
    json!({"status": "ok", "daemon": daemon})
}

/// Run `handler` on a blocking thread (spawn_blocking per spec §2:
/// heavy/fs work must never stall the tokio runtime).
pub async fn run_blocking<F, T>(f: F) -> T
where
    F: FnOnce() -> T + Send + 'static,
    T: Send + 'static,
{
    tokio::task::spawn_blocking(f)
        .await
        .expect("blocking task panicked")
}

/// Parse --port / env config for a daemon binary.
pub fn port_from_args(default: u16) -> u16 {
    let mut args = std::env::args();
    while let Some(a) = args.next() {
        if a == "--port" {
            if let Some(v) = args.next() {
                if let Ok(p) = v.parse() {
                    return p;
                }
            }
        }
    }
    match std::env::var("CODE02_DAEMON_PORT") {
        Ok(v) => v.parse().unwrap_or(default),
        Err(_) => default,
    }
}

pub fn init_tracing() {
    let _ = tracing_subscriber::fmt()
        .with_env_filter(tracing_subscriber::EnvFilter::from_default_env())
        .try_init();
}

/// Convenience: build a handler closure from a plain function.
pub fn handler<F>(f: F) -> Handler
where
    F: Fn(String, Value) -> DaemonResult<Value> + Send + Sync + 'static,
{
    Arc::new(f)
}

/// Assert a future compiles (keeps the helper used in docs/tests).
#[allow(dead_code)]
async fn _assert_future<F: Future>(_: F) {}
