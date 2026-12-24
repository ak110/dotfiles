use std::ffi::{c_void, OsString};
use std::mem::{size_of, zeroed};
use std::os::windows::ffi::OsStringExt;
use std::process::Command;
use std::ptr::null_mut;
use std::slice;

use windows_sys::core::BOOL;
use windows_sys::Wdk::System::Threading::{
    NtQueryInformationProcess, ProcessBasicInformation, ProcessCommandLineInformation,
    ProcessImageFileName, PROCESSINFOCLASS,
};
use windows_sys::Win32::Foundation::{CloseHandle, HANDLE, UNICODE_STRING};
use windows_sys::Win32::System::Console::{SetConsoleCtrlHandler, CTRL_BREAK_EVENT, CTRL_C_EVENT};
use windows_sys::Win32::System::Environment::GetCommandLineW;
use windows_sys::Win32::System::Threading::{
    GetCurrentProcess, OpenProcess, PROCESS_BASIC_INFORMATION, PROCESS_QUERY_LIMITED_INFORMATION,
};

/// 欠けた引数で動かさないための判定は`_common/batch_arguments.py`が行う。 pyfltr: allow-comment(連動先)
pub fn prepare(command: &mut Command) {
    command.env("AGENT_TOOLKIT_COMMAND_LINE", own_command_line());
    match calling_cmd_line() {
        Some(line) => command.env("AGENT_TOOLKIT_BATCH_COMMAND_LINE", line),
        None => command.env_remove("AGENT_TOOLKIT_BATCH_COMMAND_LINE"),
    };
    // 中断の扱いは子が決める。無視の指定（`None`）は子へ引き継がれ、子も中断できなくなるため使わない。
    // pyfltr: allow-comment(外部制約)
    unsafe { SetConsoleCtrlHandler(Some(wait_for_child), 1) };
}

unsafe extern "system" fn wait_for_child(event: u32) -> BOOL {
    BOOL::from(matches!(event, CTRL_C_EVENT | CTRL_BREAK_EVENT))
}

fn own_command_line() -> OsString {
    // SAFETY: GetCommandLineWは、プロセスの終了まで有効なNUL終端の文字列を返す。 pyfltr: allow-comment(外部制約)
    unsafe {
        let line = GetCommandLineW();
        let length = (0..).take_while(|&index| *line.add(index) != 0).count();
        OsString::from_wide(slice::from_raw_parts(line, length))
    }
}

fn calling_cmd_line() -> Option<OsString> {
    // SAFETY: 構造体は全て0でも有効な値で、大きさを渡して書き込ませる。 pyfltr: allow-comment(外部制約)
    let parent = unsafe {
        let mut own: PROCESS_BASIC_INFORMATION = zeroed();
        let status = NtQueryInformationProcess(
            GetCurrentProcess(),
            ProcessBasicInformation,
            (&raw mut own).cast(),
            size_of::<PROCESS_BASIC_INFORMATION>() as u32,
            null_mut(),
        );
        if status < 0 {
            return None;
        }
        OpenProcess(
            PROCESS_QUERY_LIMITED_INFORMATION,
            0,
            own.InheritedFromUniqueProcessId as u32,
        )
    };
    if parent.is_null() {
        return None;
    }
    let image = process_text(parent, ProcessImageFileName);
    let is_cmd = image.is_some_and(|image| {
        let image = image.to_string_lossy();
        let name = image.rsplit('\\').next();
        name.is_some_and(|name| name.eq_ignore_ascii_case("cmd.exe"))
    });
    let line = is_cmd.then(|| process_text(parent, ProcessCommandLineInformation));
    unsafe { CloseHandle(parent) };
    line.flatten()
}

fn process_text(process: HANDLE, class: PROCESSINFOCLASS) -> Option<OsString> {
    // UNICODE_STRINGの長さは最大65535バイトで、本体の後ろに続く。 pyfltr: allow-comment(外部制約)
    let mut buffer = vec![0u64; (size_of::<UNICODE_STRING>() + 65536).div_ceil(8)];
    // SAFETY: 8バイト境界の領域へ大きさを渡して書き込ませ、成功した時だけ、その領域の中を指す文字列を読む。
    // pyfltr: allow-comment(外部制約)
    unsafe {
        let status = NtQueryInformationProcess(
            process,
            class,
            buffer.as_mut_ptr().cast::<c_void>(),
            (buffer.len() * 8) as u32,
            null_mut(),
        );
        if status < 0 {
            return None;
        }
        let text = &*buffer.as_ptr().cast::<UNICODE_STRING>();
        if text.Buffer.is_null() {
            return None;
        }
        let units = slice::from_raw_parts(text.Buffer, usize::from(text.Length) / 2);
        Some(OsString::from_wide(units))
    }
}
