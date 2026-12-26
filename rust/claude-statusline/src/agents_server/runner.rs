use std::collections::BTreeMap;
use std::path::Path;
use std::time::Duration;

use rusqlite::{Connection, OpenFlags};
use serde_json::Value;

use super::state::{parse_session, retain_displayed_sessions};
use super::StateFile;

/// 稼働の条件は、Python側の`agents_db.phase`と同じにする。 pyfltr: allow-comment(連動先)
const QUERY: &str = "
SELECT id, parent_id, owner_writer, row,
  state IN ('starting', 'active') OR EXISTS(SELECT 1 FROM messages
    WHERE agent_id = agents.id AND kind IN ('send', 'replace') AND consumed_at IS NULL),
  EXISTS(SELECT 1 FROM messages WHERE agent_id = agents.id AND kind = 'result' AND consumed_at IS NULL),
  state = 'done' AND EXISTS(SELECT 1 FROM messages
    WHERE agent_id = agents.id AND kind = 'replace' AND consumed_at IS NULL)
FROM agents WHERE owner_root = ?1 AND state <> 'closed'";

pub(super) fn append(base: &Path, root_session_id: &str, files: &mut Vec<StateFile>) {
    for file in read(
        &base.join("agents-runner").join("state.db"),
        root_session_id,
    )
    .unwrap_or_default()
    {
        match files.iter_mut().find(|known| {
            known.file_name == file.file_name && known.host_session_id == file.host_session_id
        }) {
            Some(known) => known.sessions.extend(file.sessions),
            None => files.push(file),
        }
    }
}

fn read(path: &Path, root_session_id: &str) -> rusqlite::Result<Vec<StateFile>> {
    if !path.is_file() {
        return Ok(Vec::new());
    }
    let connection = Connection::open_with_flags(path, OpenFlags::SQLITE_OPEN_READ_ONLY)?;
    connection.busy_timeout(Duration::from_millis(200))?;
    let mut statement = connection.prepare(QUERY)?;
    let mut rows = statement.query([root_session_id])?;
    let mut files = BTreeMap::<(Option<String>, String), StateFile>::new();
    let mut unread = std::collections::HashSet::new();
    while let Some(row) = rows.next()? {
        let parent: Option<String> = row.get(1)?;
        let writer: String = row.get(2)?;
        let raw: String = row.get(3)?;
        let working: bool = row.get(4)?;
        let Ok(mut value) = serde_json::from_str::<Value>(&raw) else {
            continue;
        };
        if row.get::<_, bool>(6)? {
            value["status"] = Value::from("starting");
        } else if working && value["status"] != "starting" {
            value["status"] = Value::from("running");
        }
        let Some(session) = parse_session(&value) else {
            continue;
        };
        if row.get(5)? {
            unread.insert(row.get::<_, String>(0)?);
        }
        files
            .entry((parent.clone(), writer.clone()))
            .or_insert_with(|| StateFile {
                file_name: writer,
                host_session_id: parent,
                sessions: Vec::new(),
            })
            .sessions
            .push(session);
    }
    let mut files = files.into_values().collect::<Vec<_>>();
    retain_displayed_sessions(&mut files, |session| unread.contains(&session.session_id));
    Ok(files)
}
