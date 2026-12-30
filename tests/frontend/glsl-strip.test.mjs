import test from 'node:test';
import assert from 'node:assert/strict';
import { copyFileSync, mkdtempSync, readFileSync, readdirSync, rmSync } from 'node:fs';
import { tmpdir } from 'node:os';
import path from 'node:path';
import { fileURLToPath, pathToFileURL } from 'node:url';
import { glslStrip, stripGLSL, stripThreeChunks } from '../../frontend/glsl-strip.js';

const FOLDER = new URL('../../frontend/src/atlas/', import.meta.url);
const SHADERS = readdirSync(FOLDER).filter(name => name.endsWith('.glsl'));
/** The tokens a GLSL compiler sees, with every directive as one token. @param {string} source */
const tokens = source => source.replace(/\/\*(?![A-Z]+\*\/)[\s\S]*?\*\/|\/\/[^\n]*/g, ' ').split('\n').flatMap(line => (/^\s*#/.test(line)
  ? [line.trim().replace(/\s+/g, ' ')]
  : line.match(/\/\*[A-Z]+\*\/|[A-Za-z_]\w*|\d+\.?\d*(?:[eE][+-]?\d+)?|\.\d+(?:[eE][+-]?\d+)?|\+\+|--|&&|\|\||[-+*/<>=!]=|\S/g) ?? []));

test('comments, indentation and line breaks go', () => {
  assert.equal(stripGLSL('// what it does\nvoid main() {\n  float a = 1. - .5 * b; // half\n  /* two\n     lines */ c += a;\n}\n'),
    'void main(){float a=1.-.5*b;c+=a;}\n');
});

test('words never join, over a line break or a comment', () => {
  assert.equal(stripGLSL('uniform\nfloat a;\nelse\nif (a) return\nb;'), 'uniform float a;else if(a)return b;\n');
  assert.equal(stripGLSL('float/* x */a;\nint// y\nb;'), 'float a;int b;\n');
});

test('signs that would become another operator keep their space', () => {
  for (const [source, expected] of [['a - -b', 'a - -b'], ['a + +b', 'a + +b'], ['a - b', 'a-b'], ['a-- - b', 'a-- -b'], ['a - --b', 'a - --b'],
    ['a -\n-b', 'a - -b'], ['x = -1. + .5', 'x=-1.+.5'], ['a / b', 'a/b'], ['a /\n/* c */ b', 'a/b']]) {
    assert.deepEqual(tokens(stripGLSL(source)), tokens(source), source);
    assert.equal(stripGLSL(source), `${expected}\n`);
  }
});

test('preprocessor lines stay on their own lines with their spaces', () => {
  const source = 'float a;\n  #define HALF (.5)\n#define  TWICE(x)   (x * 2.)\n#ifdef HALF // why\n  a = HALF;\n#else\na = 1.;\n#endif\nb = a;';
  assert.equal(stripGLSL(source), 'float a;\n#define HALF (.5)\n#define TWICE(x) (x * 2.)\n#ifdef HALF\na=HALF;\n#else\na=1.;\n#endif\nb=a;\n');
  assert.equal(stripGLSL('#define LONG a + \\\n  b\nc;'), '#define LONG a + b\nc;\n', 'a continued directive is one line');
  assert.equal(stripGLSL('#define A 1 /* two\nlines */\nb;\r\nc;'), '#define A 1\nb;c;\n');
});

test('a marker for another chunk survives on its own line', () => {
  assert.equal(stripGLSL('a; /*REGION*/ b;'), 'a;\n/*REGION*/\nb;\n');
  assert.ok(stripGLSL(readFileSync(new URL('post.glsl', FOLDER), 'utf8')).includes('\n#ifdef REGION\n/*REGION*/\n#endif\n'));
});

test('every shader keeps its tokens and ends with a line break', () => {
  assert.ok(SHADERS.length >= 8);
  for (const name of SHADERS) {
    const source = readFileSync(new URL(name, FOLDER), 'utf8'), stripped = stripGLSL(source);
    assert.deepEqual(tokens(stripped), tokens(source), name);
    assert.ok(stripped.length < source.length && stripped.endsWith('\n'), name);
    assert.equal(stripGLSL(stripped), stripped, `${name}: nothing is left to strip`);
  }
});

test('only the production build strips raw shaders, including in a checkout with spaces', t => {
  const plugin = glslStrip();
  assert.equal(plugin.apply, 'build');
  assert.equal(plugin.load('/project/src/main.js'), null);
  const folder = mkdtempSync(path.join(tmpdir(), 'shader checkout '));
  t.after(() => rmSync(folder, { recursive: true, force: true }));
  const original = new URL('floor.glsl', FOLDER), copy = pathToFileURL(path.join(folder, 'floor.glsl'));
  copyFileSync(original, copy);
  for (const url of [original, copy]) {
    const file = fileURLToPath(url);
    assert.equal(plugin.load(`${file}?raw`), `export default ${JSON.stringify(stripGLSL(readFileSync(url, 'utf8')))};`);
  }
});

// three's build writes each chunk as one string on a line of its own; evaluating those lines gives the texts.
const THREE = readFileSync(new URL('../../frontend/node_modules/three/build/three.module.js', import.meta.url), 'utf8');
/** @param {string} code @returns {Map<string, string>} */
const chunks = code => new Map([...code.matchAll(/^(?:var|const) ([\w$]+) = (".*");$/gm)].map(([, name, text]) => [name, JSON.parse(text)]));
/** @param {string} text the lines three itself looks for: directives, includes and loop marks */
const directives = text => text.split('\n').filter(line => /^\s*#/.test(line)).map(line => line.trim().replace(/\s+/g, ' '));
// WebGLProgram's own pattern for the loops it writes out, read from three so that an update is followed;
// three puts numbers in place of the counts first.
const UNROLL = new RegExp(/const unrollLoopPattern = \/(.+)\/g;/.exec(THREE)?.[1] ?? assert.fail('three has no unroll pattern'), 'g');
const unrolled = (/** @type {string} */ text) => [...text.replace(/\b(?:NUM|UNION)_[A-Z_]+/g, '4').matchAll(UNROLL)]
  .map(([, start, end, body]) => [start, end, tokens(body)]);

test("three's shader chunks keep their tokens, directives and loops", () => {
  const before = chunks(THREE), after = chunks(stripThreeChunks(THREE));
  assert.ok(before.size > 100 && before.has('skinning_vertex'));
  assert.deepEqual([...after.keys()], [...before.keys()]);
  let loops = 0;
  for (const [name, source] of before) {
    const text = after.get(name) ?? '';
    assert.deepEqual(tokens(text), tokens(source), name);
    assert.deepEqual(directives(text), directives(source), name);
    const written = unrolled(source);
    assert.deepEqual(unrolled(text), written, name);
    loops += written.length;
  }
  assert.equal(loops, THREE.match(/#pragma unroll_loop_start(?!\\s)/g)?.length, 'every marked loop is found');
});

test("nothing else in three's module changes", () => {
  // Chunk strings blanked on both sides; a chunk that became one line has lost its line break mark.
  const names = new Set([...chunks(THREE)].filter(([, text]) => text.includes('\n')).map(([name]) => name));
  const rest = (/** @type {string} */ code) => code.split('\n').map(line => {
    const name = /^(?:var|const) ([\w$]+) = "/.exec(line)?.[1];
    return name && names.has(name) ? name : line;
  });
  assert.deepEqual(rest(stripThreeChunks(THREE)), rest(THREE));
});

test('the build strips the chunks of three.module.js alone and stops when it finds none', () => {
  const { transform } = glslStrip(), code = 'var a_vertex = "#ifdef A\\n\\tx = 1.0 * y;\\n#endif";\nconst b = "a  b";';
  assert.equal(transform(code, '/p/node_modules/three/build/three.module.js')?.code, 'var a_vertex = "#ifdef A\\nx=1.0*y;\\n#endif";\nconst b = "a  b";');
  assert.equal(transform(code, '/p/node_modules/three/build/three.core.js'), null);
  assert.equal(transform(code, '/p/src/body.js'), null);
  assert.throws(() => stripThreeChunks('const b = "a  b";'), /no shader chunks/);
});
