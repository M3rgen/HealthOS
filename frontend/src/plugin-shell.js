// Empty archives open without loading the plugin host. The normal status read advertises
// an active frontend; a management deep link can always reach core-owned repair controls.
import { $ } from './dom.js';
import { browserStorage } from './local-store.js';
import { isPluginRoute } from './plugins/routes.js';
import { state } from './state.js';

export function setupPluginShell() {
  /** @type {ReturnType<typeof import('./plugins/shell.js').createShell>|null} */
  let shell = null;
  /** @type {Promise<void>|null} */
  let loading = null;
  let seenEmpty = false;
  let resumed = false;
  const hasNamespace = () => {
    const storage = browserStorage();
    try { return !!storage && Object.keys(storage).some(key => key.startsWith('healthos.plugin.')); }
    catch { return false; }
  };
  function load() {
    loading ??= import('./plugins/shell.js').then(module => {
      shell = module.createShell();
      shell.show();
    }).catch(() => { loading = null; window.dispatchEvent(new Event('vite:preloadError')); });
    return loading;
  }
  function show() {
    const nested = state.activePage === 'system' && isPluginRoute(location.hash);
    $('system-panels').hidden = nested;
    $('plugin-workspace').hidden = !nested;
    $('plugins-back').hidden = !nested;
    $('system-plugins').hidden = nested;
    $('refresh-system').hidden = nested;
    if (shell) shell.show();
    else if (nested) void load();
  }
  function update() {
    const hint = state.health?.plugin_frontends;
    if (shell) { shell.update(); return; }
    if (!state.health) return;
    if (hint && seenEmpty) { location.reload(); return; }
    if (hint || hasNamespace()) void load();
    else seenEmpty = true;
  }
  // A previously empty shell has no generation watcher yet. A hint wakes its normal
  // authenticated status read; a suspended tab checks as soon as it becomes visible.
  try {
    const channel = new BroadcastChannel('healthos.plugin-generations');
    channel.onmessage = () => {
      if (shell) return;
      resumed = true;
      if (!document.hidden) window.dispatchEvent(new Event('healthos:plugin-wake'));
    };
  } catch { /* Existing refresh and browser wake handlers still reconcile state. */ }
  document.addEventListener('visibilitychange', () => {
    if (!document.hidden && resumed && !shell) {
      resumed = false;
      window.dispatchEvent(new Event('healthos:plugin-wake'));
    }
  });
  return {show, update};
}
