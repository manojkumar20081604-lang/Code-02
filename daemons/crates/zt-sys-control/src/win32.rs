//! Minimal Win32 FFI (windows-gnu import libs: user32/kernel32).
//! Only the window APIs sys_control needs: enumerate visible windows,
//! get titles, focus, post WM_CLOSE.

use std::ffi::OsString;
use std::os::windows::ffi::OsStringExt;

pub type HWND = *mut std::ffi::c_void;
pub type WNDENUMPROC = unsafe extern "system" fn(hwnd: HWND, lparam: isize) -> i32;

#[link(name = "user32")]
extern "system" {
    fn EnumWindows(lpEnumFunc: WNDENUMPROC, lParam: isize) -> i32;
    fn IsWindowVisible(hwnd: HWND) -> i32;
    fn GetWindowTextW(hwnd: HWND, lpString: *mut u16, nMaxCount: i32) -> i32;
    fn SetForegroundWindow(hwnd: HWND) -> i32;
    fn PostMessageW(hwnd: HWND, msg: u32, wparam: usize, lparam: isize) -> i32;
    fn ShowWindow(hwnd: HWND, nCmdShow: i32) -> i32;
}

#[link(name = "shell32")]
extern "system" {
    fn ShellExecuteW(
        hwnd: HWND,
        lpOperation: *const u16,
        lpFile: *const u16,
        lpParameters: *const u16,
        lpDirectory: *const u16,
        nShowCmd: i32,
    ) -> isize;
}

const SW_SHOWNORMAL: i32 = 1;

/// Resolve the default browser executable from the https UserChoice
/// ProgId open-command (ChromeHTML -> chrome.exe). Returns None when
/// the association is missing/unparseable.
pub fn default_browser_exe() -> Option<String> {
    let prog_id = std::process::Command::new("reg")
        .args([
            "query",
            r"HKCU\Software\Microsoft\Windows\Shell\Associations\UrlAssociations\https\UserChoice",
            "/v", "ProgId",
        ])
        .output()
        .ok()?;
    let text = String::from_utf8_lossy(&prog_id.stdout);
    let prog = text
        .lines()
        .find_map(|l| l.split("REG_SZ").nth(1))
        .map(|s| s.trim().to_string())
        .filter(|s| !s.is_empty())?;
    let key = format!(r"HKCR\{prog}\shell\open\command");
    let out = std::process::Command::new("reg")
        .args(["query", &key, "/ve"])
        .output()
        .ok()?;
    let text = String::from_utf8_lossy(&out.stdout);
    let cmd = text
        .lines()
        .find_map(|l| l.split("REG_SZ").nth(1))?
        .trim()
        .trim_matches('"');
    // Command looks like: C:\...\chrome.exe --single-argument %1
    let exe = cmd.split('"').next().unwrap_or(cmd).trim();
    let exe = exe.split(" --").next().unwrap_or(exe).trim();
    if exe.is_empty() {
        None
    } else {
        Some(exe.to_string())
    }
}

/// Open a URL/path with its registered handler (default browser for
/// http(s)) via ShellExecute — bypasses Explorer, whose URL handoff
/// opens a file window on this PC (live bug 2026-12-29).
/// Returns true when the shell accepted the request (>32).
pub fn shell_open(target: &str) -> bool {
    use std::os::windows::ffi::OsStrExt;
    let wide = |s: &str| -> Vec<u16> {
        std::ffi::OsStr::new(s).encode_wide().chain(std::iter::once(0)).collect()
    };
    let op = wide("open");
    let file = wide(target);
    let result = unsafe {
        ShellExecuteW(
            std::ptr::null_mut(),
            op.as_ptr(),
            file.as_ptr(),
            std::ptr::null(),
            std::ptr::null(),
            SW_SHOWNORMAL,
        )
    };
    result > 32
}

const WM_CLOSE: u32 = 0x0010;
const SW_RESTORE: i32 = 9;

unsafe fn window_text(hwnd: HWND) -> String {
    let mut buf = vec![0u16; 512];
    let n = GetWindowTextW(hwnd, buf.as_mut_ptr(), buf.len() as i32);
    if n <= 0 {
        return String::new();
    }
    OsString::from_wide(&buf[..n as usize]).to_string_lossy().trim().to_string()
}

struct Collect {
    titles: Vec<String>,
    needle_lower: String,
    matches: Vec<HWND>,
}

unsafe extern "system" fn enum_cb(hwnd: HWND, lparam: isize) -> i32 {
    let ctx = &mut *(lparam as *mut Collect);
    if IsWindowVisible(hwnd) != 0 {
        let title = window_text(hwnd);
        if !title.is_empty() {
            if ctx.needle_lower.is_empty() || title.to_lowercase().contains(&ctx.needle_lower) {
                ctx.matches.push(hwnd);
            }
            // Titles list is collected separately by the caller via
            // collect_titles; here we just record matches.
            ctx.titles.push(title);
        }
    }
    1 // TRUE: continue enumerating
}

/// All visible window titles (non-empty), in enumeration order.
pub fn list_titles() -> Vec<String> {
    let mut ctx = Collect { titles: Vec::new(), needle_lower: String::new(), matches: Vec::new() };
    unsafe {
        EnumWindows(enum_cb, &mut ctx as *mut Collect as isize);
    }
    ctx.titles
}

/// HWNDs of visible windows whose title contains `needle` (case-insensitive).
pub fn find_windows(needle: &str) -> Vec<HWND> {
    let mut ctx = Collect {
        titles: Vec::new(),
        needle_lower: needle.to_lowercase(),
        matches: Vec::new(),
    };
    unsafe {
        EnumWindows(enum_cb, &mut ctx as *mut Collect as isize);
    }
    ctx.matches
}

pub fn focus(hwnd: HWND) -> bool {
    unsafe {
        ShowWindow(hwnd, SW_RESTORE);
        SetForegroundWindow(hwnd) != 0
    }
}

pub fn post_close(hwnd: HWND) -> bool {
    unsafe { PostMessageW(hwnd, WM_CLOSE, 0, 0) != 0 }
}
