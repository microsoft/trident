// Copyright (c) Microsoft Corporation.
// Licensed under the MIT License.
// Derived from the Magrathea panel, crates/magrathea-panel/assets/js/lib/vdom.js @ 6c8ed97.

const trees = new WeakMap();
const svg = "http://www.w3.org/2000/svg";
const native = new Set(["value", "checked", "selected", "open", "indeterminate"]);
const reserved = new Set(["key", "ref", "vars", "moveScope", "moveKey", "moveEffect"]);
const eventName = (name) => /^on[A-Z]/.test(name) ? name.slice(2).toLowerCase() : null;

function flatten(children, out) {
  for (const child of children) {
    if (Array.isArray(child)) flatten(child, out);
    else if (typeof child === "string") out.push(child);
    else if (typeof child === "number" && Number.isFinite(child)) out.push(String(child));
    else if (child && typeof child.type === "string") out.push(child);
  }
  return out;
}

export function h(type, props, ...children) {
  const flat = flatten(children, []);
  if (typeof type === "function") {
    const node = type(props ?? {}, ...flat);
    return props?.key != null && node && typeof node === "object"
      ? { ...node, props: { ...node.props, key: props.key } }
      : node;
  }
  return { type, props: props ?? {}, children: flat };
}

function adopt(node) {
  if (node.nodeType !== 1) return { node, type: node.nodeType === 3 ? null : undefined };
  const props = Object.fromEntries(Array.from(node.attributes, ({name, value}) => [name, value]));
  for (const name of native) {
    if (name in node && (name in props || name === "value")) {
      props[name] = name === "value" ? node.defaultValue ?? node.value : true;
    }
  }
  return {
    node, type: node.localName, key: props["data-key"], props,
    adopted: true, children: Array.from(node.childNodes, adopt),
  };
}

function setProp(node, name, before, after) {
  if (before === after || reserved.has(name)) return;
  const event = eventName(name);
  if (event) {
    if (typeof before === "function") node.removeEventListener(event, before);
    if (typeof after === "function") node.addEventListener(event, after);
  } else if (native.has(name) && name in node) {
    const value = name === "value" ? String(after ?? "") : Boolean(after);
    if (node[name] !== value) node[name] = value;
  } else if (after == null || (after === false && !name.startsWith("aria-") && !name.startsWith("data-"))) {
    node.removeAttribute(name);
  } else if (name !== "style" && !/^on/i.test(name) && ["string", "number", "boolean"].includes(typeof after)) {
    node.setAttribute(name, after === true && !name.startsWith("aria-") && !name.startsWith("data-") ? "" : String(after));
  }
}

function patchVars(node, before = {}, after = {}) {
  for (const name of new Set([...Object.keys(before), ...Object.keys(after)])) {
    if (!/^--[a-zA-Z_][\w-]*$/.test(name) || before[name] === after[name]) continue;
    const value = after[name];
    if (typeof value === "string" || Number.isFinite(value)) node.style.setProperty(name, String(value));
    else node.style.removeProperty(name);
  }
}

function dispose(record, claimed) {
  if (claimed?.has(record)) return;
  for (const child of record.children ?? []) dispose(child, claimed);
  record.cleanup?.();
  for (const [name, value] of Object.entries(record.props ?? {})) {
    const event = eventName(name);
    if (event && typeof value === "function") record.node.removeEventListener(event, value);
  }
}

function patch(record, vnode, parent, mounts, moves) {
  if (typeof vnode === "string") {
    const node = record?.node ?? parent.ownerDocument.createTextNode(vnode);
    if (node.data !== vnode) node.data = vnode;
    return { node, type: null };
  }
  const { type, props, children } = vnode;
  const inSvg = type === "svg" || (parent.namespaceURI === svg && parent.localName !== "foreignObject");
  const node = record?.node ?? (inSvg
    ? parent.ownerDocument.createElementNS(svg, type)
    : parent.ownerDocument.createElement(type));
  const old = record?.props ?? {};
  for (const name of new Set([...Object.keys(old), ...Object.keys(props)])) {
    if (native.has(name)) continue;
    setProp(node, name, old[name], props[name]);
  }
  patchVars(node, old.vars, props.vars);
  const previous = record?.children ?? [];
  const scope = props.moveScope ? moveScope(old.moveScope ? previous : []) : moves;
  const next = { node, type, key: props.key, props, children: reconcile(node, previous, children, mounts, scope) };
  if (props.moveScope) mounts.moves.push(() => finishMoves(scope));
  for (const name of native) {
    if (name in props) setProp(node, name, old[name], props[name]);
  }
  next.cleanup = record?.cleanup;
  if (typeof props.ref === "function" && typeof old.ref !== "function") {
    mounts.push(() => {
      const cleanup = props.ref(node);
      if (typeof cleanup === "function") next.cleanup = cleanup;
    });
  } else if (typeof props.ref !== "function" && next.cleanup) {
    next.cleanup();
    next.cleanup = undefined;
  }
  return next;
}

function move(parent, node, before) {
  if (typeof parent.moveBefore === "function" && parent.isConnected && node.isConnected) {
    parent.moveBefore(node, before);
    return;
  }
  const scrolled = [];
  function capture(element) {
    if (element.scrollTop || element.scrollLeft) scrolled.push([element, element.scrollTop, element.scrollLeft]);
    for (const child of element.children ?? []) capture(child);
  }
  capture(node);
  parent.insertBefore(node, before);
  for (const [element, top, left] of scrolled) {
    if (element.scrollTop !== top) element.scrollTop = top;
    if (element.scrollLeft !== left) element.scrollLeft = left;
  }
}

function moveScope(previous) {
  const records = new Map();
  function index(children) {
    for (const record of children) {
      if (record.props?.moveScope) continue;
      const key = record.props?.moveKey;
      if (key != null) records.set(key, record);
      else index(record.children ?? []);
    }
  }
  index(previous);
  return { records, claimed: new Set(), placements: [], removals: [] };
}

function finishMoves({ claimed, placements, removals }) {
  for (const { parent, node, before } of placements) move(parent, node, before);
  for (const { parent, record } of removals) {
    if (claimed.has(record)) continue;
    dispose(record, claimed);
    parent.removeChild(record.node);
  }
}

function reconcile(parent, previous, vnodes, mounts, moves) {
  const keyed = new Map();
  const unkeyed = new Map();
  const adopted = new Map();
  for (const record of previous) {
    if (moves && record.props?.moveKey != null) continue;
    const map = record.adopted && record.key == null ? adopted : record.key == null ? unkeyed : keyed;
    const key = record.key ?? record.type;
    if (!map.has(key)) map.set(key, []);
    map.get(key).push(record);
  }
  const kept = new Set();
  const relocated = new Map();
  const offsets = new Map();
  function take(queue, type) {
    if (!queue) return undefined;
    let index = offsets.get(queue) ?? 0;
    while (index < queue.length) {
      const candidate = queue[index++];
      if (candidate.type !== type) continue;
      offsets.set(queue, index);
      return candidate;
    }
    offsets.set(queue, index);
    return undefined;
  }
  const next = vnodes.map((vnode) => {
    const type = typeof vnode === "string" ? null : vnode.type;
    const key = vnode.props?.key;
    const moveKey = vnode.props?.moveKey;
    let record;
    if (moves && moveKey != null) {
      const candidate = moves.records.get(moveKey);
      if (candidate?.type === type && !moves.claimed.has(candidate)) {
        record = candidate;
        moves.claimed.add(record);
        if (record.node.parentNode !== parent) {
          relocated.set(record.node, vnode.props.moveEffect?.(record.node));
        }
      }
    } else {
      record = (key == null ? take(unkeyed.get(type), type) : take(keyed.get(key), type) ??
        take(keyed.get(String(key)), type)) ?? take(adopted.get(type), type);
    }
    if (record?.node.parentNode === parent) kept.add(record.node);
    return patch(record, vnode, parent, mounts, moveKey != null ? undefined : moves);
  });
  let cursor = parent.firstChild;
  for (const { node } of next) {
    while (cursor && !kept.has(cursor)) cursor = cursor.nextSibling;
    if (node === cursor) cursor = cursor.nextSibling;
    else if (relocated.has(node)) continue;
    else if (node.parentNode === parent) move(parent, node, cursor);
    else parent.insertBefore(node, cursor);
  }
  // Work backward so the next sibling is in place, even when it also moved.
  if (relocated.size) for (let index = next.length - 1; index >= 0; index--) {
    const { node } = next[index];
    if (!relocated.has(node)) continue;
    moves.placements.push({ parent, node, before: next[index + 1]?.node ?? null });
    const effect = relocated.get(node);
    if (effect) mounts.push(effect);
  }
  for (const record of previous) {
    if (kept.has(record.node)) continue;
    if (moves) moves.removals.push({ parent, record });
    else {
      dispose(record);
      parent.removeChild(record.node);
    }
  }
  return next;
}

function keyedFocus(records, active, scoped = false) {
  for (const record of records) {
    if (record.node === active || record.node.contains?.(active)) {
      const inScope = scoped || Boolean(record.props?.moveScope);
      return keyedFocus(record.children ?? [], active, inScope) ??
        (record.key == null ? null : { key: record.key, type: record.type, node: record.node, scoped: inScope });
    }
  }
  return null;
}

function byKey(records, { key, type }, matches = []) {
  for (const record of records) {
    if (record.key === key && record.type === type) matches.push(record.node);
    byKey(record.children ?? [], { key, type }, matches);
  }
  return matches;
}

function descendantPath(root, node) {
  const path = [];
  while (node !== root) {
    path.unshift(Array.from(node.parentNode.children).indexOf(node));
    node = node.parentNode;
  }
  return path;
}

export function render(vnode, container) {
  const previous = trees.get(container) ?? Array.from(container.childNodes, adopt);
  const active = container.ownerDocument.activeElement;
  const inside = active && active !== container && container.contains(active);
  const focus = inside ? keyedFocus(previous, active) : null;
  const path = focus ? descendantPath(focus.node, active) : [];
  const selection = inside && typeof active.selectionStart === "number"
    ? [active.selectionStart, active.selectionEnd, active.selectionDirection] : null;
  const mounts = [];
  mounts.moves = [];
  const next = reconcile(container, previous, flatten([vnode], []), mounts);
  for (const finish of mounts.moves) finish();
  trees.set(container, next);
  const document = container.ownerDocument;
  if (inside && (document.activeElement === active || !document.activeElement || document.activeElement === document.body)) {
    let target = container.contains(active) ? active : null;
    if (!target && focus && !focus.scoped) {
      const candidates = byKey(next, focus);
      if (candidates.length === 1) {
        target = path.reduce((node, index) => node?.children[index], candidates[0]);
        if (target?.localName !== active.localName) target = null;
      }
    }
    if (target && document.activeElement !== target) target.focus?.({ preventScroll: true });
    if (selection && typeof target?.selectionStart === "number" &&
        (target.selectionStart !== selection[0] || target.selectionEnd !== selection[1] ||
         target.selectionDirection !== selection[2])) target.setSelectionRange(...selection);
  }
  for (const mount of mounts) mount();
}
