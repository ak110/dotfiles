use super::*;
use rusqlite::{params, Connection};

fn schema() -> &'static str {
    let source =
        include_str!("../../../../../agent-toolkit/agent_toolkit/_common/agents_db_storage.py");
    let (_, rest) = source.split_once("_SCHEMA = \"\"\"").unwrap();
    rest.split_once("\"\"\"").unwrap().0
}

fn insert(connection: &Connection, id: &str, parent: Option<&str>, state: &str, row: &Value) {
    connection
        .execute(
            "INSERT INTO agents(id, owner_root, owner_writer, parent_id, cwd, caller, plugin_root, state, row,
             created_at, updated_at) VALUES(?1, 'root', ?2, ?3, '/work', '{}', '/plugin', ?4, ?5, '', '')",
            params![id, if parent.is_some() { "child.json" } else { "root.json" }, parent, state, row.to_string()],
        )
        .unwrap();
}

#[test]
fn runner_agents_are_shown_with_status_file_agents_until_collected() {
    let base = std::env::temp_dir().join(format!("statusline-runner-{}", std::process::id()));
    let _ = fs::remove_dir_all(&base);
    fs::create_dir_all(base.join("agents-runner")).unwrap();
    let mut files = vec![state_file(
        "root.json",
        Value::Null,
        serde_json::json!([status_session("legacy", "running", "2026-01-01T00:00:02Z")]),
    )];
    super::super::runner::append(&base, "root", &mut files);
    assert_eq!(displayed_ids(&files), ["legacy"]);

    let connection = Connection::open(base.join("agents-runner").join("state.db")).unwrap();
    connection.execute_batch(schema()).unwrap();
    let row = |id: &str, status: &str, second: u32| {
        status_session(id, status, &format!("2026-01-01T00:00:0{second}Z"))
    };
    insert(
        &connection,
        "a2-parent",
        None,
        "active",
        &row("a2-parent", "completed", 1),
    );
    insert(
        &connection,
        "a2-child",
        Some("a2-parent"),
        "active",
        &row("a2-child", "running", 3),
    );
    insert(
        &connection,
        "a2-unread",
        None,
        "done",
        &row("a2-unread", "completed", 4),
    );
    insert(
        &connection,
        "a2-read",
        None,
        "done",
        &row("a2-read", "completed", 5),
    );
    insert(
        &connection,
        "a2-sent",
        None,
        "done",
        &row("a2-sent", "completed", 7),
    );
    insert(&connection, "a2-replaced", None, "done", &{
        let mut value = row("a2-replaced", "completed", 8);
        value["api_error"] = serde_json::json!({
            "type":"rate_limit_error", "http_status":429, "count":3, "first_at":"2026-01-01T00:00:08Z"
        });
        value
    });
    insert(
        &connection,
        "a2-closed",
        None,
        "closed",
        &row("a2-closed", "completed", 6),
    );
    connection
        .execute(
            "INSERT INTO messages(agent_id, kind, body, created_at, consumed_at) VALUES
             ('a2-unread', 'result', '{}', '', NULL), ('a2-sent', 'send', '{}', '', NULL),
             ('a2-replaced', 'replace', '{}', '', NULL), ('a2-read', 'send', '{}', '', '')",
            [],
        )
        .unwrap();
    super::super::runner::append(&base, "root", &mut files);
    let shown = flatten_sessions(&files)
        .iter()
        .map(|item| {
            (
                item.session.session_id.clone(),
                item.depth,
                item.session.status.clone(),
            )
        })
        .collect::<Vec<_>>();
    let expected = [
        ("a2-parent", 0, "running"),
        ("a2-child", 1, "running"),
        ("legacy", 0, "running"),
        ("a2-unread", 0, "completed"),
        ("a2-sent", 0, "running"),
        ("a2-replaced", 0, "starting"),
    ];
    assert_eq!(
        shown,
        expected.map(|(id, depth, status)| (id.to_string(), depth, status.to_string()))
    );
    let now = DateTime::parse_from_rfc3339("2026-01-01T00:02:00Z")
        .unwrap()
        .with_timezone(&Utc);
    assert!(render_state_files(&files, 140, now)
        .iter()
        .any(|line| line.contains("a2-replaced") && line.ends_with("starting")));
    connection
        .execute_batch(
            "UPDATE messages SET consumed_at='' WHERE kind='replace';
        UPDATE agents SET state='active' WHERE id='a2-replaced'",
        )
        .unwrap();
    let mut next = Vec::new();
    super::super::runner::append(&base, "root", &mut next);
    assert!(flatten_sessions(&next)
        .iter()
        .any(|item| item.session.session_id == "a2-replaced" && item.session.status == "running"));
    let mut other = Vec::new();
    super::super::runner::append(&base, "other", &mut other);
    assert!(other.is_empty());
    drop(connection);
    fs::remove_dir_all(base).unwrap();
}
