// A local, synthetic DOM and API host for trusted prebuilt ES modules.
import fs from "node:fs";
import { pathToFileURL } from "node:url";

class Element {
  constructor(doc) { this.ownerDocument = doc; this.children = []; this.parent = null; this.text = ""; }
  set textContent(value) { this.text = String(value); this.children = []; }
  get textContent() { return this.text + this.children.map(child => child.textContent).join(""); }
  append(...items) {
    for (const item of items) {
      const child = typeof item === "string" ? this.ownerDocument.createTextNode(item) : item;
      child.parent = this; this.children.push(child);
    }
  }
  appendChild(child) { this.append(child); return child; }
  remove() { if (this.parent) this.parent.children = this.parent.children.filter(child => child !== this); this.parent = null; }
  replaceChildren(...items) { this.textContent = ""; this.append(...items); }
}

const input = JSON.parse(fs.readFileSync(0, "utf8"));
const document = {
  createElement() { return new Element(document); },
  createTextNode(value) { const el = new Element(document); el.textContent = value; return el; },
};
globalThis.document = document;
globalThis.fetch = () => { throw new Error("unmocked_browser_request"); };
const root = document.createElement("section");
const callbacks = new Set(), calls = [], operations = [];
let layouts = 0;
const host = {
  slot: input.slot, locale: input.locale, timezone: input.timezone,
  t(key) {
    if (!Object.hasOwn(input.strings[this.locale], key)) throw new Error("unknown_locale_key");
    return input.strings[this.locale][key];
  },
  async api(path, options = {}) {
    if (!path.startsWith("/") || path.startsWith("//") || !Object.hasOwn(input.responses, path)) {
      throw new Error("unmocked_plugin_api");
    }
    calls.push({ path, method: options.method || "GET" });
    return structuredClone(input.responses[path]);
  },
  subscribe(callback) { callbacks.add(callback); return () => callbacks.delete(callback); },
  operation(id) { operations.push(id); },
  requestLayout() { layouts++; },
  async upload(path, file, options = {}) {
    options.signal?.throwIfAborted();
    options.onProgress?.({completed: file.size, total: file.size});
    return this.api(path, {method: "POST"});
  },
  formatDate(value, options = {}) { return new Intl.DateTimeFormat(this.locale, {...options, timeZone:this.timezone}).format(new Date(value)); },
  formatNumber(value, options = {}) { return new Intl.NumberFormat(this.locale, options).format(value); },
};

try {
  const { mount } = await import(pathToFileURL(input.module));
  const cleanup = await mount(root, host);
  if (typeof cleanup !== "function") throw new Error("missing_cleanup");
  const initial = root.textContent;
  if (input.nextLocale) {
    host.locale = input.nextLocale;
    for (const callback of [...callbacks]) await callback({locale: host.locale});
  }
  const updated = root.textContent;
  await cleanup();
  process.stdout.write(JSON.stringify({
    initial, updated, after_cleanup: root.textContent, remaining_subscriptions: callbacks.size,
    operations, calls, layouts,
  }));
} catch {
  process.stderr.write("frontend_fixture_failed\n"); process.exitCode = 1;
}
