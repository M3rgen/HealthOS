const fx = require('./plugin-fixtures.cjs');

// This module is returned only for the installed release's pinned URL. The marketplace and
// the release preview use plain metadata, so the browser never needs code to show them.
const entry = `
export function mount(root, host) {
  host.storage.setItem('mounted', host.slot);
  const title = document.createElement('h3');
  title.textContent = host.t('title');
  const details = document.createElement('output');
  details.setAttribute('aria-live', 'polite');
  const read = document.createElement('button');
  read.textContent = host.locale === 'tr' ? 'İçe aktarımı göster' : 'Show import progress';
  read.onclick = async () => {
    const state = await host.api('/receiver-status');
    if (!state.current_import) return;
    const progress = await host.api('/operations/' + state.current_import.operation_id);
    details.textContent = progress.completed + ' / ' + progress.total;
    host.operation(progress.operation_id);
  };
  root.append(title, read, details);
  return () => root.replaceChildren();
}`;
const css = 'h3 {color:rgb(28,104,128)} button {font:inherit; background-color:var(--surface); color:var(--text)}';

// Each page gets its own writable operator state and request history; callers can also change
// inventory to simulate a managed restart originating on another tab.
function pluginRoutes(data) {
  const state = {inventory:structuredClone(data.pluginInventory), receiver:structuredClone(data.pluginReceiver),
    settings:structuredClone(fx.settings), operation:structuredClone(fx.operation), requests:[], offline:false};
  const prefix = '/api/plugins';
  const owner = prefix + '/' + fx.id;

  state.handle = (route, path, method) => {
    state.requests.push({path, method});
    const json = (body, status = 200) => route.fulfill({json:body, status});
    const activeRow = state.inventory.plugins.find(row => row.id === fx.id && row.enabled && row.state === 'active');
    const development = state.inventory.development;
    const active = !state.inventory.safe_mode && (development?.id === fx.id || activeRow);
    if (path === prefix && method === 'GET') {
      const inventory = structuredClone(state.inventory);
      if (inventory.development && new URL(route.request().url()).searchParams.get('include_share') !== 'true') {
        delete inventory.development.share;
      }
      return json(inventory);
    }
    if (path === prefix + '/setup') return json({authentication_configured:true});
    if (path === prefix + '/catalog' || path === prefix + '/catalog/refresh') {
      return state.offline ? json({detail:'catalog_unavailable'}, 503) : json(fx.catalog);
    }
    if (path === owner + '/preflight') return json(method === 'DELETE' ? {cancelled:true} : fx.preview);
    if (path === owner + '/releases/' + fx.version) return json(fx.release);
    if (path === owner + '/settings') {
      if (method === 'PUT') {
        state.settings.values = route.request().postDataJSON().values;
        return json({generation:++state.settings.generation});
      }
      return json(state.settings);
    }
    if (path === owner + '/assets' && active) {
      return json({...fx.descriptor, archive_sha256:development?.archive_sha256 ?? fx.descriptor.archive_sha256,
        generation:development?.generation ?? activeRow.generation});
    }
    if (path === owner + '/receiver-status') return json(state.receiver);
    if (path === owner + '/operations/' + fx.importProgress.operation_id) return json(fx.importProgress);
    if (path === owner + '/install' || path === prefix + '/operations/' + fx.operation.id) return json(state.operation);
    const hash = state.inventory.development?.archive_sha256 || fx.release.archive_sha256;
    const assets = owner + '/assets/' + hash + '/';
    if (active && path === assets + 'frontend/main.js') return route.fulfill({contentType:'text/javascript', body:entry});
    if (active && path === assets + 'frontend/theme.css') return route.fulfill({contentType:'text/css', body:css});
    return json({detail:'extension_unavailable'}, 404);
  };
  return state;
}
module.exports = {pluginRoutes};
