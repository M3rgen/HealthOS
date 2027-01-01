// Exercise the real dashboard response and CSP without a database or external services.
const assert = require('node:assert/strict');
const {spawn} = require('node:child_process');
const {once} = require('node:events');
const fs = require('node:fs');
const os = require('node:os');
const path = require('node:path');
const readline = require('node:readline');
const {launch, OUTPUT, run} = require('./lib.cjs');
const {checkPluginDocument} = require('./helpers/plugin-document.cjs');
const fx = require('../../frontend/preview/fixtures.cjs');
const ROOT = path.resolve(__dirname,'../..');

async function dashboardFixture(page, origin) {
  const data = new Map([
    ['/api/settings/display',{timezone:'UTC'}],['/health',fx.health],['/api/dashboard',fx.dashboard],['/api/profile',fx.userProfile],
    ['/api/dashboard/body',fx.body],
    ['/api/dashboard/baseline',params => ({...fx.baseline(params),rows:[]})],
    ['/api/plugins',fx.pluginInventory],['/api/settings/appearance',fx.appearanceSettings],
    ['/api/devices',fx.devices],['/sync/status',fx.syncStatus]
  ]);
  for (const [pathname, json] of data) {
    await page.route(url => url.origin === origin && url.pathname === pathname,
      route => route.fulfill({json: typeof json === 'function' ? json(new URL(route.request().url()).searchParams) : json}));
  }
}

run(async () => {
  const scratch = fs.mkdtempSync(path.join(os.tmpdir(),'healthos-document-'));
  const browser = await launch();
  let server;
  try {
    let build = path.join(OUTPUT,'dist');
    if (!fs.existsSync(path.join(build,'index.html'))) {
      build = path.join(scratch,'dist');
      const vite = spawn(process.execPath,[path.join(ROOT,'frontend/node_modules/vite/bin/vite.js'),
        'build','--outDir',build],{cwd:path.join(ROOT,'frontend'),stdio:'ignore'});
      assert.equal((await once(vite,'close'))[0],0);
    }
    server = spawn(path.join(ROOT,'.venv/bin/python'),['-m','tests.support.plugin_dashboard_server',build],
      {cwd:scratch,env:{PATH:process.env.PATH,HOME:scratch,PYTHONPATH:ROOT,APP_ENV:'test',
        HEALTHOS_SOURCES:'none',DATABASE_URL:'sqlite+aiosqlite:///:memory:',HEALTHOS_PLUGIN_REGISTRY:'off'},
      stdio:['ignore','pipe','inherit']});
    const output = readline.createInterface({input:server.stdout});
    const ready = Promise.race([once(output,'line').then(([line]) => Number(line)),
      once(server,'exit').then(() => {throw new Error('dashboard server exited before binding');})]);
    const port = await ready;
    assert.ok(Number.isInteger(port) && port>0);
    const page = await browser.newPage();
    await page.goto('http://healthos.localhost:' + port + '/health/live');
    const failures = [];
    page.context().on('response', response => {
      if (response.status() >= 500) failures.push(new URL(response.url()).pathname);
    });
    await checkPluginDocument(page,dashboardFixture);
    assert.deepEqual(failures, [], 'all dashboard reads use fixtures on the database-free server');
    console.log('PASS dashboard document CSP, same-origin assets and Umay socket; ten blocked operations and real outbound link control');
  } finally {
    await browser.close();
    if (server && server.exitCode === null && !server.signalCode) {
      const closed=once(server,'close'); server.kill(); await closed;
    }
    fs.rmSync(scratch,{recursive:true,force:true});
  }
});
