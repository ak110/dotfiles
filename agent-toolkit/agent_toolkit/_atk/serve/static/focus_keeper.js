const CONTROLS = "a[href], button, input, select, textarea, summary, [tabindex]";

export const usable = node => node.isConnected && !node.disabled && node.checkVisibility({visibilityProperty: true});

// 待つ間にユーザーが別の欄へ移っていたら、フォーカスを動かさない。隠れたボタンの後は`body`になる。 pyfltr: allow-comment(判断の理由)
export const focusStayedOn = button => [button, document.body].includes(document.activeElement);

const operationOf = node => node.dataset.focusKey || node.id || node.getAttribute("href") || node.getAttribute("aria-label") ||
  (node.localName === "button" ? node.textContent.trim() : "");

export function itemsWith(attribute) {
  const selector = `[${attribute}]`;
  return {
    of: node => node.closest(selector),
    key: item => item.getAttribute(attribute),
    all: container => [...container.querySelectorAll(selector)],
    find: (container, key) => container.querySelector(`[${attribute}="${CSS.escape(key)}"]`),
  };
}

export function recordItems(records, elementOf) {
  const of = node => [...records.values()].map(elementOf).find(item => item.contains(node)) ?? null;
  const keyOf = item => [...records].find(([, record]) => elementOf(record) === item)?.[0];
  return {
    of,
    key: keyOf,
    all: () => [...records.values()].map(elementOf)
      .sort((left, right) => left.compareDocumentPosition(right) & Node.DOCUMENT_POSITION_FOLLOWING ? -1 : 1),
    find: (_container, key) => records.has(key) ? elementOf(records.get(key)) : null,
  };
}

export function childItems(container) {
  const of = node => [...container.children].find(child => child.contains(node)) ?? null;
  return {
    of,
    key: item => item.dataset.key,
    all: () => [...container.children],
    find: (_container, key) => [...container.children].find(child => child.dataset.key === key),
  };
}

export function firstControl(item) {
  if (!item) return undefined;
  return [item, ...item.querySelectorAll(CONTROLS)].find(node => node.matches(CONTROLS) && node.tabIndex >= 0 && usable(node));
}

export function holdFocus(container, {items = null, fallback = () => []} = {}) {
  const active = document.activeElement;
  if (!container.contains(active)) return () => {};
  const itemIn = node => {
    const item = items?.of(node);
    return item && container.contains(item) ? item : null;
  };
  const name = operationOf(active);
  const operations = scope => [...scope.querySelectorAll(active.localName)]
    .filter(node => operationOf(node) === name && itemIn(node) === (scope === container ? null : scope));
  const item = itemIn(active);
  const key = item && items.key(item);
  const ordinal = operations(item ?? container).indexOf(active);
  const keys = item ? items.all(container).map(items.key) : [];
  const position = keys.indexOf(key);
  // 消えた項目の代わりは、次の項目、なければ前の項目とする。 pyfltr: allow-comment(判断の理由)
  const near = () => [...keys.slice(position + 1), ...keys.slice(0, Math.max(position, 0)).reverse()]
    .map(other => firstControl(items.find(container, other))).filter(Boolean);
  return () => {
    const current = document.activeElement;
    if (current === active ? usable(active) : current && current !== document.body) return;
    const remaining = item ? items.find(container, key) : container;
    const same = remaining ? operations(remaining)[ordinal] : null;
    const target = [active, same, ...[fallback(item && remaining, near)].flat()].find(node => node && usable(node));
    target?.focus({preventScroll: true});
  };
}
