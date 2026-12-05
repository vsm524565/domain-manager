// Accessible standalone Sign-in view wired to POST /api/v1/auth/login.
// Never persists passwords, tokens, or credentials in browser storage or DOM.

import { banner, el } from './dom.js';

export function renderAuthView({ mount, api, onSignedIn, initialMessage = null }) {
  let busy = false;
  let errorText = initialMessage;

  const userInput = el('input', {
    id: 'login-username',
    name: 'username',
    type: 'text',
    autocomplete: 'username',
    required: true,
    maxlength: 64
  });

  const passInput = el('input', {
    id: 'login-password',
    name: 'password',
    type: 'password',
    autocomplete: 'current-password',
    required: true,
    maxlength: 1024
  });

  const submitBtn = el('button', { type: 'submit', class: 'btn primary full-width' }, 'Sign in');
  const alertSlot = el('div', { id: 'login-alert-slot' });

  function drawAlert() {
    alertSlot.replaceChildren(
      errorText ? banner({ tone: 'danger', role: 'alert', title: 'Sign-in failed', body: errorText }) : ''
    );
  }

  async function onSubmit(ev) {
    ev.preventDefault();
    if (busy) return;
    const username = userInput.value.trim();
    const password = passInput.value;
    if (!username || !password) {
      errorText = 'Enter both username and password.';
      drawAlert();
      (!username ? userInput : passInput).focus();
      return;
    }

    busy = true;
    errorText = null;
    drawAlert();
    submitBtn.disabled = true;
    submitBtn.textContent = 'Signing in…';

    const res = await api.login(username, password);
    passInput.value = '';
    busy = false;
    submitBtn.disabled = false;
    submitBtn.textContent = 'Sign in';

    if (res.kind === 'ok') {
      onSignedIn();
      return;
    }

    if (res.kind === 'refused' && res.code === 'too_many_attempts') {
      const wait = res.retryAfter ? ` Try again in ${res.retryAfter} seconds.` : '';
      errorText = `Too many sign-in attempts.${wait}`;
    } else if (res.kind === 'refused' && res.code === 'invalid_credentials') {
      errorText = 'Invalid username or password.';
    } else {
      errorText = res.message || 'Unable to sign in right now.';
    }
    drawAlert();
    passInput.focus();
  }

  const form = el('form', { id: 'login-form', class: 'stack', onSubmit },
    el('div', { class: 'field' },
      el('label', { for: 'login-username' }, 'Username'),
      userInput
    ),
    el('div', { class: 'field' },
      el('label', { for: 'login-password' }, 'Password'),
      passInput
    ),
    el('div', { class: 'actions' }, submitBtn)
  );

  const card = el('section', { class: 'card auth-card', 'aria-labelledby': 'page-title' },
    el('div', { class: 'brand-block auth-brand' },
      el('div', { class: 'brand' }, 'Domain', el('span', {}, 'Manager')),
      el('p', { class: 'brand-sub' }, 'Standalone website monitor')
    ),
    el('h1', { id: 'page-title' }, 'Sign in'),
    el('p', { class: 'muted' }, 'Sign in with an administrator account created on this host.'),
    alertSlot,
    form,
    el('p', { class: 'muted small auth-footnote' },
      'Sessions use host-only cookies scoped strictly to this origin. Accounts are managed via the host CLI.'
    )
  );

  drawAlert();
  mount.replaceChildren(card);
  userInput.focus();
}
