// Dev server only: see the Atlas 18 athletes before their packaged models exist. With
//   HEALTHOS_ATLAS_MODELS=<folder holding male.glb and/or female.glb> npx vite --host 127.0.0.1
// the figure manifest (src/atlas-models.js) answers with the raw files of that folder, served
// uncached from where they are. A figure whose file is not there is absent, as in a deployment
// without it. Without the variable, or in a build, nothing changes: the raw files are never copied
// into the repository, published or counted by the figure-asset budget.
import { createReadStream, existsSync, fstatSync } from 'node:fs';
import path from 'node:path';
import { FIGURES, MANIFEST_URL } from './src/atlas-models.js';

export const ATLAS_MODELS_ENV = 'HEALTHOS_ATLAS_MODELS';

/**
 * The manifest and the URL → file table for a folder of raw models.
 * @param {string | undefined} folder
 */
export function atlasDevFiles(folder) {
  /** @type {Record<string, string>} */
  const manifest = {};
  /** @type {Map<string, string>} */
  const files = new Map();
  if (!folder) return { manifest: null, files };
  for (const figure of FIGURES) {
    const file = path.resolve(folder, `${figure}.glb`);
    if (!existsSync(file)) continue;
    manifest[figure] = `atlas-dev-${figure}.glb`;
    files.set(`/models/atlas-dev-${figure}.glb`, file);
  }
  return { manifest, files };
}

/** @param {any} response @param {number} status @param {Record<string, string | number>} headers */
const head = (response, status, headers) => response.writeHead(status, { 'cache-control': 'no-store', ...headers });

/** @param {string} file @param {import('node:http').ServerResponse} response */
function sendModel(file, response) {
  const stream = createReadStream(file);
  /** @param {NodeJS.ErrnoException} error */
  const failed = error => {
    stream.unpipe(response);
    if (response.destroyed) return;
    if (response.headersSent) { response.destroy(); return; }
    const status = ['ENOENT', 'ENOTDIR', 'EISDIR'].includes(error.code ?? '') ? 404 : 500;
    response.removeHeader('content-type');
    response.removeHeader('content-length');
    head(response, status, {});
    response.end();
  };
  stream.once('error', failed);
  response.once('close', () => stream.destroy());
  stream.once('open', fd => {
    try {
      const stat = fstatSync(fd);
      if (!stat.isFile()) {
        stream.destroy(Object.assign(new Error('Atlas model is not a regular file'), { code: 'EISDIR' }));
        return;
      }
      // Use the opened file's size and let the first bytes commit the headers.
      response.setHeader('content-type', 'model/gltf-binary');
      response.setHeader('content-length', stat.size);
      response.setHeader('cache-control', 'no-store');
      stream.pipe(response);
    } catch (error) {
      stream.destroy(error);
    }
  });
}

export function atlasDevModels(folder = process.env[ATLAS_MODELS_ENV]) {
  return {
    name: 'healthos-atlas-dev-models',
    apply: /** @type {const} */ ('serve'),
    /** @param {{middlewares: {use: Function}, config: {logger: {info: Function}}}} server */
    configureServer(server) {
      const { manifest, files } = atlasDevFiles(folder);
      if (!manifest) return;
      server.config.logger.info(`Atlas dev models (${ATLAS_MODELS_ENV}): ${JSON.stringify(manifest)}`);
      const body = JSON.stringify(manifest);
      server.middlewares.use((/** @type {any} */ request, /** @type {any} */ response, /** @type {Function} */ next) => {
        const pathname = new URL(request.url, 'http://dev.invalid').pathname;
        if (pathname === MANIFEST_URL) {
          head(response, 200, { 'content-type': 'application/json' });
          return response.end(body);
        }
        const file = files.get(pathname);
        if (!file) return next();
        sendModel(file, response);
      });
    },
  };
}
