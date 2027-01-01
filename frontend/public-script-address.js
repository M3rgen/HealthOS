// Gives the scripts that index.html takes from /public the address of their content: ?v=<digest>. The build
// copies them as they are, so their name never changes, and /assets is served without a lifetime of its own:
// a browser may keep such a file for a tenth of its age. index.html is asked for on every load, and with it a
// new first-paint script (public/assets/theme-boot.js) is there at the first load after an update.
import { createHash } from 'node:crypto';
import { existsSync, readFileSync } from 'node:fs';
import path from 'node:path';

const TAG = /<script src="(\/assets\/[\w-]+\.js)">/g;

/** @param {string} html @param {string} publicDir */
export function addressScripts(html, publicDir) {
  return html.replace(TAG, (tag, address) => {
    const file = path.join(publicDir, address);
    if (!existsSync(file)) throw new Error(`The page asks for ${address}, which is not in /public`);
    return `<script src="${address}?v=${createHash('sha256').update(readFileSync(file)).digest('hex').slice(0, 12)}">`;
  });
}

export function publicScriptAddress() {
  let publicDir = '';
  return {
    name: 'healthos-public-script-address',
    configResolved(config) { publicDir = config.publicDir; },
    transformIndexHtml: { order: 'pre', handler: html => addressScripts(html, publicDir) },
  };
}
