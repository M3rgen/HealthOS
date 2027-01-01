import assert from 'node:assert/strict';
import { posix } from 'node:path';
import { parseAst } from '../../frontend/node_modules/vite/dist/node/index.js';

export const sourceId = (root, id) => posix.relative(root.replaceAll('\\', '/'), id.replaceAll('\\', '/'));

function* themeImports(node) {
  if (!node || typeof node !== 'object') return;
  if (node.type === 'ImportExpression' && typeof node.source.value === 'string') {
    const target = posix.join('plugins', node.source.value.split(/[?#]/, 1)[0]);
    if (target === 'plugins/themes.js' || target === 'plugins/themes') yield node;
  }
  for (const child of Object.values(node)) {
    if (Array.isArray(child)) {
      for (const item of child) yield* themeImports(item);
    } else {
      yield* themeImports(child);
    }
  }
}

// Chunk metadata identifies the importer but a hoisted import() looks the same in that graph.
export function assertThemeTabTrigger(source) {
  const tree = parseAst(source);
  const contents = tree.body.find(node => node.type === 'FunctionDeclaration' && node.id.name === 'contents');
  const dispatch = contents?.body.body.find(node => node.type === 'SwitchStatement'
    && node.discriminant.type === 'MemberExpression' && node.discriminant.object.name === 'view'
    && node.discriminant.property.name === 'kind' && !node.discriminant.computed);
  const tab = dispatch?.cases.find(arm => arm.test?.value === 'themes');
  const imports = [...themeImports(tree)];
  assert.ok(imports.length === 1 && [...themeImports(tab)].includes(imports[0]),
    'the only import of Themes runs in the Themes view');
}
