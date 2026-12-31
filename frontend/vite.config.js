import { defineConfig } from 'vite';
import { atlasDevModels } from './atlas-dev-models.js';
import { cssBreakpoints } from './css-breakpoints.js';
import { performanceBudget } from './build-budget.js';
import { glslStrip } from './glsl-strip.js';
import { htmlI18n } from './html-i18n.js';
import { publicScriptAddress } from './public-script-address.js';
import { thirdPartyLicenses } from './third-party-licenses.js';

export default defineConfig({
  plugins: [htmlI18n(), publicScriptAddress(), glslStrip(), thirdPartyLicenses(), performanceBudget(), atlasDevModels()],
  css: { postcss: { plugins: [cssBreakpoints()] } },
  build: {
    outDir: '../app/static',
    emptyOutDir: true,
    // Keep the dashboard's static imports together. Sharing them with on-demand pages would
    // otherwise split startup across many tiny requests, each compressed separately.
    rolldownOptions: {
      output: {
        codeSplitting: {
          groups: [{ name: 'dashboard', test: /[/\\]src[/\\]main\.js$/, includeDependenciesRecursively: true }],
        },
      },
    },
  },
  server: { proxy: {
    '/api': { target: 'http://127.0.0.1:8000', ws: true },
    '/health': 'http://127.0.0.1:8000',
    '/sync': 'http://127.0.0.1:8000',
    '/google-health': 'http://127.0.0.1:8000',
  } },
});
