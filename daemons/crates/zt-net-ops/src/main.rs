//! zt-net-ops: connectivity probes (spec §2 net_ops). No shell.
//! Actions: ping | dns_resolve {host} | port_probe {host, ports}
//!          | public_ip {} | health_check {}
//! Mirrors Python net_ops semantics + structured errors.

use serde_json::{json, Value};
use std::net::{TcpStream, ToSocketAddrs};
use std::time::Duration;
use zt_common::{DaemonError, DaemonResult, ErrorInfo};

fn err(code: &str, retryable: bool, msg: String) -> DaemonError {
    DaemonError(ErrorInfo::new(code, retryable, msg))
}

fn handle_sync(action: String, payload: Value) -> DaemonResult<Value> {
    match action.as_str() {
        "ping" => Ok(zt_common::ping_result("net_ops")),
        "dns_resolve" => {
            let host = payload.get("host").and_then(|v| v.as_str()).unwrap_or("").trim();
            if host.is_empty() {
                return Err(DaemonError(ErrorInfo::invalid("dns_resolve needs a host")));
            }
            let mut addrs: Vec<String> = Vec::new();
            match (host, 0u16).to_socket_addrs() {
                Ok(iter) => {
                    for a in iter {
                        let s = a.ip().to_string();
                        if !addrs.contains(&s) {
                            addrs.push(s);
                        }
                    }
                }
                Err(e) => {
                    return Err(err("dns_error", true, format!("cannot resolve {host}: {e}")));
                }
            }
            addrs.sort();
            Ok(json!({"host": host, "addresses": addrs}))
        }
        "port_probe" => {
            let host = payload
                .get("host")
                .and_then(|v| v.as_str())
                .map(|s| s.trim())
                .filter(|s| !s.is_empty())
                .unwrap_or("127.0.0.1")
                .to_string();
            let ports: Vec<u16> = payload
                .get("ports")
                .and_then(|v| v.as_array())
                .map(|arr| {
                    arr.iter()
                        .filter_map(|v| v.as_u64())
                        .filter(|&p| p > 0 && p < 65536)
                        .map(|p| p as u16)
                        .take(64)
                        .collect()
                })
                .unwrap_or_else(|| vec![80, 443]);
            let mut open: Vec<u16> = Vec::new();
            for port in ports {
                let addr = format!("{host}:{port}");
                if let Ok(mut addrs) = addr.to_socket_addrs() {
                    if let Some(sa) = addrs.next() {
                        if TcpStream::connect_timeout(&sa, Duration::from_millis(1500)).is_ok() {
                            open.push(port);
                        }
                    }
                }
            }
            Ok(json!({"host": host, "open": open}))
        }
        "public_ip" => {
            let client = reqwest::blocking::Client::builder()
                .timeout(Duration::from_secs(8))
                .build()
                .map_err(|e| err("network_error", true, format!("public IP lookup failed: {e}")))?;
            let resp = client
                .get("https://api.ipify.org?format=text")
                .send()
                .map_err(|e| err("network_error", true, format!("public IP lookup failed: {e}")))?;
            let text = resp
                .error_for_status()
                .map_err(|e| err("network_error", true, format!("public IP lookup failed: {e}")))?
                .text()
                .map_err(|e| err("network_error", true, format!("public IP lookup failed: {e}")))?;
            Ok(json!({"ip": text.trim()}))
        }
        "health_check" => {
            let online = ("connectivitycheck.gstatic.com", 80)
                .to_socket_addrs()
                .ok()
                .and_then(|mut it| it.next())
                .map(|sa| TcpStream::connect_timeout(&sa, Duration::from_secs(3)).is_ok())
                .unwrap_or(false);
            Ok(json!({"online": online}))
        }
        _ => Err(DaemonError(ErrorInfo::unknown_action(&action, "net_ops"))),
    }
}

#[tokio::main(flavor = "multi_thread")]
async fn main() -> anyhow::Result<()> {
    zt_common::init_tracing();
    let port = zt_common::port_from_args(7703);
    let token = std::env::var("CODE02_DAEMON_TOKEN").unwrap_or_default();
    let handler: zt_common::Handler = std::sync::Arc::new(|action: String, payload: Value| {
        handle_sync(action, payload)
    });
    zt_common::serve("net_ops", port, token, handler).await
}
