import {formatCliTime, identifierElement, keepEqualNodes} from "./common.js";
import {linkWiReferences, wiLink} from "./wi_reference.js";
import {FRONTMATTER_EXCLUDED_KEYS, ownerText, repositoryName} from "./wi_state.js";

function formatMetadataValue(value) {
  if (value !== null && typeof value === 'object') return JSON.stringify(value, null, 2);
  return value === null ? 'null' : String(value);
}

function formatMetadataKey(key) {
  if (key && typeof key === 'object' && !Array.isArray(key) &&
      typeof key.type === 'string' && Object.prototype.hasOwnProperty.call(key, 'value')) {
    if (key.type === 'str') return String(key.value);
    return `${key.type}: ${formatMetadataValue(key.value)}`;
  }
  return String(key);
}

function metadataEntries(entry) {
  const result = entry.frontmatter_entries.map(item => ({key: item.key, value: item.value}));
  for (const key of ['target_repo', 'target_branch', 'source']) {
    if (!result.some(item => item.key?.type === 'str' && item.key.value === key) &&
        entry[key] !== undefined && entry[key] !== null) {
      result.push({key: {type: 'str', value: key}, value: entry[key]});
    }
  }
  return result;
}

function appendMetadataItem(items, label, value, entry) {
  if (value === undefined) return;
  const item = document.createElement('div');
  item.className = 'metadata-item';
  const term = document.createElement('dt');
  term.textContent = label;
  const definition = document.createElement('dd');
  if (label === 'depends_on' && Array.isArray(value)) {
    if (!value.length) definition.textContent = 'なし';
    for (const filename of value) {
      const line = document.createElement('div');
      if (typeof filename === 'string' && filename !== entry.filename) line.append(wiLink(filename));
      else line.textContent = formatMetadataValue(filename);
      definition.append(line);
    }
  } else if (label === 'target_repo' && typeof value === 'string') {
    definition.textContent = repositoryName(entry?.target_repo_id || value, value);
    definition.title = value;
  } else {
    const text = formatMetadataValue(value);
    if (/^[\x21-\x7e]+$/.test(text)) definition.append(identifierElement(text));
    else definition.textContent = text;
    if (entry && label !== 'depends_on') linkWiReferences(definition, entry);
  }
  item.append(term, definition);
  items.push(item);
}

export function renderMetadata(entry, metadata) {
  const shown = [];
  if (entry.answered === true || entry.answered === false) {
    appendMetadataItem(shown, 'answered', entry.answered);
  }
  if (entry.owner) appendMetadataItem(shown, 'owner', ownerText(entry.owner));
  const items = metadataEntries(entry);
  for (const item of items) {
    const key = item.key;
    if (key?.type === 'str' && (key.value === 'state' || FRONTMATTER_EXCLUDED_KEYS.has(key.value))) continue;
    if (key?.type === 'str' && key.value === 'origin_awi' && entry.origin_parents?.length) continue;
    if (entry.source === 'process-loop' && key?.type === 'str' &&
        ['proposal_id', 'proposal_fingerprint'].includes(key.value)) continue;
    appendMetadataItem(shown, formatMetadataKey(key), item.value, entry);
  }
  if (entry.updated_at && !items.some(({key}) => key?.type === 'str' && key.value === 'updated_at')) {
    appendMetadataItem(shown, 'updated_at', formatCliTime(entry.updated_at));
  }
  keepEqualNodes(metadata, shown);
}
