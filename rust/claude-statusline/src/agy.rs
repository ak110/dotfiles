use serde_json::Value;

use crate::statusline::{
    build_context_segment, build_head_segment, get_nested_number, get_nested_str, home_dir,
};

const LABEL_STATE: &str = "状態";
const LABEL_TASKS: &str = "タスク";
const LABEL_SANDBOX: &str = "sandbox";
const LABEL_BRANCH: &str = "ブランチ";

pub fn run(raw: &str) {
    let Ok(data) = serde_json::from_str::<Value>(raw) else {
        return;
    };
    if !data.is_object() {
        return;
    }
    let home = home_dir();
    let cwd = std::env::current_dir()
        .ok()
        .map(|path| path.to_string_lossy().into_owned());
    for line in render_lines(&data, cwd.as_deref(), home.as_deref()) {
        println!("{line}");
    }
}

fn render_lines(data: &Value, cwd: Option<&str>, home: Option<&str>) -> Vec<String> {
    let mut lines = Vec::new();
    let line1 = render_primary_line(data, cwd, home);
    if !line1.is_empty() {
        lines.push(line1);
    }
    let line2 = render_vcs_line(data);
    if !line2.is_empty() {
        lines.push(line2);
    }
    lines
}

fn render_primary_line(data: &Value, cwd: Option<&str>, home: Option<&str>) -> String {
    let mut segments: Vec<String> = Vec::new();
    let model = get_nested_str(data, &["model", "display_name"]);
    let head = build_head_segment(model.as_deref(), None, cwd, home);
    if !head.is_empty() {
        segments.push(head);
    }
    if let Some(pct) = get_nested_number(data, &["context_window", "used_percentage"]) {
        segments.push(build_context_segment(pct));
    }
    if let Some(state) = get_nested_str(data, &["agent_state"]) {
        segments.push(format!("{LABEL_STATE}: {state}"));
    }
    if let Some(tasks) = get_nested_number(data, &["task_count"]) {
        if tasks > 0.0 {
            segments.push(format!("{LABEL_TASKS}: {tasks:.0}"));
        }
    }
    if let Some(Value::Bool(enabled)) = data
        .as_object()
        .and_then(|object| object.get("sandbox"))
        .and_then(|sandbox| sandbox.as_object())
        .and_then(|sandbox| sandbox.get("enabled"))
    {
        let text = if *enabled { "on" } else { "off" };
        segments.push(format!("{LABEL_SANDBOX}: {text}"));
    }
    segments.join(" | ")
}

fn render_vcs_line(data: &Value) -> String {
    let Some(branch) = get_nested_str(data, &["vcs", "branch"]) else {
        return String::new();
    };
    let dirty = matches!(
        data.as_object()
            .and_then(|object| object.get("vcs"))
            .and_then(|vcs| vcs.as_object())
            .and_then(|vcs| vcs.get("dirty")),
        Some(Value::Bool(true))
    );
    let suffix = if dirty { "*" } else { "" };
    format!("{LABEL_BRANCH}: {branch}{suffix}")
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn empty_input_produces_no_lines() {
        assert!(render_lines(&serde_json::json!({}), None, None).is_empty());
    }

    #[test]
    fn model_and_cwd_share_the_claude_code_head_format() {
        let data = serde_json::json!({"model": {"display_name": "gemini-3.8-flash"}});

        let line = render_primary_line(&data, Some("/home/test/work"), Some("/home/test"));

        assert_eq!(line, "\x1b[1m[gemini-3.8-flash]\x1b[0m ~/work");
    }

    #[test]
    fn context_state_tasks_and_sandbox_join_with_pipes() {
        let data = serde_json::json!({
            "agent_state": "working",
            "context_window": {"used_percentage": 12.0},
            "task_count": 2,
            "sandbox": {"enabled": true},
        });

        let line = render_primary_line(&data, None, None);

        assert!(line.contains("コンテキスト:\x1b[42m \x1b[0m12%"));
        assert!(line.contains("状態: working"));
        assert!(line.contains("タスク: 2"));
        assert!(line.contains("sandbox: on"));
        assert_eq!(line.matches(" | ").count(), 3);
    }

    #[test]
    fn dirty_branch_carries_an_asterisk() {
        let data = serde_json::json!({"vcs": {"branch": "develop", "dirty": true}});

        assert_eq!(render_vcs_line(&data), "ブランチ: develop*");
    }

    #[test]
    fn absent_vcs_produces_no_second_line() {
        assert_eq!(render_vcs_line(&serde_json::json!({})), "");
    }
}
