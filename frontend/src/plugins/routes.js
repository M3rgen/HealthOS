// The shell owns its routes. Only public plugin and operation identifiers belong in fragments.
export const managerHash = '#/system/plugins';
/** The manager with its Themes tab open. */
export const themesHash = managerHash + '/themes';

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

/** The store and the installed plugins, not a plugin's own page. @param {string} hash */
export const isManagerRoute = hash => hash === managerHash || hash === themesHash || !!operationFromHash(hash);

/** @param {string} hash */
export const isPluginRoute = hash => isManagerRoute(hash) || !!pluginPageFromHash(hash);
