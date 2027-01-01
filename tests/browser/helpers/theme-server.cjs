// A small server of its own before the runner's, for what a mocked request cannot show: Playwright switches
// the browser's caches off for a page with routes. It serves the runner's page, one stored appearance choice
// and the themes of themes/, any of which can be withdrawn; everything else is the runner's answer.
const http = require('node:http');
const { BASE } = require('../lib.cjs');
const { themeAnswer } = require('../../../frontend/preview/installed-themes.cjs');

/**
 * `state.selection` is the stored choice, `state.withdrawn` the ids that are gone (as if a stricter server
 * refused them), `state.sheetHeaders` replaces the headers of a sheet, `state.files` maps a path to an answer
 * of the test's own, and `state.asked` lists the requests for sheets.
 */
async function themeServer() {
  const state = { selection: {}, withdrawn: new Set(), sheetHeaders: null, files: new Map(), asked: [] };
  /** @param {import('node:http').IncomingMessage} request @param {string} path */
  function own(request, path) {
    if (state.files.has(path)) return state.files.get(path);
    if (path === '/api/settings/appearance') return { status: 200, headers: { 'content-type': 'application/json', 'cache-control': 'no-store' }, body: JSON.stringify({ selection: state.selection, updated_at: '2031-01-01T00:00:00.000Z' }) };
    const answer = themeAnswer(path);
    if (path === '/api/themes') return { ...answer, body: JSON.stringify({ themes: JSON.parse(answer.body).themes.filter(({ id }) => !state.withdrawn.has(id)) }) };
    if (!answer) return null;
    const id = path.split('/').at(-1).replace('.css', '');
    state.asked.push(id);
    if (state.withdrawn.has(id)) return themeAnswer('/api/themes/nil.css');
    return state.sheetHeaders && answer.status === 200 ? { ...answer, headers: { ...answer.headers, ...state.sheetHeaders } } : answer;
  }
  const server = http.createServer((request, response) => {
    const answer = own(request, new URL(request.url, BASE).pathname);
    if (answer) { response.writeHead(answer.status, answer.headers); response.end(answer.body); return; }
    // The runner's address is fixed here; the request chooses the path and the query only.
    const runner = new URL(BASE), asked = new URL(request.url, BASE);
    const passed = http.request({ hostname: runner.hostname, port: runner.port, path: asked.pathname + asked.search, method: request.method, headers: { ...request.headers, host: runner.host } }, reply => {
      response.writeHead(reply.statusCode, reply.headers);
      reply.pipe(response);
    });
    passed.on('error', () => response.destroy());
    request.pipe(passed);
  });
  await new Promise(resolve => { server.listen(0, '127.0.0.1', resolve); });
  return { state, url: `http://127.0.0.1:${server.address().port}`, close: () => { server.closeAllConnections(); server.close(); } };
}

module.exports = { themeServer };
