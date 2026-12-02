use super::*;
use serde_json::json;

fn write_status(directory: &Path, writer: &str, rows: Vec<Value>) {
    fs::create_dir_all(directory).unwrap();
    fs::write(
        directory.join(writer),
        json!({"version": 1, "host_session_id": null, "updated_at": "2026-01-01T00:00:00Z", "sessions": rows})
            .to_string(),
    )
    .unwrap();
}

fn view(base: &Path, current: &str) -> Vec<StateFile> {
    let directory = base.join(current);
    let mut files = read_state_files(&directory);
    super::super::transferred::apply_ownership(&directory, current, &mut files);
    files
}

#[test]
fn transferred_rows_are_read_from_the_original_status_writer() {
    let nonce = SystemTime::now()
        .duration_since(UNIX_EPOCH)
        .unwrap()
        .as_nanos();
    let base = std::env::temp_dir().join(format!(
        "statusline-transfer-{}-{nonce}",
        std::process::id()
    ));
    let writer = "middle.json";
    let original = base.join("before");
    let started = "2026-01-01T00:00:00Z";
    let mut child = status_session("moved", "running", started);
    let sibling = status_session("untouched", "running", started);
    write_status(&original, writer, vec![child.clone(), sibling.clone()]);
    write_status(
        &base.join("after"),
        "root.json",
        vec![status_session("local", "running", started)],
    );
    assert_eq!(
        displayed_ids(&view(&base, "before")),
        ["moved", "untouched"]
    );
    assert_eq!(displayed_ids(&view(&base, "after")), ["local"]);

    let publish = |owner| {
        fs::write(
            base.join("delegation-statusline.json"),
            json!({"version": 1, "sessions": [
                {"session_id":"moved", "owner":owner, "source_root":"before", "source_writer":writer},
                {"session_id":"untouched", "owner":owner, "source_root":"before", "source_writer":"../middle.json"}
            ]})
            .to_string(),
        )
        .unwrap();
    };
    publish("after");
    assert_eq!(displayed_ids(&view(&base, "before")), ["untouched"]);
    assert_eq!(displayed_ids(&view(&base, "after")), ["local", "moved"]);

    publish("last");
    child["progress"] = json!("元の進捗の更新");
    write_status(&original, writer, vec![child, sibling]);
    assert_eq!(displayed_ids(&view(&base, "before")), ["untouched"]);
    assert_eq!(displayed_ids(&view(&base, "after")), ["local"]);
    let received = view(&base, "last");
    assert_eq!(displayed_ids(&received), ["moved"]);
    assert_eq!(received[0].sessions[0].progress, "元の進捗の更新");

    fs::remove_dir_all(base).unwrap();
}
