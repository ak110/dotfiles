//! 状態ディレクトリはPython側（`storage_locations.py`）の`platformdirs.user_state_dir`と合わせる。
//! pyfltr: allow-comment(連動先)

use std::path::Path;

use chrono::{DateTime, Utc};
use serde_json::Value;

use crate::render::DEFAULT_COLUMNS;

mod rendering;
mod runner;
mod state;
mod transferred;

pub(crate) use rendering::render_state_files;
pub(crate) use state::{read_state_files, state_directory};

const STATE_VERSION: u64 = 1;
const HEARTBEAT_EXPIRY_SECONDS: i64 = 120;
// Claude Codeの描画は先頭の字下げ2セルと行末の2セルを確保する。 pyfltr: allow-comment(外部制約)
const STATUSLINE_RESERVED_COLUMNS: usize = 4;

#[derive(Debug)]
pub(crate) struct StateFile {
    file_name: String,
    host_session_id: Option<String>,
    sessions: Vec<Session>,
}

#[derive(Debug)]
struct Session {
    session_id: String,
    result_end: Option<(u64, String)>,
    engine: String,
    model: Option<String>,
    effort: Option<String>,
    fast_mode: Option<bool>,
    connection: Option<String>,
    launch_kind: String,
    status: String,
    progress: String,
    last_action: String,
    label: String,
    started_at: DateTime<Utc>,
    updated_at: Option<String>,
    api_error: Option<ApiError>,
    context_tokens: Option<Value>,
    context_window: Option<Value>,
}

#[derive(Debug)]
struct ApiError {
    error_type: String,
    http_status: Option<u64>,
    first_at: DateTime<Utc>,
    count: u64,
    limit_type: Option<String>,
    resets_at: Option<String>,
}

const USAGE_LIMIT_ERROR_TYPE: &str = "usage_limit";

#[derive(Debug)]
struct DisplaySession<'a> {
    session: &'a Session,
    depth: usize,
}

fn terminal_columns() -> usize {
    std::env::var("COLUMNS")
        .ok()
        .and_then(|value| value.parse::<usize>().ok())
        .filter(|value| *value > 0)
        .unwrap_or(DEFAULT_COLUMNS)
}

fn statusline_columns(columns: usize) -> usize {
    columns.saturating_sub(STATUSLINE_RESERVED_COLUMNS)
}

pub(crate) fn render_for_session(root_session_id: &str) -> Vec<String> {
    let environment = |key: &str| std::env::var(key).ok();
    let Some(directory) = state_directory(std::env::consts::OS, environment, root_session_id)
    else {
        return Vec::new();
    };
    let mut files = read_state_files(&directory);
    transferred::apply_ownership(&directory, root_session_id, &mut files);
    if let (Some(base), Some(root)) = (
        directory.parent().and_then(Path::parent),
        directory.file_name().and_then(|name| name.to_str()),
    ) {
        runner::append(base, root, &mut files);
    }
    let columns = statusline_columns(terminal_columns());
    let now = Utc::now();
    render_state_files(&files, columns, now)
}

#[cfg(test)]
mod tests;
