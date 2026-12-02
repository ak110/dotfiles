use std::collections::{BTreeMap, HashSet};
use std::fs;
use std::path::Path;

use serde_json::Value;

use super::state::{has_result, read_state_file, retain_displayed_sessions, valid_session_id};
use super::StateFile;

struct Transfer<'a> {
    session_id: &'a str,
    owner: &'a str,
    source_root: &'a str,
    source_writer: &'a str,
}

impl<'a> Transfer<'a> {
    fn parse(row: &'a Value) -> Option<Self> {
        let session_id = row["session_id"]
            .as_str()
            .filter(|id| valid_session_id(id))?;
        let owner = row["owner"].as_str().filter(|id| valid_session_id(id))?;
        let source_root = row["source_root"]
            .as_str()
            .filter(|id| valid_session_id(id))?;
        let source_writer = row["source_writer"].as_str()?;
        if !source_writer
            .strip_suffix(".json")
            .map_or(false, valid_session_id)
        {
            return None;
        }
        Some(Self {
            session_id,
            owner,
            source_root,
            source_writer,
        })
    }
}

pub(super) fn apply_ownership(directory: &Path, current_owner: &str, files: &mut Vec<StateFile>) {
    let Some(base) = directory.parent() else {
        return;
    };
    let Some(ownership) = fs::read(base.join("delegation-statusline.json"))
        .ok()
        .and_then(|raw| serde_json::from_slice::<Value>(&raw).ok())
        .filter(|ownership| ownership["version"].as_u64() == Some(1))
    else {
        return;
    };
    let Some(sessions) = ownership["sessions"].as_array() else {
        return;
    };
    let mut moved = HashSet::new();
    let mut incoming = BTreeMap::<_, HashSet<_>>::new();
    for transfer in sessions.iter().filter_map(Transfer::parse) {
        moved.insert(transfer.session_id);
        if transfer.owner == current_owner {
            incoming
                .entry((transfer.source_root, transfer.source_writer))
                .or_default()
                .insert(transfer.session_id);
        }
    }
    for file in files.iter_mut() {
        file.sessions
            .retain(|session| !moved.contains(session.session_id.as_str()));
    }
    for ((source_root, source_writer), ids) in incoming {
        let root = base.join(source_root);
        let Some(mut file) = read_state_file(&root.join(source_writer)) else {
            continue;
        };
        file.host_session_id = None;
        file.file_name = format!("{source_root}/{source_writer}");
        file.sessions
            .retain(|session| ids.contains(session.session_id.as_str()));
        let results = root.join("results");
        retain_displayed_sessions(std::slice::from_mut(&mut file), |s| has_result(&results, s));
        files.push(file);
    }
}
