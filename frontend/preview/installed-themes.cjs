// The project's own themes, read from themes/ at the repository root, and a server that has all of them installed
// (theme-routes.cjs): what the browser checks' stand-in backend (scripts/test-browser.mjs) answers with.
const { existsSync, readFileSync, readdirSync } = require('node:fs');
const path = require('node:path');
const { pack, themeServer } = require('./theme-routes.cjs');

const FOLDER = path.join(__dirname, '../../themes');
const read = (id, name) => readFileSync(path.join(FOLDER, id, name), 'utf8');

/** The ids in the server's order. */
const installed = () => readdirSync(FOLDER).filter(id => existsSync(path.join(FOLDER, id, 'theme.css'))).sort();

/** One of them as a package entry, as scripts/build_theme_index.py lists it. @param {string} id @param {object} [changes] to its fields @param {string} [css] */
const projectTheme = (id, changes = {}, css = read(id, 'theme.css')) => pack(id, { ...JSON.parse(read(id, 'theme.json')), ...changes }, css);

/** The answer to a GET below /api/themes, for route.fulfill(), or null for any other address. @param {string} pathname */
const themeAnswer = pathname => themeServer({ installed: installed().map(id => projectTheme(id)) }).answer({ path: pathname });

module.exports = { installed, projectTheme, themeAnswer };
