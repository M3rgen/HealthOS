// Only a dedicated server frame can create this button. Chat text always remains a message.
import { request } from './api.js';
import { element } from './dom.js';
import { t } from './i18n/index.js';
import { plainLook } from './plain-look.js';

/** @param {unknown} args */
function argumentObject(args) {
  return args != null && typeof args === 'object' && !Array.isArray(args);
}

/** @param {unknown} seconds */
function validLifetime(seconds) {
  return typeof seconds === 'number' && Number.isInteger(seconds) && seconds >= 1 && seconds <= 120;
}

export function createToolConfirmations() {
  /** @type {Map<string, () => void>} */
  const active = new Map();
  /** @type {Set<string>} */
  const seen = new Set();
  return {
    /** @param {HTMLElement} turn @param {Record<string, unknown>} event */
    show(turn, event) {
      const { operation_id: id, tool, arguments: args, destination, expires_in: expires } = event;
      if (typeof id !== 'string' || !/^[A-Za-z0-9_-]{43}$/.test(id) || seen.has(id) ||
          typeof tool !== 'string' || typeof destination !== 'string' || !argumentObject(args) || !validLifetime(expires)) return;
      seen.add(id);
      const operationId = id;
      const section = document.createElement('section');
      section.className = 'chat-transfer chat-confirmation';
      const title = element('strong', t.umay.proposal);
      const name = element('p', tool);
      const target = element('p', t.umay.destination + ' · ' + destination);
      const label = element('p', t.umay.arguments);
      const values = document.createElement('pre');
      values.tabIndex = 0;
      values.textContent = JSON.stringify(args, null, 2);
      const button = document.createElement('button');
      button.type = 'button';
      button.className = 'button primary';
      button.textContent = t.umay.approve;
      const status = document.createElement('span');
      status.setAttribute('role', 'status');
      section.append(title, name, target, label, values, button, status);
      // The look first: the question's own style is then never the theme's, not even as the start of a transition.
      const themed = plainLook('approval', turn);
      turn.append(section);
      const timer = setTimeout(() => finish(t.umay.expired), Number(expires) * 1000);
      /** @param {string} text */
      function finish(text) {
        if (!active.delete(operationId)) return;
        clearTimeout(timer);
        themed();
        button.disabled = true;
        status.textContent = text;
      }
      active.set(id, () => finish(t.umay.expired));
      button.addEventListener('click', async () => {
        finish(t.umay.confirming);
        try {
          await request('/api/umay/plugin-confirmations', {
            method: 'POST', headers: {'Content-Type': 'application/json', 'X-HealthOS-Request': '1'},
            body: JSON.stringify({operation_id: id}),
          });
          status.textContent = t.umay.confirmed;
        } catch {
          status.textContent = t.umay.confirmationFailed;
        }
      }, {once: true});
    },
    close() { for (const close of active.values()) close(); seen.clear(); },
  };
}
