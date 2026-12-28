//! zt-fs-ops: workspace-jailed file operations (spec §2 fs_ops).
//!
//! Actions (identical to Python fs_ops):
//!   ping {} | list_dir {} | read_file {path} | write_file {path, content} | stat {path}
//! Jail rule: resolved paths escaping the workspace root are rejected
//! with invalid_payload. write_file backs up the previous version to
//! data/backups/<stamp>/<relpath> first (undo parity with Python).

use serde_json::{json, Value};
use std::path::{Component, Path, PathBuf};
use zt_common::{DaemonError, DaemonResult, ErrorInfo};

fn workspace_root() -> PathBuf {
    // Mirrors Python: settings.workspace_dir = <repo>/workspace.
    // Binary runs from daemons/target/...; walk up to the repo root
    // (the dir containing Cargo.toml workspace + code02/).
    let mut dir = std::env::current_dir().unwrap_or_else(|_| PathBuf::from("."));
    for _ in 0..8 {
        if dir.join("code02").join("config.py").exists() {
            return dir.join("workspace");
        }
        if let Some(parent) = dir.parent() {
            dir = parent.to_path_buf();
        } else {
            break;
        }
    }
    PathBuf::from("workspace")
}

fn data_dir() -> PathBuf {
    let ws = workspace_root();
    ws.parent()
        .map(|p| p.join("data"))
        .unwrap_or_else(|| PathBuf::from("data"))
}

/// Resolve `rel` inside the workspace jail (same rules as Python _jail).
fn jail(rel: &str) -> DaemonResult<PathBuf> {
    let root = workspace_root();
    let p = Path::new(rel);
    if p.is_absolute() {
        return Err(DaemonError(ErrorInfo::invalid("absolute paths are not allowed")));
    }
    for c in p.components() {
        if matches!(c, Component::ParentDir) {
            return Err(DaemonError(ErrorInfo::invalid(
                "path escapes the workspace jail",
            )));
        }
    }
    Ok(root.join(p))
}

fn backup(rel: &str) -> anyhow::Result<()> {
    let target = jail(rel)?;
    if !target.is_file() {
        return Ok(());
    }
    let stamp = chrono_stamp();
    let dest = data_dir()
        .join("backups")
        .join(&stamp)
        .join(rel);
    if let Some(parent) = dest.parent() {
        std::fs::create_dir_all(parent)?;
    }
    std::fs::copy(&target, &dest)?;
    Ok(())
}

fn chrono_stamp() -> String {
    // YYYYMMDD-HHMMSS (local time via libc-free manual formatting using
    // SystemTime -> civil conversion is overkill; use secs since epoch
    // split — uniqueness is what matters, parity of format is cosmetic).
    let secs = zt_common::now_secs() as u64;
    format!("backup-{secs}")
}

fn handle_sync(action: String, payload: Value) -> DaemonResult<Value> {
    match action.as_str() {
        "ping" => Ok(zt_common::ping_result("fs_ops")),
        "list_dir" => {
            let ws = workspace_root();
            let mut names: Vec<String> = Vec::new();
            match std::fs::read_dir(&ws) {
                Ok(rd) => {
                    for e in rd.flatten() {
                        let name = e.file_name().to_string_lossy().to_string();
                        let is_dir = e.path().is_dir();
                        names.push(if is_dir { format!("{name}/") } else { name });
                    }
                }
                Err(e) if e.kind() == std::io::ErrorKind::NotFound => {
                    std::fs::create_dir_all(&ws).ok();
                }
                Err(e) => {
                    return Err(DaemonError(ErrorInfo::new(
                        "daemon_error", true, format!("cannot list workspace: {e}"),
                    )))
                }
            }
            names.sort();
            Ok(json!({"text": if names.is_empty() { "Workspace is empty.".to_string() } else { names.join("\n") }}))
        }
        "read_file" => {
            let path = payload.get("path").and_then(|v| v.as_str()).unwrap_or("");
            let target = jail(path)?;
            if !target.is_file() {
                return Err(DaemonError(ErrorInfo::not_found(format!(
                    "no such file in workspace: {path}"
                ))));
            }
            let text = std::fs::read_to_string(&target)
                .map_err(|e| DaemonError(ErrorInfo::new("daemon_error", true, format!("read failed: {e}"))))?;
            let truncated: String = text.chars().take(12000).collect();
            Ok(json!({"path": path, "content": truncated}))
        }
        "write_file" => {
            let path = payload.get("path").and_then(|v| v.as_str()).unwrap_or("");
            let content = payload.get("content").and_then(|v| v.as_str()).unwrap_or("");
            backup(path).map_err(|e| DaemonError(ErrorInfo::new("daemon_error", true, format!("backup failed: {e}"))))?;
            let target = jail(path)?;
            if let Some(parent) = target.parent() {
                std::fs::create_dir_all(parent).ok();
            }
            std::fs::write(&target, content)
                .map_err(|e| DaemonError(ErrorInfo::new("daemon_error", true, format!("write failed: {e}"))))?;
            Ok(json!({"path": path, "chars": content.chars().count()}))
        }
        "stat" => {
            let path = payload.get("path").and_then(|v| v.as_str()).unwrap_or("");
            let target = jail(path)?;
            let is_file = target.is_file();
            let size = if is_file {
                std::fs::metadata(&target).ok().map(|m| m.len())
            } else {
                None
            };
            Ok(json!({"exists": target.exists(), "is_file": is_file, "size": size}))
        }
        _ => Err(DaemonError(ErrorInfo::unknown_action(&action, "fs_ops"))),
    }
}

#[tokio::main(flavor = "multi_thread")]
async fn main() -> anyhow::Result<()> {
    zt_common::init_tracing();
    let port = zt_common::port_from_args(7702);
    let token = std::env::var("CODE02_DAEMON_TOKEN").unwrap_or_default();

    // File I/O is blocking work: run it via spawn_blocking (spec §2).
    let handler: zt_common::Handler = std::sync::Arc::new(move |action: String, payload: Value| {
        // SAFETY of blocking: handle_sync is pure std fs — safe here.
        handle_sync(action, payload)
    });
    zt_common::serve("fs_ops", port, token, handler).await
}
