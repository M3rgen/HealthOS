// The shell owns its routes. Only public plugin and operation identifiers belong in fragments.
export const managerHash = '#/system/plugins';

/** @param {string} id */
export function validPluginId(id) {
  return /^(?!.*--)[a-z][a-z0-9-]{0,14}[a-z0-9]\.[a-z][a-z0-9-]{0,14}[a-z0-9]$/.test(id);
}

/** @param {string} id */
export function pluginPageHash(id) {
  if (!validPluginId(id)) throw new TypeError('invalid_plugin_id');
  return managerHash + '/' + id;
}

/** @param {string} hash */
export function pluginPageFromHash(hash) {
  const prefix = managerHash + '/';
  const id = hash.startsWith(prefix) ? hash.slice(prefix.length) : '';
  return validPluginId(id) ? id : null;
}

/** @param {string} hash */
export function operationFromHash(hash) {
  return /^#\/system\/plugins\/operations\/([0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12})$/.exec(hash)?.[1] ?? null;
}

/** @param {string} hash */
export const isPluginRoute = hash => hash === managerHash || !!pluginPageFromHash(hash) || !!operationFromHash(hash);
