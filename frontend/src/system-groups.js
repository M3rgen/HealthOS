// Navigation is ready at first paint, even while the System data module is loading.
import { queries } from './breakpoints.js';
import { $ } from './dom.js';
import { t } from './i18n/index.js';
import { createPanelTabs } from './panel-tabs.js';

// Below this size the three groups no longer fit side by side and become tabs (pages.css).
const SYSTEM_TABS = queries.systemTabs;
const GROUPS = /** @type {const} */ (['status', 'devices', 'settings']);

export function setupSystemGroups() {
  const host = /** @type {HTMLElement} */ ($('system-panels'));
  createPanelTabs({
    host, prefix: 'system', listLabel: t.systemTabs.label, media: matchMedia(SYSTEM_TABS), initial: 'status',
    items: GROUPS.map(key => {
      const panel = /** @type {HTMLElement} */ (host.querySelector(`[data-group="${key}"]`));
      panel.setAttribute('aria-label', t.systemTabs[key]);
      return { key, label: t.systemTabs[key], panel };
    }),
  });
}
