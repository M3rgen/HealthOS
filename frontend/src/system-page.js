// Sistem page: the panels load when the page opens. A service that does not answer resolves
// every panel to a clear "ulaşılamıyor" text instead of leaving "yükleniyor" on screen.
import { setupRecoveryDrill } from './connection-panel.js';
import { $, setText } from './dom.js';
import { setupCoverage } from './coverage.js';
import { todayKey } from './dates.js';
import { setupDevices } from './devices.js';
import { t } from './i18n/index.js';
import { drillDetail } from './recovery-drill.js';
import { sourceEnabled } from './sources.js';
import { state } from './state.js';
import { setupWebhookStatus } from './webhook-status.js';
import './styles/about.css';

const system = t.systemStatus;

/** @param {Parameters<typeof import('./apple-import.js').setupAppleImport>[0]} options */
function appleLoader(options) {
  /** @type {Promise<ReturnType<typeof import('./apple-import.js').setupAppleImport>> | undefined} */
  let apple;
  return async () => {
    if (!sourceEnabled(state.health, 'apple')) {
      (await apple)?.hide();
      return;
    }
    apple ??= import('./apple-import.js').then(module => module.setupAppleImport(options));
    const importer = await apple;
    if (sourceEnabled(state.health, 'apple')) await importer.show();
  };
}

/** @param {Parameters<typeof import('./identity-rules.js').setupIdentityRules>[0]} options */
function identityRulesLoader(options) {
  /** @type {Promise<ReturnType<typeof import('./identity-rules.js').setupIdentityRules>> | undefined} */
  let identityRules;
  return async () => {
    if (!sourceEnabled(state.health, 'google')) {
      (await identityRules)?.hide();
      return;
    }
    identityRules ??= import('./identity-rules.js').then(module => module.setupIdentityRules(options));
    const panel = await identityRules;
    if (sourceEnabled(state.health, 'google')) panel.show();
  };
}

/** @param {{request: typeof import('./api.js').request, refresh: () => Promise<void>}} parts */
export function setupSystemPage({ request, refresh }) {
  setupRecoveryDrill(drillDetail);
  const getZone = () => state.zone;
  const coverage = setupCoverage({ request, getZone, getToday: () => todayKey(state.zone) });
  const webhook = setupWebhookStatus({ request, getZone });
  const devices = setupDevices({ request, getZone });
  const loadApple = appleLoader({ request, getZone, onFinished: () => { devices.refresh(); return refresh(); } });
  const loadIdentityRules = identityRulesLoader({ request, getZone });

  function paintUnreachable() {
    for (const id of ['coverage-summary', 'webhook-status-summary', 'devices-summary']) setText($(id), system.unreachable);
    setText($('webhook-status-message'), system.unreachable);
  }
  async function load() {
    if ($('system-panels').hidden) return;
    if (!state.health) {
      paintUnreachable();
      return refresh();
    }
    devices.refresh();
    if (sourceEnabled(state.health, 'google')) {
      coverage.refresh();
      webhook.refresh();
    }
    await loadIdentityRules();
    await loadApple();
  }
  return { load };
}
