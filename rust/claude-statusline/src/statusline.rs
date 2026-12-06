//! Claude Code statusLine: セッション状況とagents_server sessionを可視化する。
//!
//! stdinから公式statusLine JSON入力を受け取る。
//! 1行目はモデル名・effort・cwdを半角スペース区切りで
//! 結合したのち、コンテキスト・コスト・経過時間・消費量とパイプ区切りで連結する。
//! 2行目はセッションID・セッション名を半角スペース区切りで結合したのち、worktree情報（存在時のみ）
//! とプロンプトキャッシュ（観測時のみ）をパイプ区切りで連結する。
//! 数値項目には日本語ラベルを付与し、欠落・null・空文字列の要素は省略する。

use serde_json::Value;

pub(crate) const RESET: &str = "\x1b[0m";
const RED: &str = "\x1b[31m";
const GREEN: &str = "\x1b[32m";
const YELLOW: &str = "\x1b[33m";
pub(crate) const BLUE: &str = "\x1b[34m";
pub(crate) const CYAN: &str = "\x1b[36m";
pub(crate) const GRAY: &str = "\x1b[90m";

pub(crate) const LABEL_CONTEXT: &str = "コンテキスト";
const LABEL_COST: &str = "コスト";
const LABEL_DURATION: &str = "経過時間";
const LABEL_SESSION: &str = "セッション";
const LABEL_WORKTREE: &str = "worktree";

/// stdinから受け取った生JSON文字列を解釈し、標準出力へ最大2行を出力する。
pub fn run(raw: &str) {
    let Ok(data) = serde_json::from_str::<Value>(raw) else {
        return;
    };
    if !data.is_object() {
        return;
    }
    let home = home_dir();
    for line in render_lines(&data, home.as_deref()) {
        println!("{line}");
    }
    if let Some(session_id) = get_nested_str(&data, &["session_id"]) {
        for line in crate::agents_server::render_for_session(&session_id) {
            println!("{line}");
        }
    }
}

/// 入力JSON値を最大2行のステータス文字列へレンダリングする（テスト容易性のため`home`を引数化）。
///
/// `home`はcwd短縮（`~`置換）専用の注入値。本番経路は`home_dir()`を使う。
/// `home_dir()`は`HOME`→`USERPROFILE`の順に参照する簡易実装であり、Windowsの正式な
/// ホーム解決にはレジストリ参照を要する。本ツールはstatusLine表示専用であり、
/// cwd短縮が失敗しても絶対パス表示にフォールバックするだけのためこの簡易実装を許容する。
fn render_lines(data: &Value, home: Option<&str>) -> Vec<String> {
    let mut lines = Vec::new();
    let line1 = render_primary_line(data, home);
    if !line1.is_empty() {
        lines.push(line1);
    }
    let line2 = render_session_line(data);
    if !line2.is_empty() {
        lines.push(line2);
    }
    lines
}

fn render_primary_line(data: &Value, home: Option<&str>) -> String {
    let model_name = get_nested_str(data, &["model", "display_name"])
        .map(|name| name.replacen(" (1M context)", "[1m]", 1));
    let effort_level = get_nested_str(data, &["effort", "level"]);
    let cwd = get_nested_str(data, &["workspace", "current_dir"]);
    let ctx_pct = context_percentage(data);
    let total_cost = get_nested_number(data, &["cost", "total_cost_usd"]);
    let duration_ms = get_nested_number(data, &["cost", "total_duration_ms"]);
    let five_hour_pct = get_nested_number(data, &["rate_limits", "five_hour", "used_percentage"]);
    let seven_day_pct = get_nested_number(data, &["rate_limits", "seven_day", "used_percentage"]);
    let head = build_head_segment(
        model_name.as_deref(),
        effort_level.as_deref(),
        cwd.as_deref(),
        home,
    );

    let mut tail: Vec<String> = Vec::new();
    if let Some(pct) = ctx_pct {
        tail.push(color(
            &format!("{LABEL_CONTEXT}: {pct:.0}%"),
            threshold_color(pct),
        ));
    }
    if let Some(cost) = total_cost {
        tail.push(color(&format!("{LABEL_COST}: ${cost:.2}"), GRAY));
    }
    if let Some(ms) = duration_ms {
        tail.push(color(
            &format!("{LABEL_DURATION}: {}", format_duration(ms)),
            GRAY,
        ));
    }
    if let Some(segment) = build_rate_limits_segment(five_hour_pct, seven_day_pct) {
        tail.push(segment);
    }

    let mut segments: Vec<String> = Vec::new();
    if !head.is_empty() {
        segments.push(head);
    }
    segments.extend(tail);
    segments.join(" | ")
}

const CURRENT_CONTEXT_TOKENS_SINCE: (u64, u64, u64) = (2, 1, 132);

fn context_percentage(data: &Value) -> Option<f64> {
    let version = parse_version(&get_nested_str(data, &["version"])?)?;
    if version < CURRENT_CONTEXT_TOKENS_SINCE {
        return get_nested_number(data, &["context_window", "used_percentage"]);
    }
    let window = get_nested(data, &["context_window"])?;
    crate::render::context_usage_pct(
        window.get("total_input_tokens"),
        window.get("context_window_size"),
    )
    .filter(|percentage| *percentage > 0.0)
}

fn parse_version(text: &str) -> Option<(u64, u64, u64)> {
    let mut parts = text.splitn(3, '.');
    let major = parts.next()?.parse().ok()?;
    let minor = parts.next()?.parse().ok()?;
    let rest = parts.next()?;
    let digits_end = rest
        .find(|c: char| !c.is_ascii_digit())
        .unwrap_or(rest.len());
    let patch = rest[..digits_end].parse().ok()?;
    Some((major, minor, patch))
}

fn build_rate_limits_segment(five_hour: Option<f64>, seven_day: Option<f64>) -> Option<String> {
    let (label, display, percentage) = match (five_hour, seven_day) {
        (Some(f), Some(s)) => ("5h/7d", format!("{f:.0}% / {s:.0}%"), f.max(s)),
        (Some(f), None) => ("5h", format!("{f:.0}%"), f),
        (None, Some(s)) => ("7d", format!("{s:.0}%"), s),
        (None, None) => return None,
    };
    Some(color(
        &format!("消費量({label}): {display}"),
        threshold_color(percentage),
    ))
}

/// 2行目: セッションID・セッション名・worktree情報（いずれも存在時のみ）。
fn render_session_line(data: &Value) -> String {
    let session_name = get_nested_str(data, &["session_name"]);
    let session_id = get_nested_str(data, &["session_id"]);
    let worktree_name = get_nested_str(data, &["worktree", "name"]);
    let worktree_branch = get_nested_str(data, &["worktree", "branch"]);

    let mut id_name_parts: Vec<String> = Vec::new();
    if let Some(id) = &session_id {
        id_name_parts.push(color(&format!("{LABEL_SESSION}: {id}"), GRAY));
    }
    if let Some(name) = &session_name {
        id_name_parts.push(color(name, CYAN));
    }

    let mut segments: Vec<String> = Vec::new();
    if !id_name_parts.is_empty() {
        segments.push(id_name_parts.join(" "));
    }
    if let Some(seg) = build_worktree_segment(worktree_name.as_deref(), worktree_branch.as_deref())
    {
        segments.push(seg);
    }
    let now_seconds = std::time::UNIX_EPOCH
        .elapsed()
        .ok()
        .map(|d| d.as_secs_f64());
    if let Some(seg) = build_prompt_cache_segment(&data["prompt_cache"], now_seconds) {
        segments.push(seg);
    }
    segments.join(" | ")
}

fn build_prompt_cache_segment(cache: &Value, now_seconds: Option<f64>) -> Option<String> {
    if cache["caching_observed"].as_bool() != Some(true) {
        return None;
    }
    let expires_at = cache["expires_at"].as_f64();
    let mut parts = vec!["キャッシュ:".to_string()];
    if let Some(ratio) = cache["hit_ratio"]
        .as_f64()
        .filter(|r| (0.0..=1.0).contains(r))
    {
        parts.push(format!("{:.0}%", ratio * 100.0));
    }
    if cache["warm"].as_bool() == Some(true) {
        parts.push("有効".into());
        if let (Some(expiration), Some(now)) = (expires_at, now_seconds) {
            parts.push(format!(
                "残り{}",
                format_duration((expiration - now).max(0.0) * 1000.0)
            ));
        }
    } else if expires_at.is_some() {
        parts.push(color("期限切れ", YELLOW));
        let tokens = cache
            .get("recache_tokens_if_cold")
            .filter(|v| v.as_u64().is_some());
        if let Some(count) = crate::render::format_tokens(tokens, None) {
            parts.push(color(&format!("次回{count}再作成"), YELLOW));
        }
    } else {
        parts.push("直近未使用".into());
    }
    Some(parts.join(" "))
}

fn build_worktree_segment(name: Option<&str>, branch: Option<&str>) -> Option<String> {
    let text = match (name, branch) {
        (Some(n), Some(b)) => format!("{LABEL_WORKTREE}: {n} ({b})"),
        (Some(n), None) => format!("{LABEL_WORKTREE}: {n}"),
        (None, Some(b)) => format!("{LABEL_WORKTREE}: ({b})"),
        (None, None) => return None,
    };
    Some(color(&text, BLUE))
}

fn build_head_segment(
    model_name: Option<&str>,
    effort_level: Option<&str>,
    cwd: Option<&str>,
    home: Option<&str>,
) -> String {
    let mut parts: Vec<String> = Vec::new();
    let label = build_model_label(model_name, effort_level);
    if !label.is_empty() {
        parts.push(color(&format!("[{label}]"), CYAN));
    }
    if let Some(cwd) = cwd {
        parts.push(color(
            &shorten_worktree_path(&shorten_home(cwd, home)),
            BLUE,
        ));
    }
    parts.join(" ")
}

fn build_model_label(model_name: Option<&str>, effort_level: Option<&str>) -> String {
    match (model_name, effort_level) {
        (Some(m), Some(e)) => format!("{m}|{e}"),
        (Some(m), None) => m.to_string(),
        (None, Some(e)) => e.to_string(),
        (None, None) => String::new(),
    }
}

/// ホームディレクトリ部分を`~`へ短縮する。
pub(crate) fn shorten_home(path: &str, home: Option<&str>) -> String {
    let Some(home) = home else {
        return path.to_string();
    };
    if path == home {
        return "~".to_string();
    }
    for sep in ["/", "\\"] {
        let prefix = format!("{home}{sep}");
        if let Some(rest) = path.strip_prefix(prefix.as_str()) {
            return format!("~{sep}{rest}");
        }
    }
    path.to_string()
}

/// `.claude/worktrees/<名前>`を親ディレクトリに続く` (<名前>)`へ短縮する。
pub(crate) fn shorten_worktree_path(path: &str) -> String {
    let match_ = ["/", "\\"]
        .into_iter()
        .filter_map(|separator| {
            let marker = format!("{separator}.claude{separator}worktrees{separator}");
            path.find(&marker).map(|index| (index, marker.len()))
        })
        .min_by_key(|(index, _)| *index);
    let Some((marker_start, marker_len)) = match_ else {
        return path.to_string();
    };
    let name_start = marker_start + marker_len;
    let name_end = path[name_start..]
        .char_indices()
        .find_map(|(offset, character)| {
            matches!(character, '/' | '\\').then_some(name_start + offset)
        })
        .unwrap_or(path.len());
    if name_start == name_end {
        return path.to_string();
    }
    format!(
        "{} ({}){}",
        &path[..marker_start],
        &path[name_start..name_end],
        &path[name_end..]
    )
}

pub(crate) fn home_dir() -> Option<String> {
    std::env::var("HOME")
        .ok()
        .or_else(|| std::env::var("USERPROFILE").ok())
}

/// ミリ秒を`分秒`または`時間分秒`の日本語形式へ整形する。
fn format_duration(ms: f64) -> String {
    let seconds = (ms / 1000.0) as i64;
    let hours = seconds / 3600;
    let rem = seconds % 3600;
    let minutes = rem / 60;
    let secs = rem % 60;
    if hours > 0 {
        format!("{hours}時間{minutes}分{secs}秒")
    } else {
        format!("{minutes}分{secs}秒")
    }
}

/// 80%超で赤・50%超で黄・それ以下で緑を返す。
pub(crate) fn threshold_color(percentage: f64) -> &'static str {
    if percentage > 80.0 {
        RED
    } else if percentage > 50.0 {
        YELLOW
    } else {
        GREEN
    }
}

pub(crate) fn color(text: &str, code: &str) -> String {
    format!("{code}{text}{RESET}")
}

pub(crate) fn get_nested_str(data: &Value, keys: &[&str]) -> Option<String> {
    match get_nested(data, keys)? {
        Value::String(s) if !s.is_empty() => Some(s.clone()),
        _ => None,
    }
}

pub(crate) fn get_nested_number(data: &Value, keys: &[&str]) -> Option<f64> {
    match get_nested(data, keys)? {
        Value::Number(n) => n.as_f64(),
        _ => None,
    }
}

fn get_nested<'a>(data: &'a Value, keys: &[&str]) -> Option<&'a Value> {
    let mut current = data;
    for key in keys {
        current = current.as_object()?.get(*key)?;
    }
    Some(current)
}

#[cfg(test)]
mod tests {
    use super::*;

    fn render(data: Value) -> String {
        render_primary_line(&data, Some("/home/test"))
    }

    #[test]
    fn empty_input_produces_no_lines() {
        assert!(render_lines(&serde_json::json!({}), Some("/home/test")).is_empty());
    }

    #[test]
    fn prompt_cache_distinguishes_expiration_from_an_uncached_reply() {
        let mut cache = serde_json::json!({
            "caching_observed": true,
            "warm": true,
            "expires_at": 125.0,
            "hit_ratio": 0.906,
            "recache_tokens_if_cold": 45000
        });
        let warm = build_prompt_cache_segment(&cache, Some(100.0)).unwrap();
        assert!(warm.contains("91%"));
        assert!(warm.contains("残り0分25秒"));
        assert!(!warm.contains("再作成"));
        cache["warm"] = false.into();
        let expired = build_prompt_cache_segment(&cache, Some(130.0)).unwrap();
        assert!(expired.contains("期限切れ"));
        assert!(expired.contains("45.0k"));
        cache["hit_ratio"] = Value::Null;
        cache["recache_tokens_if_cold"] = Value::Null;
        let expired_without_details = build_prompt_cache_segment(&cache, Some(130.0)).unwrap();
        assert!(expired_without_details.contains("期限切れ"));
        assert!(!expired_without_details.contains('%'));
        assert!(!expired_without_details.contains("再作成"));
        cache["expires_at"] = Value::Null;
        let unreported = build_prompt_cache_segment(&cache, Some(130.0)).unwrap();
        assert!(unreported.contains("直近未使用"));
        assert!(!unreported.contains("期限切れ"));
    }

    #[test]
    fn prompt_cache_appends_only_to_the_session_line_and_omits_invalid_fields() {
        let mut data = serde_json::json!({
            "model": {"display_name": "opus"},
            "session_name": "test session",
            "prompt_cache": {"caching_observed": false, "hit_ratio": "0.9"}
        });
        let without_cache = render_lines(&data, None);
        let mut absent = data.clone();
        absent.as_object_mut().unwrap().remove("prompt_cache");
        assert_eq!(without_cache, render_lines(&absent, None));
        data["prompt_cache"]["caching_observed"] = true.into();
        let with_cache = render_lines(&data, None);
        assert_eq!(with_cache[0], without_cache[0]);
        assert_eq!(
            with_cache[1],
            format!("{} | キャッシュ: 直近未使用", without_cache[1])
        );
    }

    #[test]
    fn model_and_effort_combine_with_pipe() {
        let data =
            serde_json::json!({"model": {"display_name": "opus"}, "effort": {"level": "xhigh"}});
        assert_eq!(render(data), format!("{CYAN}[opus|xhigh]{RESET}"));
    }

    #[test]
    fn model_only() {
        let data = serde_json::json!({"model": {"display_name": "opus"}});
        assert_eq!(render(data), format!("{CYAN}[opus]{RESET}"));
    }

    #[test]
    fn cwd_exact_home_shortens_to_tilde() {
        let data = serde_json::json!({"workspace": {"current_dir": "/home/test"}});
        assert_eq!(render(data), format!("{BLUE}~{RESET}"));
    }

    #[test]
    fn cwd_under_home_shortens_with_tilde_prefix() {
        let data = serde_json::json!({"workspace": {"current_dir": "/home/test/projects/foo"}});
        assert_eq!(render(data), format!("{BLUE}~/projects/foo{RESET}"));
    }

    #[test]
    fn cwd_outside_home_kept_as_is() {
        let data = serde_json::json!({"workspace": {"current_dir": "/tmp/repo"}});
        assert_eq!(render(data), format!("{BLUE}/tmp/repo{RESET}"));
    }

    fn context_input(version: &str, tokens: Value, window: Value, used: Value) -> Value {
        serde_json::json!({
            "version": version,
            "context_window": {
                "total_input_tokens": tokens,
                "context_window_size": window,
                "used_percentage": used
            }
        })
    }

    fn context_text(percentage: &str, code: &str) -> String {
        format!("{code}{LABEL_CONTEXT}: {percentage}%{RESET}")
    }

    #[test]
    fn context_percentage_uses_model_limit_not_auto_compact_window() {
        let auto_compact = context_input("2.1.336", 96436.into(), 1000000.into(), 24.into());
        assert_eq!(render(auto_compact), context_text("10", GREEN));
        for used in [Value::from(90), Value::from(0), Value::Null] {
            let data = context_input("2.1.336", 96436.into(), 1000000.into(), used);
            assert_eq!(render(data), context_text("10", GREEN));
        }
        let other_limit = context_input("2.1.336", 96436.into(), 200000.into(), 24.into());
        assert_eq!(render(other_limit), context_text("48", GREEN));
    }

    #[test]
    fn context_percentage_color_thresholds() {
        let cases = [
            (500000, "50", GREEN),
            (500001, "50", YELLOW),
            (800000, "80", YELLOW),
            (800001, "80", RED),
        ];
        for (tokens, percentage, expected) in cases {
            let data = context_input("2.1.337", tokens.into(), 1000000.into(), 1.into());
            assert_eq!(render(data), context_text(percentage, expected));
        }
    }

    #[test]
    fn context_percentage_omitted_when_limit_version_or_usage_unknown() {
        let cases = [
            context_input("2.1.336", 96436.into(), Value::Null, 24.into()),
            context_input("2.1.336", 96436.into(), 0.into(), 24.into()),
            context_input("2.1.336", 96436.into(), (-1).into(), 24.into()),
            context_input("2.1.336", 96436.into(), "1000000".into(), 24.into()),
            context_input("2.1.336", Value::Null, 1000000.into(), 24.into()),
            context_input("2.1.336", 0.into(), 1000000.into(), Value::Null),
            context_input("unknown", 96436.into(), 1000000.into(), 24.into()),
            context_input("2.1", 96436.into(), 1000000.into(), 24.into()),
            serde_json::json!({"context_window": {"total_input_tokens": 96436, "context_window_size": 1000000, "used_percentage": 24}}),
        ];
        for data in cases {
            assert_eq!(render(data), "");
        }
    }

    #[test]
    fn context_percentage_keeps_used_percentage_before_current_token_counts() {
        let cumulative = context_input("2.1.131", 5000000.into(), 1000000.into(), 12.into());
        assert_eq!(render(cumulative), context_text("12", GREEN));
        let boundary = context_input("2.1.132", 5000000.into(), 10000000.into(), 12.into());
        assert_eq!(render(boundary), context_text("50", GREEN));
        let suffixed = context_input("2.1.336-beta", 96436.into(), 1000000.into(), 24.into());
        assert_eq!(render(suffixed), context_text("10", GREEN));
    }

    #[test]
    fn rate_limits_follow_available_windows() {
        let cases = [
            (
                serde_json::json!({"rate_limits": {"seven_day": {"used_percentage": 91}}}),
                format!("{RED}消費量(7d): 91%{RESET}"),
            ),
            (
                serde_json::json!({"rate_limits": {"five_hour": {"used_percentage": 60}, "seven_day": {"used_percentage": 40}}}),
                format!("{YELLOW}消費量(5h/7d): 60% / 40%{RESET}"),
            ),
            (
                serde_json::json!({"rate_limits": {"five_hour": {"used_percentage": 81}}}),
                format!("{RED}消費量(5h): 81%{RESET}"),
            ),
            (
                serde_json::json!({"rate_limits": {"five_hour": null, "seven_day": {"used_percentage": 40}}}),
                format!("{GREEN}消費量(7d): 40%{RESET}"),
            ),
            (
                serde_json::json!({"rate_limits": {"five_hour": {"used_percentage": 0}, "seven_day": {"used_percentage": null}}}),
                format!("{GREEN}消費量(5h): 0%{RESET}"),
            ),
            (
                serde_json::json!({"rate_limits": {"five_hour": {"used_percentage": "unknown"}, "seven_day": null}}),
                String::new(),
            ),
        ];
        for (data, expected) in cases {
            assert_eq!(render(data), expected);
        }
    }

    #[test]
    fn cost_formatted_to_two_decimals() {
        let data = serde_json::json!({"cost": {"total_cost_usd": 0.1234}});
        assert_eq!(render(data), format!("{GRAY}{LABEL_COST}: $0.12{RESET}"));
    }

    #[test]
    fn duration_formats_minutes_and_hours() {
        let cases = [(30 * 1000, "0分30秒"), (3661 * 1000, "1時間1分1秒")];
        for (ms, expected) in cases {
            let data = serde_json::json!({"cost": {"total_duration_ms": ms}});
            assert_eq!(
                render(data),
                format!("{GRAY}{LABEL_DURATION}: {expected}{RESET}")
            );
        }
    }

    #[test]
    fn output_style_and_changed_lines_are_omitted() {
        let data = serde_json::json!({
            "workspace": {"current_dir": "/home/test/repo"},
            "output_style": {"name": "custom"},
            "cost": {"total_lines_added": 11, "total_lines_removed": 11}
        });
        assert_eq!(render(data), format!("{BLUE}~/repo{RESET}"));
    }

    #[test]
    fn model_context_suffix_shortens_once() {
        let cases = [
            ("Opus 5 (1M context)", "Opus 5[1m]"),
            ("Opus 5", "Opus 5"),
            ("Sonnet 5 (1M context) 追記", "Sonnet 5[1m] 追記"),
            ("1M context", "1M context"),
        ];
        for (input, expected) in cases {
            let data = serde_json::json!({"model": {"display_name": input}});
            assert_eq!(render(data), format!("{CYAN}[{expected}]{RESET}"));
        }
    }

    #[test]
    fn worktree_path_shortening_preserves_remainder_and_unmatched_paths() {
        let cases = [
            (
                "~/dotfiles/.claude/worktrees/lane-11",
                "~/dotfiles (lane-11)",
            ),
            (
                "~/dotfiles/.claude/worktrees/lane-11/agent-toolkit",
                "~/dotfiles (lane-11)/agent-toolkit",
            ),
            (
                "~\\dotfiles\\.claude\\worktrees\\lane-11",
                "~\\dotfiles (lane-11)",
            ),
            ("~/dotfiles", "~/dotfiles"),
            ("~/.claude/worktrees", "~/.claude/worktrees"),
            ("~/.claude/worktrees/", "~/.claude/worktrees/"),
            ("/opt/work/project", "/opt/work/project"),
            ("~", "~"),
        ];
        for (input, expected) in cases {
            assert_eq!(shorten_worktree_path(input), expected);
        }
    }

    #[test]
    fn session_line_combines_id_name_worktree() {
        let data = serde_json::json!({
            "session_name": "my-session",
            "session_id": "abc123",
            "worktree": {"name": "my-feature", "branch": "worktree-my-feature"},
        });
        let lines = render_lines(&data, None);
        assert_eq!(lines.len(), 1);
        assert_eq!(
            lines[0],
            format!(
                "{GRAY}{LABEL_SESSION}: abc123{RESET} {CYAN}my-session{RESET} | {BLUE}{LABEL_WORKTREE}: my-feature (worktree-my-feature){RESET}"
            )
        );
    }

    #[test]
    fn session_line_omitted_when_all_fields_absent() {
        let lines = render_lines(
            &serde_json::json!({"model": {"display_name": "opus"}}),
            None,
        );
        assert_eq!(lines.len(), 1);
    }

    #[test]
    fn two_lines_emitted_when_both_present() {
        let data = serde_json::json!({"model": {"display_name": "opus"}, "session_id": "abc123"});
        let lines = render_lines(&data, None);
        assert_eq!(lines.len(), 2);
    }
}
