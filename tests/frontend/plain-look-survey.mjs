// Reads the page's scripts and index.html for plain-look-steps.test.mjs: what each script can send or start, and how many
// controls it has. It reads the syntax tree, so quotes, spacing and comments make no difference.
import ts from '../../frontend/node_modules/typescript/lib/typescript.js';

const METHOD = /^(?:post|put|patch|delete)$/i;
/** Addresses a browser goes to by itself: the server acts on the visit. */
const VISIT = /^\/(?:auth|login|logout|oauth)\b/;
/** Words of a question or its answer, as the first or a later word of a text's key. */
const AGREE = 'accept|agree|allow|apply|approve|authori[sz]e|clear|confirm|connect|consent|delete|disconnect|erase|forget|grant|permit|purge|remove|reset|revoke|share|yes';
const KEY = new RegExp(`(?:(?:^|[-_.])(?:${AGREE})|[a-z](?:${AGREE.replace(/\b[a-z]/g, letter => letter.toUpperCase())}))(?![a-z])`);
/** The page's names for its dictionaries, and the functions that look a text up by its key. */
const TEXTS = /^(?:t|labels|words|texts?|\w*Texts?|TEXTS?)$/;
const LISTENS = /^(?:click|submit|change|input|pointerup|pointerdown|mousedown|mouseup|touchend|keydown|keyup)$/;
const MARKUP = /<(?:button|form|dialog|input|select|a)\b/gi;

const literal = node => (ts.isStringLiteralLike(node) ? node.text : null);
const called = node => (ts.isPropertyAccessExpression(node.expression) ? node.expression.name.text : ts.isIdentifier(node.expression) ? node.expression.text : '');
/** The leftmost name of a chain: `t` of t.share.approve. */
function root(node) {
  let at = node;
  while (ts.isPropertyAccessExpression(at) || ts.isElementAccessExpression(at)) at = at.expression;
  return ts.isIdentifier(at) ? at.text : '';
}
const isLocation = node => /(?:^|\.)location(?:\.href)?$/.test(node.getText());

/** Whether this node sends something to the server or leaves for it. @param {ts.Node} node */
function sends(node) {
  const text = literal(node);
  if (text !== null) return METHOD.test(text) || VISIT.test(text);
  // A method that is not written out may be any of them.
  if (ts.isPropertyAssignment(node) && node.name.getText().replace(/['"]/g, '') === 'method')
    return literal(node.initializer) === null && !ts.isArrowFunction(node.initializer) && !ts.isFunctionExpression(node.initializer);
  if (ts.isShorthandPropertyAssignment(node)) return node.name.text === 'method';
  if (ts.isNewExpression(node)) return /^(?:WebSocket|EventSource|XMLHttpRequest)$/.test(node.expression.getText());
  if (ts.isBinaryExpression(node) && node.operatorToken.kind === ts.SyntaxKind.EqualsToken)
    return isLocation(node.left) || (/\.method$/.test(node.left.getText()) && literal(node.right) === null);
  if (!ts.isCallExpression(node)) return false;
  const name = called(node), on = ts.isPropertyAccessExpression(node.expression) ? node.expression.expression : null;
  if (/^(?:assign|replace)$/.test(name)) return on !== null && isLocation(on);
  return /^(?:sendBeacon|submit|requestSubmit|confirm|prompt)$/.test(name) || (on !== null && name === 'send') || node.expression.getText() === 'window.open';
}

/** How many things to press, or listeners for a press, this node makes. @param {ts.Node} node */
function controls(node) {
  if (ts.isStringLiteralLike(node) || ts.isTemplateHead(node) || ts.isTemplateMiddleOrTemplateTail(node)) return node.text.match(MARKUP)?.length ?? 0;
  if (ts.isBinaryExpression(node)) return Number(node.operatorToken.kind === ts.SyntaxKind.EqualsToken && /\.on(?:click|submit|change|input|pointerup|keydown)$/.test(node.left.getText()));
  if (!ts.isCallExpression(node)) return 0;
  const name = called(node), first = node.arguments[0] ? literal(node.arguments[0]) : null;
  if (name === 'addEventListener') return Number(first === null || LISTENS.test(first));
  if (name === 'createElement') return Number(first === null || /^(?:a|button|dialog|form|input|select)$/i.test(first));
  return Number(/button$/i.test(name) || (/^(?:el|element|h)$/.test(name) && /^(?:a|button|dialog|form|input|select)$/i.test(first ?? '')));
}

/** Whether this node takes a text that asks or agrees. @param {ts.Node} node */
function agrees(node) {
  if (ts.isPropertyAccessExpression(node)) return KEY.test(node.name.text) && TEXTS.test(root(node));
  if (ts.isElementAccessExpression(node)) return KEY.test(literal(node.argumentExpression) ?? '') && TEXTS.test(root(node));
  if (ts.isBindingElement(node)) {
    const from = node.parent.parent;
    return ts.isVariableDeclaration(from) && !!from.initializer && TEXTS.test(root(from.initializer)) && KEY.test((node.propertyName ?? node.name).getText());
  }
  return ts.isCallExpression(node) && TEXTS.test(called(node)) && node.arguments.some(each => KEY.test(literal(each) ?? ''));
}

/** Every module a script imports, by its path below src/. @param {string} name @param {ts.SourceFile} tree */
function imports(name, tree) {
  const found = new Set(), base = new URL(name, 'file:///');
  const add = node => { const path = node && literal(node); if (path?.startsWith('.')) found.add(new URL(path, base).pathname.slice(1)); };
  (function walk(node) {
    if (ts.isImportDeclaration(node) || ts.isExportDeclaration(node)) add(node.moduleSpecifier);
    if (ts.isCallExpression(node) && node.expression.kind === ts.SyntaxKind.ImportKeyword) add(node.arguments[0]);
    ts.forEachChild(node, walk);
  })(tree);
  return found;
}

/**
 * @param {string} name the script's path below src/ @param {string} source
 * @returns {{sends: number, controls: number, agrees: boolean, imports: Set<string>}}
 */
export function survey(name, source) {
  const tree = ts.createSourceFile(name, source, ts.ScriptTarget.Latest, true, ts.ScriptKind.JS);
  const result = { sends: 0, controls: 0, agrees: false, imports: imports(name, tree) };
  (function walk(node) {
    if (sends(node)) result.sends += 1;
    result.controls += controls(node);
    result.agrees ||= agrees(node);
    ts.forEachChild(node, walk);
  })(tree);
  return result;
}

/**
 * The page without its comments. A comment ends at the first `-->` after it opens, and one that never ends takes
 * the rest of the page, as in a browser. @param {string} html @returns {string}
 */
function uncommented(html) {
  return html.split('<!--').map((part, index) => {
    if (!index) return part;
    const end = part.indexOf('-->');
    return end < 0 ? '' : part.slice(end + 3);
  }).join('');
}

/**
 * What index.html has that asks or sends by itself: every dialog and form, every link that leaves the page, and each
 * button whose id or data attribute agrees to something. @param {string} html @returns {string[]}
 */
export function places(html) {
  return [...uncommented(html).matchAll(/<(dialog|form|a|button)\b((?:"[^"]*"|'[^']*'|[^>"'])*)>/gi)].flatMap(([, tag, inside]) => {
    const kind = tag.toLowerCase(), value = name => new RegExp(`(?:^|\\s)${name}\\s*=\\s*(?:"([^"]*)"|'([^']*)'|([^\\s>]+))`, 'i').exec(inside)?.slice(1).find(each => each !== undefined);
    const id = value('id'), action = value('action') ?? value('formaction'), href = value('href');
    if (kind === 'a') return href && !href.startsWith('#') ? [`a ${href}`] : [];
    if (kind !== 'button') return [`${kind} ${action ?? `#${id}`}`];
    const data = /\sdata-((?!i18n)[\w-]+)/.exec(inside)?.[1];
    return action ? [`button ${action}`] : KEY.test(id ?? '') ? [`button #${id}`] : KEY.test(data ?? '') ? [`button [data-${data}]`] : [];
  });
}
