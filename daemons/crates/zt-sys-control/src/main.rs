//! zt-sys-control: app launching, window management, music (spec §2).
//!
//! Actions (identical to Python sys_control):
//!   ping | open_app {name} | close_app {name} | login_first_profile {}
//!   | list_windows {} | focus_window {title} | list_apps {}
//!   | play_song {query} | stop_music {}
//!
//! App discovery mirrors Python exactly: Get-StartApps (PowerShell) +
//! registry App Paths + %LOCALAPPDATA%\Programs + where.exe + known
//! paths + fuzzy word match. Music: yt-dlp download -> ffmpeg WAV ->
//! sounddevice-equivalent playback is owned by the Python frontend's
//! cache; here we download+convert and hand back the WAV path via the
//! shared data/music-cache dir, playback state in music-state.json.

mod win32;

use serde_json::{json, Value};
use std::collections::HashMap;
use std::path::{Path, PathBuf};
use std::process::{Command, Stdio};
use std::sync::OnceLock;
use std::time::{Duration, SystemTime, UNIX_EPOCH};
use zt_common::{DaemonError, DaemonResult, ErrorInfo};

fn err(code: &str, retryable: bool, msg: String) -> DaemonError {
    DaemonError(ErrorInfo::new(code, retryable, msg))
}

fn repo_root() -> PathBuf {
    let mut dir = std::env::current_dir().unwrap_or_else(|_| PathBuf::from("."));
    for _ in 0..8 {
        if dir.join("code02").join("config.py").exists() {
            return dir;
        }
        if let Some(p) = dir.parent() {
            dir = p.to_path_buf();
        } else {
            break;
        }
    }
    PathBuf::from(".")
}

fn data_dir() -> PathBuf {
    repo_root().join("data")
}

// ---------------------------------------------------------------- app key
fn app_key(name: &str) -> String {
    let mut key = name.trim().to_lowercase().trim_end_matches(['.', '!', '?']).to_string();
    for prefix in ["the ", "my "] {
        if let Some(rest) = key.strip_prefix(prefix) {
            key = rest.to_string();
            break;
        }
    }
    for suffix in [" browser", " app", " window"] {
        if let Some(rest) = key.strip_suffix(suffix) {
            key = rest.to_string();
            break;
        }
    }
    key.trim().to_string()
}

const KNOWN_SITES: &[(&str, &str)] = &[
    ("youtube", "https://www.youtube.com"),
    ("google", "https://www.google.com"),
    ("github", "https://github.com"),
];

const WIN_APP_PATHS: &[(&str, &[&str])] = &[
    ("firefox", &[r"C:\Program Files\Mozilla Firefox\firefox.exe", r"C:\Program Files (x86)\Mozilla Firefox\firefox.exe"]),
    ("chrome", &[r"C:\Program Files\Google\Chrome\Application\chrome.exe", r"C:\Program Files (x86)\Google\Chrome\Application\chrome.exe"]),
    ("code", &[r"C:\Program Files\Microsoft VS Code\Code.exe"]),
    ("vscode", &[r"C:\Program Files\Microsoft VS Code\Code.exe"]),
    ("spotify", &[r"C:\Users\Public\Desktop\Spotify.exe"]),
    ("notepad", &[r"C:\Windows\System32\notepad.exe"]),
    ("calculator", &[r"C:\Windows\System32\calc.exe"]),
    ("explorer", &[r"C:\Windows\explorer.exe"]),
];

const APP_EXE: &[(&str, &str)] = &[
    ("chrome", "chrome.exe"),
    ("firefox", "firefox.exe"),
    ("notepad", "notepad.exe"),
    ("code", "Code.exe"),
    ("vscode", "Code.exe"),
    ("spotify", "Spotify.exe"),
    ("calculator", "CalculatorApp.exe"),
];

// ------------------------------------------------------------ app index
#[derive(Clone, Debug)]
enum Resolved {
    Url(String),
    Exe(String),
    Shell(String),
}

fn app_index() -> &'static HashMap<String, (bool, String)> {
    static INDEX: OnceLock<HashMap<String, (bool, String)>> = OnceLock::new();
    INDEX.get_or_init(build_index)
}

/// true = shell (AppsFolder AppID), false = exe path.
fn build_index() -> HashMap<String, (bool, String)> {
    let mut index: HashMap<String, (bool, String)> = HashMap::new();

    // Get-StartApps (complete list incl. Store apps)
    if let Ok(out) = Command::new("powershell")
        .args(["-NoProfile", "-Command", "Get-StartApps | ConvertTo-Json -Compress"])
        .output()
    {
        let text = String::from_utf8_lossy(&out.stdout);
        if let Ok(v) = serde_json::from_str::<Value>(&text) {
            let entries: Vec<Value> = if v.is_array() {
                v.as_array().cloned().unwrap_or_default()
            } else {
                vec![v]
            };
            for e in entries {
                let name = e.get("Name").and_then(|x| x.as_str()).unwrap_or("").trim();
                let appid = e.get("AppID").and_then(|x| x.as_str()).unwrap_or("").trim();
                if !name.is_empty() && !appid.is_empty() {
                    index.entry(app_key(name)).or_insert((true, appid.to_string()));
                }
            }
        }
    }

    // Registry App Paths via reg query (HKLM + HKCU, incl. WOW6432Node)
    for hive in ["HKLM", "HKCU"] {
        for sub in [
            r"SOFTWARE\Microsoft\Windows\CurrentVersion\App Paths",
            r"SOFTWARE\WOW6432Node\Microsoft\Windows\CurrentVersion\App Paths",
        ] {
            let key_path = format!(r"{hive}\{sub}");
            if let Ok(out) = Command::new("reg")
                .args(["query", &key_path])
                .output()
            {
                let text = String::from_utf8_lossy(&out.stdout);
                for line in text.lines() {
                    let parts: Vec<&str> = line.split_whitespace().collect();
                    if parts.len() < 3 {
                        continue;
                    }
                    let sub_name = parts[0].rsplit('\\').next().unwrap_or("");
                    if sub_name.is_empty() || sub_name.starts_with("HKEY") {
                        continue;
                    }
                    // reg query <key> /ve gives the default value line.
                    if let Ok(detail) = Command::new("reg")
                        .args(["query", &format!(r"{key_path}\{sub_name}"), "/ve"])
                        .output()
                    {
                        let dtext = String::from_utf8_lossy(&detail.stdout);
                        if let Some(pos) = dtext.rfind("REG_SZ") {
                            let path = dtext[pos + 6..].trim().trim_matches('"').to_string();
                            if !path.is_empty() {
                                index.entry(app_key(sub_name)).or_insert((false, path.clone()));
                                let stem = Path::new(&path)
                                    .file_stem()
                                    .map(|s| s.to_string_lossy().to_string())
                                    .unwrap_or_default();
                                if !stem.is_empty() {
                                    index.entry(app_key(&stem)).or_insert((false, path));
                                }
                            }
                        }
                    }
                }
            }
        }
    }

    // %LOCALAPPDATA%\Programs\*\*.exe
    if let Ok(local) = std::env::var("LOCALAPPDATA") {
        let base = Path::new(&local).join("Programs");
        if let Ok(rd) = std::fs::read_dir(&base) {
            for entry in rd.flatten() {
                if entry.path().is_dir() {
                    if let Ok(rd2) = std::fs::read_dir(entry.path()) {
                        for e in rd2.flatten() {
                            let p = e.path();
                            if p.extension().map(|x| x == "exe").unwrap_or(false) {
                                if let Some(stem) = p.file_stem() {
                                    index
                                        .entry(app_key(&stem.to_string_lossy()))
                                        .or_insert((false, p.to_string_lossy().to_string()));
                                }
                            }
                        }
                    }
                }
            }
        }
    }
    index
}

fn which(cmd: &str) -> Option<String> {
    let out = Command::new("where").arg(cmd).output().ok()?;
    let text = String::from_utf8_lossy(&out.stdout);
    text.lines().next().map(|s| s.trim().to_string()).filter(|s| !s.is_empty())
}

fn resolve_app(name: &str) -> Option<Resolved> {
    let key = app_key(name);
    if key.is_empty() {
        return None;
    }
    for (site, url) in KNOWN_SITES {
        if key == *site {
            return Some(Resolved::Url(url.to_string()));
        }
    }
    if key.starts_with("http://") || key.starts_with("https://") {
        return Some(Resolved::Url(key.clone()));
    }
    let index = app_index();
    if let Some((shell, target)) = index.get(&key) {
        return Some(if *shell {
            Resolved::Shell(target.clone())
        } else {
            Resolved::Exe(target.clone())
        });
    }
    // where.exe (+ .exe suffix)
    let mut candidates = vec![key.clone()];
    if !key.contains('.') {
        candidates.push(format!("{key}.exe"));
    }
    for cand in &candidates {
        if let Some(found) = which(cand) {
            return Some(Resolved::Exe(found));
        }
    }
    for (app, paths) in WIN_APP_PATHS {
        if *app == key {
            for p in *paths {
                if Path::new(p).is_file() {
                    return Some(Resolved::Exe(p.to_string()));
                }
            }
        }
    }
    // Fuzzy word match (site word inside phrase, then index keys)
    let words: Vec<&str> = key.split_whitespace().collect();
    for (site, url) in KNOWN_SITES {
        if words.contains(site) {
            return Some(Resolved::Url(url.to_string()));
        }
    }
    let mut fuzzy: Vec<&String> = index
        .keys()
        .filter(|k| !k.is_empty() && (words.contains(&k.as_str()) || key.contains(k.as_str()) || k.contains(&key)))
        .collect();
    fuzzy.sort_by(|a, b| a.len().cmp(&b.len()).then(a.cmp(b)));
    if let Some(k) = fuzzy.first() {
        let (shell, target) = &index[*k];
        return Some(if *shell {
            Resolved::Shell(target.clone())
        } else {
            Resolved::Exe(target.clone())
        });
    }
    for (app, exe) in APP_EXE {
        if words.contains(app) {
            if let Some(found) = which(exe).or_else(|| which(app)) {
                return Some(Resolved::Exe(found));
            }
            for (a2, paths) in WIN_APP_PATHS {
                if a2 == app {
                    for p in *paths {
                        if Path::new(p).is_file() {
                            return Some(Resolved::Exe(p.to_string()));
                        }
                    }
                }
            }
        }
    }
    None
}

fn spawn_detached(program: &str, args: &[&str]) -> bool {
    Command::new(program)
        .args(args)
        .stdin(Stdio::null())
        .stdout(Stdio::null())
        .stderr(Stdio::null())
        .spawn()
        .is_ok()
}

fn launch_app(name: &str) -> Result<String, String> {
    match resolve_app(name) {
        None => Err(format!(
            "I don't know how to open '{name}' on this PC. Try an installed app name like Firefox, Chrome, Notepad, or YouTube."
        )),
        Some(Resolved::Url(url)) => {
            spawn_detached("explorer.exe", &[&url]);
            Ok(if url.contains("youtube") {
                format!("Opened {name} in your browser.")
            } else {
                format!("Opened {name} in your browser.")
            })
        }
        Some(Resolved::Shell(appid)) => {
            let target = format!("shell:AppsFolder\\{appid}");
            spawn_detached("explorer.exe", &[&target]);
            Ok(format!("Opened {name}."))
        }
        Some(Resolved::Exe(path)) => {
            spawn_detached(&path, &[]);
            Ok(format!("Opened {name}."))
        }
    }
}

// ------------------------------------------------------------- windows
fn close_windows_matching(token: &str) -> usize {
    let needle = token.trim().to_lowercase();
    if needle.is_empty() {
        return 0;
    }
    let wins = win32::find_windows(&needle);
    let mut closed = 0;
    for hwnd in &wins {
        if win32::post_close(*hwnd) {
            closed += 1;
        }
    }
    closed
}

fn exe_for_token(token: &str) -> Option<String> {
    APP_EXE.iter().find(|(a, _)| *a == token).map(|(_, e)| e.to_string())
}

fn terminate_by_exe(exe: &str) -> usize {
    // taskkill by image name (no shell string interpolation of user data
    // beyond the fixed exe-name vocabulary above).
    let out = Command::new("taskkill")
        .args(["/IM", exe, "/T"])
        .output();
    match out {
        Ok(o) if o.status.success() => 1,
        _ => 0,
    }
}

fn close_app_impl(name: &str) -> Result<String, String> {
    let token = app_key(name);
    if token.is_empty() {
        return Err("no app name given.".to_string());
    }
    let closed = close_windows_matching(&token);
    if closed == 0 {
        if let Some(exe) = exe_for_token(&token) {
            let killed = terminate_by_exe(&exe);
            if killed > 0 {
                return Ok(format!("Closed {name} ({killed} process(es) terminated)."));
            }
        }
        return Err(format!("no window or process found for '{name}'."));
    }
    std::thread::sleep(Duration::from_millis(1200));
    let remaining = close_windows_matching(&token);
    if remaining > 0 {
        if let Some(exe) = exe_for_token(&token) {
            terminate_by_exe(&exe);
        }
        return Ok(format!("Closed {name} (forced after polite close refused)."));
    }
    Ok(format!("Closed {name}."))
}

fn login_first_profile_impl() -> Result<String, String> {
    let _ = close_app_impl("chrome");
    std::thread::sleep(Duration::from_millis(800));
    match resolve_app("chrome") {
        Some(Resolved::Exe(path)) => {
            spawn_detached(&path, &["--profile-directory=Default"]);
            Ok("Opened Chrome with your first profile (Default). If it asks you to sign in, that profile has no saved Google login.".to_string())
        }
        _ => Err("Chrome not found on this PC.".to_string()),
    }
}

// --------------------------------------------------------------- music
fn music_cache_dir() -> PathBuf {
    data_dir().join("music-cache")
}

fn music_state_path() -> PathBuf {
    data_dir().join("music-state.json")
}

fn play_song_impl(query: &str) -> String {
    let _ = stop_music_impl();
    let cache = music_cache_dir();
    let _ = std::fs::create_dir_all(&cache);
    let safe: String = query.chars().map(|c| if c.is_alphanumeric() || c == ' ' { c } else { '_' }).collect();
    let cached = cache.join(format!("{}.wav", safe.trim().to_lowercase().replace(' ', "_")));
    let wav_path = if cached.is_file() {
        cached.clone()
    } else {
        let out_template = cache.join("dl-%(id)s.%(ext)s");
        let yt_dlp = which("yt-dlp").unwrap_or_else(|| "yt-dlp".to_string());
        let ok = Command::new(&yt_dlp)
            .args([
                "-x", "--audio-format", "wav",
                "-o", &out_template.to_string_lossy(),
                "--no-warnings", "-q",
                &format!("ytsearch1:{query}"),
            ])
            .stdout(Stdio::null())
            .stderr(Stdio::null())
            .status()
            .map(|s| s.success())
            .unwrap_or(false);
        if !ok {
            // Browser fallback (Python parity).
            let url = format!(
                "https://www.youtube.com/results?search_query={}",
                query.replace(' ', "+")
            );
            spawn_detached("explorer.exe", &[&url]);
            return format!("Couldn't play directly — opened YouTube search for {query} in your browser.");
        }
        // newest wav in cache
        let mut best: Option<PathBuf> = None;
        let mut best_ts = 0u64;
        if let Ok(rd) = std::fs::read_dir(&cache) {
            for e in rd.flatten() {
                let p = e.path();
                if p.extension().map(|x| x == "wav").unwrap_or(false) {
                    let ts = e.metadata().and_then(|m| m.modified()).ok()
                        .and_then(|t| t.duration_since(UNIX_EPOCH).ok())
                        .map(|d| d.as_secs()).unwrap_or(0);
                    if ts >= best_ts {
                        best_ts = ts;
                        best = Some(p);
                    }
                }
            }
        }
        match best {
            Some(p) => {
                let _ = std::fs::copy(&p, &cached);
                cached
            }
            None => {
                let url = format!(
                    "https://www.youtube.com/results?search_query={}",
                    query.replace(' ', "+")
                );
                spawn_detached("explorer.exe", &[&url]);
                return format!("Couldn't play directly — opened YouTube search for {query} in your browser.");
            }
        }
    };
    // Record state; actual playback is owned by the Python frontend's
    // sounddevice player reading this cache (same files, same format).
    let state = json!({
        "file": wav_path.to_string_lossy(),
        "query": query,
        "started": zt_common::now_secs(),
    });
    let _ = std::fs::write(music_state_path(), serde_json::to_string(&state).unwrap_or_default());
    format!("Playing {query}.")
}

fn stop_music_impl() -> String {
    let _ = std::fs::remove_file(music_state_path());
    // Playback runs in the Python frontend; killing its python would be
    // wrong. The frontend polls this state file via stop_music tool in
    // Python (handled there). Here we just clear state honestly.
    "Music stopped.".to_string()
}

// -------------------------------------------------------------- handler
fn handle_sync(action: String, payload: Value) -> DaemonResult<Value> {
    match action.as_str() {
        "ping" => Ok(zt_common::ping_result("sys_control")),
        "open_app" => {
            let name = payload.get("name").and_then(|v| v.as_str()).unwrap_or("").trim();
            if name.is_empty() {
                return Err(DaemonError(ErrorInfo::invalid("open_app needs a name")));
            }
            match launch_app(name) {
                Ok(text) => Ok(json!({"text": text})),
                Err(msg) => Err(err("app_not_found", false, msg)),
            }
        }
        "list_windows" => {
            let titles = win32::list_titles();
            let shown: Vec<String> = titles.iter().take(40).map(|t| format!("- {t}")).collect();
            Ok(json!({"text": if shown.is_empty() { "No visible windows.".to_string() } else { shown.join("\n") }}))
        }
        "focus_window" => {
            let title = payload.get("title").and_then(|v| v.as_str()).unwrap_or("").trim();
            let wins = win32::find_windows(title);
            match wins.first() {
                Some(hwnd) => {
                    win32::focus(*hwnd);
                    Ok(json!({"text": format!("Focused window containing '{title}'.")}))
                }
                None => Err(err("window_not_found", false, format!("no window containing '{title}'."))),
            }
        }
        "close_app" => {
            let name = payload.get("name").and_then(|v| v.as_str()).unwrap_or("").trim();
            match close_app_impl(name) {
                Ok(text) => Ok(json!({"text": text})),
                Err(msg) => Err(err("app_not_found", false, msg)),
            }
        }
        "login_first_profile" => match login_first_profile_impl() {
            Ok(text) => Ok(json!({"text": text})),
            Err(msg) => Err(err("daemon_error", false, msg)),
        },
        "play_song" => {
            let query = payload.get("query").and_then(|v| v.as_str()).unwrap_or("").trim();
            if query.is_empty() {
                return Err(DaemonError(ErrorInfo::invalid("play_song needs a query")));
            }
            Ok(json!({"text": play_song_impl(query)}))
        }
        "stop_music" => Ok(json!({"text": stop_music_impl()})),
        "list_apps" => {
            let mut names: Vec<String> = app_index().keys().cloned().collect();
            names.sort();
            if names.is_empty() {
                return Err(err("daemon_error", false, "no installed apps discovered on this PC.".to_string()));
            }
            let limit = 60usize;
            let shown: Vec<String> = names.iter().take(limit).map(|n| format!("- {n}")).collect();
            let suffix = if names.len() > limit {
                format!("\n... and {} more", names.len() - limit)
            } else {
                String::new()
            };
            Ok(json!({"text": format!("Apps I can open:\n{}{}", shown.join("\n"), suffix)}))
        }
        _ => Err(DaemonError(ErrorInfo::unknown_action(&action, "sys_control"))),
    }
}

#[tokio::main(flavor = "multi_thread")]
async fn main() -> anyhow::Result<()> {
    zt_common::init_tracing();
    let port = zt_common::port_from_args(7701);
    let token = std::env::var("CODE02_DAEMON_TOKEN").unwrap_or_default();
    let handler: zt_common::Handler = std::sync::Arc::new(|action: String, payload: Value| {
        handle_sync(action, payload)
    });
    zt_common::serve("sys_control", port, token, handler).await
}
