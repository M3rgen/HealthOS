// Build only: the shaders (src/**/*.glsl, imported with ?raw) ship without comments, indentation and
// line breaks, and three.js' own shader chunks without the indentation its build leaves in them. The
// dev server keeps the readable source, so a GLSL error names a real line there.
import { readFileSync } from 'node:fs';

/** A comment of capitals only, as in atlas/post.glsl: the place another chunk is compiled into. */
const MARKER = /^\/\*[A-Z]+\*\/$/;
const COMMENT = /\/\*[\s\S]*?\*\/|\/\/[^\n]*/g;

/**
 * GLSL with the same tokens in less text. Preprocessor lines and markers stay on lines of their own,
 * and a directive keeps its single spaces (`#define A (b)` is not `#define A(b)`). A space goes only
 * beside punctuation that cannot merge with what follows it: `a - -b` never becomes `a--b`.
 * @param {string} source @returns {string}
 */
export function stripGLSL(source) {
  const text = source.replace(/\r\n?/g, '\n').replace(/\\\n/g, '')
    .replace(COMMENT, comment => (MARKER.test(comment) ? `\n${comment}\n` : ' '));
  /** @type {string[]} */
  const lines = [];
  let code = '';
  const flush = () => { if (code) lines.push(tighten(code)); code = ''; };
  for (const line of text.split('\n').map(part => part.replace(/\s+/g, ' ').trim()).filter(Boolean)) {
    if (line.startsWith('#') || MARKER.test(line)) { flush(); lines.push(line); } else code += code ? ` ${line}` : line;
  }
  flush();
  return `${lines.join('\n')}\n`; // The next chunk may start with a directive.
}

/** @param {string} code one run of statements with single spaces */
const tighten = code => code.replace(/ ?([{}()[\];,=<>?:*!&|^%]) ?/g, '$1').replace(/(?<![+-]) ?([+-]) ?(?![ +-])/g, '$1')
  .replace(/ ?\/ ?/g, '/');

const THREE = /\/node_modules\/three\/build\/three\.module\.js$/;
/** One of three's shader chunks: `var fog_vertex = "#ifdef USE_FOG\n…";`, a string alone on its line. */
const CHUNK = /^((?:var|const) [\w$]+ = )("(?:[^"\\]|\\.)*\\n(?:[^"\\]|\\.)*");$/gm;

/**
 * three.module.js with the same shader tokens in less text; nothing but the chunks' white space
 * changes. three finds its #include and #pragma lines by their line breaks, which stay.
 * @param {string} code @returns {string}
 */
export function stripThreeChunks(code) {
  let found = 0;
  const stripped = code.replace(CHUNK, (_, name, text) => {
    found++;
    return `${name}${JSON.stringify(stripGLSL(JSON.parse(text)).trimEnd())};`;
  });
  // An update of three may write its chunks in another form: say so instead of shipping them as they are.
  if (!found) throw new Error('glsl-strip: three.module.js holds no shader chunks in the known form');
  return stripped;
}

export function glslStrip() {
  return {
    name: 'healthos-glsl-strip',
    apply: 'build',
    enforce: 'pre',
    /** @param {string} id */
    load(id) {
      if (!id.endsWith('.glsl?raw')) return null;
      return `export default ${JSON.stringify(stripGLSL(readFileSync(id.slice(0, -'?raw'.length), 'utf8')))};`;
    },
    /** @param {string} code @param {string} id */
    transform(code, id) {
      return THREE.test(id.replaceAll('\\', '/')) ? { code: stripThreeChunks(code), map: null } : null;
    },
  };
}
