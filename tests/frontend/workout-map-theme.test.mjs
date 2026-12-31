import assert from 'node:assert/strict';
import { registerHooks } from 'node:module';
import { test } from 'node:test';

test('loaded route markers follow responsive theme tokens until the map is destroyed', async () => {
  const modules = new Map([
    ['pmtiles', 'export class Protocol { add() {} } export class PMTiles {}'],
    ['maplibre-gl/dist/maplibre-gl-worker.mjs?url', "export default ''"],
    ['maplibre-gl', `
      export function setWorkerUrl() {}
      export function addProtocol() {}
      export class Map {
        touchZoomRotate = { disableRotation() {} };
        keyboard = this.touchZoomRotate;
        once(name, run) { if (name === 'load') run(); }
        on() {}
        getSource() {}
        setPaintProperty(id, name, value) {
          if (id === 'route-ends' && name === 'circle-color') globalThis.ends = value.slice(-2);
        }
        remove() {}
      }`],
  ]);
  const hooks = registerHooks({
    resolve: (name, context, next) => modules.has(name)
      ? { shortCircuit: true, url: 'data:text/javascript,' + encodeURIComponent(modules.get(name)) } : next(name, context),
  });
  const { openMap } = await import('../../frontend/src/workout-map.js');
  hooks.deregister();
  globalThis.window = new EventTarget();
  globalThis.document = new EventTarget();
  const colors = { '--success': '#0f0', '--bad': '#f00' };
  globalThis.getComputedStyle = () => ({ getPropertyValue: name => colors[name] ?? '#aaa' });
  const track = { summary: { bounds: [0, 0, 1, 1] }, samples: { latitude: [0, 1], longitude: [0, 1] }, laps: [] };
  const map = await openMap({}, track, '/tiles', () => {}, 'Route');
  assert.deepEqual(globalThis.ends, ['rgb(0,255,0)', 'rgb(255,0,0)']);
  colors['--success'] = '#ff0';
  colors['--bad'] = '#00f';
  window.dispatchEvent(new Event('resize'));
  assert.deepEqual(globalThis.ends, ['rgb(255,255,0)', 'rgb(0,0,255)']);
  colors['--success'] = '#fff';
  document.dispatchEvent(new Event('healthos:theme'));
  assert.equal(globalThis.ends[0], 'rgb(255,255,255)');
  map.destroy();
  colors['--success'] = '#000';
  window.dispatchEvent(new Event('resize'));
  document.dispatchEvent(new Event('healthos:theme'));
  assert.equal(globalThis.ends[0], 'rgb(255,255,255)');
});
