/** @param {Record<string, string>} labels @param {string} code */
function label(labels, code) {
  return Object.hasOwn(labels, code) ? labels[code] : code;
}

/**
 * @param {import('./ui-types').ProviderScope | null | undefined} scope
 * @param {typeof import('./i18n/tr.js').tr.providerScope} strings
 * @returns {string[]}
 */
export function scopeLines(scope, strings) {
  if (!scope) return [];
  return scope.parts.flatMap(part => {
    const included = part.included.map(code => label(strings.providers, code)).join(', ');
    const lines = [included ? strings.read(included) : strings.readNone];
    /** @type {Map<string, string[]>} */
    const groups = new Map();
    for (const {provider, reason} of part.excluded) {
      const providers = groups.get(reason) ?? [];
      providers.push(label(strings.providers, provider));
      groups.set(reason, providers);
    }
    for (const [reason, providers] of groups) {
      lines.push(strings.skipped(label(strings.reasons, reason), providers.join(', ')));
    }
    const surface = label(strings.surfaces, part.surface);
    return scope.parts.length > 1 ? lines.map(line => strings.part(surface, line)) : lines;
  });
}
