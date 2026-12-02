// P14 and the registry issue form accept only these four public fields.
const pluginId = /^(?!.*--)[a-z][a-z0-9-]{0,14}[a-z0-9]\.[a-z][a-z0-9-]{0,14}[a-z0-9]$/;
const repositoryURL = /^https:\/\/github\.com\/[A-Za-z0-9][A-Za-z0-9-]*\/([A-Za-z0-9_.-]+)$/;
const versionText = /^(0|[1-9]\d*)\.(0|[1-9]\d*)\.(0|[1-9]\d*)(?:-([\da-zA-Z-]+(?:\.[\da-zA-Z-]+)*))?(?:\+[\da-zA-Z-]+(?:\.[\da-zA-Z-]+)*)?$/;

/** @param {unknown} value @param {number} limit */
function boundedText(value, limit) {
  return typeof value === 'string' && value.trim() === value && value.length <= limit;
}

/** @param {string} value */
function publicRepository(value) {
  if (!boundedText(value, 512)) return false;
  const name = repositoryURL.exec(value)?.[1];
  return !!name && name !== '.' && name !== '..' && !name.toLowerCase().endsWith('.git');
}

/** @param {string} value @param {string} tag */
function releaseTag(value, tag) {
  if (!boundedText(value, 127) || tag !== 'v' + value) return false;
  const parsed = versionText.exec(value);
  return !!parsed && !parsed[4]?.split('.').some(part => /^0\d+$/.test(part));
}

/** @param {string} id @param {{repository:string,tag:string,version:string}|undefined} details */
export function pluginShareURL(id, details) {
  if (!boundedText(id, 33) || !pluginId.test(id) || !details) return null;
  const {repository, tag, version} = details;
  if (!publicRepository(repository) || !releaseTag(version, tag)) return null;
  const url = new URL('https://github.com/M3rgen/healthos-plugins/issues/new');
  url.search = new URLSearchParams({template: 'share.yml', plugin_id: id, repository, tag, version}).toString();
  return url.href;
}
