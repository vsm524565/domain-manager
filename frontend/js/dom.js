// Pure DOM construction, accessible announcements, and truthful capability badges.
// Never renders raw HTML from untrusted strings and never simulates green/active
// state when a backend capability flag is false.

export function el(tag, props = {}, ...children) {
  const node = document.createElement(tag);
  for (const [key, val] of Object.entries(props)) {
    if (val === undefined || val === null || val === false) continue;
    if (key === 'class') node.className = val;
    else if (key === 'dataset') Object.assign(node.dataset, val);
    else if (key.startsWith('on') && typeof val === 'function') {
      node.addEventListener(key.slice(2).toLowerCase(), val);
    } else if (key === 'hidden' || key === 'disabled' || key === 'checked' || key === 'selected' || key === 'required') {
      node[key] = Boolean(val);
    } else if (key === 'value') {
      node.value = String(val);
    } else {
      node.setAttribute(key, String(val));
    }
  }
  for (const child of children.flat()) {
    if (child === undefined || child === null || child === false) continue;
    node.append(typeof child === 'string' ? document.createTextNode(child) : child);
  }
  return node;
}

export function safeText(val, maxLen = 400) {
  const str = String(val ?? '').replace(/[\u0000-\u0008\u000b\u000c\u000e-\u001f\u007f]/g, ' ').trim();
  return str.length > maxLen ? `${str.slice(0, maxLen - 1)}…` : str;
}

export function fmtTime(iso) {
  if (!iso || typeof iso !== 'string') return '—';
  if (/^\d{4}-\d{2}-\d{2}T/.test(iso)) {
    return iso.replace('T', ' ').replace(/\.\d+Z$/, ' UTC').replace(/Z$/, ' UTC');
  }
  return safeText(iso, 80);
}

const VALID_TONES = new Set(['inactive', 'info', 'ok', 'warn', 'danger']);

export function chip(label, tone = 'inactive') {
  const cls = VALID_TONES.has(tone) ? tone : 'inactive';
  return el('span', { class: `chip ${cls}` }, safeText(label, 80));
}

export function banner({ tone = 'info', role = null, title = '', body = [], actions = [] }) {
  const cls = VALID_TONES.has(tone) ? tone : 'info';
  const ariaRole = role || (cls === 'danger' || cls === 'warn' ? 'alert' : 'status');
  const bodyNodes = Array.isArray(body) ? body : [body];
  return el('section', { class: `banner ${cls}`, role: ariaRole },
    title ? el('strong', {}, safeText(title, 200)) : null,
    ...bodyNodes.map(item => (typeof item === 'string' ? el('p', {}, item) : item)),
    actions.length ? el('div', { class: 'actions' }, ...actions) : null
  );
}

// Truthfully renders backend capability flags. Strictly boolean only:
// true -> active (info), false -> not yet active (inactive), non-boolean -> unknown (warn).
export function renderCapabilityBadges(capabilities) {
  if (!capabilities || typeof capabilities !== 'object') {
    return [chip('Capabilities unknown', 'warn')];
  }
  const items = [
    ['monitoring_active', 'Monitoring runner'],
    ['delivery', 'Alert delivery'],
    ['hostname_activation', 'Hostname activation']
  ];
  return items.map(([key, label]) => {
    const val = capabilities[key];
    if (val === true) return chip(`${label}: active`, 'info');
    if (val === false) return chip(`${label}: not yet active`, 'inactive');
    return chip(`${label}: unknown`, 'warn');
  });
}

export function announce(liveNode, message) {
  if (!liveNode) return;
  liveNode.textContent = '';
  window.requestAnimationFrame(() => {
    liveNode.textContent = safeText(message, 240);
  });
}

export function focusHeading(screenNode) {
  if (!screenNode) return;
  const h1 = screenNode.querySelector('#page-title');
  if (h1) {
    h1.tabIndex = -1;
    h1.focus({ preventScroll: false });
  }
}

export function updateNavCurrent(navNode, activeKey) {
  if (!navNode) return;
  navNode.querySelectorAll('a[data-nav]').forEach(link => {
    if (link.dataset.nav === activeKey) link.setAttribute('aria-current', 'page');
    else link.removeAttribute('aria-current');
  });
}

export function kvList(pairs, extraClass = '') {
  return el('dl', { class: `kv ${extraClass}`.trim() },
    ...pairs.map(([term, value]) => el('div', {},
      el('dt', {}, safeText(term, 120)),
      el('dd', {}, typeof value === 'string' ? safeText(value, 240) : value)
    ))
  );
}
