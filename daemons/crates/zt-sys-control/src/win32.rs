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
