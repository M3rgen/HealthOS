import { el, fact, group, timestamp } from './manager-dom.js';
import { t } from './strings.js';

/** @typedef {import('./management').Page} Page */
/** @typedef {import('./management').Manifest} Manifest */
/** @typedef {import('./management').Settings} Settings */
/** @typedef {import('./management').Field} Field */
/** @typedef {import('./management').Value} Value */
/** @typedef {{candidate?:string, ready?:(complete:boolean)=>void, dirty?:()=>void, missing?:(names:string[])=>void, changed?:()=>Promise<void>}} ConfigOptions */
const forbidden = new Set(['__proto__', 'prototype', 'constructor']);

/** @param {string} name */
function key(name) {
  if (!/^[a-z][a-z0-9_]{0,47}$/.test(name) || forbidden.has(name)) throw Error();
  return name;
}

/** @param {Field} field @param {Value | undefined} initial @param {import('./management').Language} lang */
function fieldControl(field, initial, lang) {
  const choices = field.enum || (field.type === 'boolean' ? [true, false] : null);
  if (choices) {
    const select = el('select');
    select.append(el('option', ''));
    choices.forEach((item, index) => {
      const label = typeof item === 'boolean' ? t(lang, item ? 'yes' : 'no') : String(item);
      const option = el('option', label);
      option.value = String(index);
      select.append(option);
    });
    select.value = initial === undefined ? '' : String(choices.indexOf(initial));
    return {control: select, value: () => select.value === '' ? undefined : choices[Number(select.value)]};
  }
  return scalarControl(field,initial);
}

/** @param {Field} field @param {Value | undefined} initial */
function scalarControl(field, initial) {
  const input = el('input');
  const numeric = field.type === 'integer' || field.type === 'number';
  input.type = numeric ? 'number' : 'text';
  if (numeric) input.step = field.type === 'integer' ? '1' : 'any';
  if (field.minimum !== undefined) input.min = String(field.minimum);
  if (field.maximum !== undefined) input.max = String(field.maximum);
  if (field.minLength !== undefined) input.minLength = field.minLength;
  if (field.maxLength !== undefined) input.maxLength = field.maxLength;
  input.value = initial === undefined ? '' : String(initial);
  return {control:input, value:() => input.value === '' ? undefined : numeric ? input.valueAsNumber : input.value};
}

/** @param {Page} page @param {Manifest} manifest @param {Settings} state @param {ConfigOptions} options @param {()=>Promise<void>} reload */
function settingsForm(page, manifest, state, options, reload) {
  const schema = manifest.settings_schema;
  if (!schema || !Object.keys(schema.properties).length) return;
  const area = group(page.panel, t(page.lang, 'settings'));
  const fields = new Map();
  const current = new Map(Object.entries(state.values));
  for (const [name, field] of Object.entries(schema.properties)) {
    key(name);
    const {control, value} = fieldControl(field, current.get(name), page.lang);
    const required = schema.required?.includes(name) ?? false;
    const label = el('label', field['x-labels'][page.lang] + (required ? ' · ' + t(page.lang, 'required') : ''));
    control.required = required && !options.candidate;
    control.addEventListener('input', () => options.dirty?.());
    label.append(control);
    area.append(label);
    fields.set(name, {control, value});
  }
  area.append(page.button(t(page.lang,'save'), async () => {
    const values = new Map();
    for (const [name, {control, value}] of fields) {
      if (!control.reportValidity()) return;
      if (value() !== undefined) values.set(name, value());
    }
    await page.api.request([manifest.id,'settings'], {method:'PUT', body:{values:Object.fromEntries(values)}, candidate:options.candidate});
    await reload();
    page.message(t(page.lang,'saved'));
  }));
}

/** @param {Page} page @param {Manifest} manifest @param {Settings} state */
function complete(page, manifest, state) {
  if (page.signal.aborted) return false;
  return (manifest.settings_schema?.required ?? []).every(name => Object.hasOwn(state.values,key(name)))
    && (manifest.secrets ?? []).every(item => !item.required_for_activation || state.secrets_present[key(item.name)] === true);
}

/** @param {Page} page @param {Manifest} manifest @param {ConfigOptions} [options] */
export async function configuration(page, manifest, options = {}) {
  const get = () => page.api.request([manifest.id,'settings'], {candidate: options.candidate});
  /** @type {Settings} */
  let state = await get();
  if (page.signal.aborted) return;
  /** @type {Map<string, (present:boolean)=>void>} */
  const indicators = new Map();
  async function reload() {
    state = await get();
    if (page.signal.aborted) return;
    for (const [name, display] of indicators) display(state.secrets_present[name] === true);
    reportReadiness();
    await options.changed?.();
  }
  let dirty = false;
  const edited = () => { dirty = true; options.ready?.(false); };
  settingsForm(page, manifest, state, {...options, dirty:edited}, async () => { dirty = false; await reload(); });
  const ordinarySecrets = (manifest.secrets ?? []).filter(item => item.name !== manifest.read_source?.secret);
  if (ordinarySecrets.length) {
    const area = group(page.panel, t(page.lang, 'secrets'));
    for (const descriptor of ordinarySecrets) {
      const name = key(descriptor.name);
      const stateOf = () => state.secrets_present[name] === true;
      const target = {id:manifest.id, name, descriptor, candidate:options.candidate, present:stateOf, reload};
      const display = secretControl(page, area, target);
      indicators.set(name, display);
      display(stateOf());
    }
  }
  reportReadiness();
  function reportReadiness() {
    options.ready?.(!dirty && complete(page, manifest, state));
    const fields = (manifest.settings_schema?.required ?? []).filter(name => !Object.hasOwn(state.values,key(name)));
    const secrets = (manifest.secrets ?? []).filter(item => item.required_for_activation && !state.secrets_present[key(item.name)]);
    options.missing?.([...fields,...secrets.map(item => item.name)]);
  }
}

/** @param {Page} page @param {HTMLElement} area @param {{id:string, name:string, candidate?:string, present:()=>boolean,
 * descriptor:NonNullable<Manifest['secrets']>[number], reload:()=>Promise<void>}} target */
function secretControl(page, area, target) {
  const {id, name, descriptor, candidate} = target, lang = page.lang;
  const field = el('fieldset'), legend = el('legend', descriptor.title[lang]), presence = el('span');
  const input = el('input');
  input.type = 'password';
  input.autocomplete = 'new-password';
  input.minLength = descriptor.min_length;
  input.required = true;
  const label = el('label', descriptor.title[lang]);
  label.append(input);
  const reveal = el('div');
  const path = [id,'secrets',name];
  const set = page.button(t(lang,'set'), async () => {
    if (!input.reportValidity()) return;
    const value = input.value;
    input.value = '';
    reveal.replaceChildren();
    await page.api.request(path, {method:'PUT', body:{value, rotate:target.present()}, candidate});
    await target.reload();
  });
  const generate = page.button(t(lang, 'generate'), async () => {
    reveal.replaceChildren();
    const result = await page.api.request([...path, 'generate'], {method:'POST', body:{rotate:target.present()}, candidate});
    if (page.signal.aborted) return;
    reveal.append(el('p', t(lang, 'showOnce')), el('output', result.token), page.button(t(lang, 'dismiss'), () => reveal.replaceChildren()));
    await target.reload();
  });
  const clear = page.button(t(lang,'clear'), async () => {
    reveal.replaceChildren();
    input.value = '';
    await page.api.request(path, {method:'DELETE', candidate});
    await target.reload();
  });
  field.append(legend, presence, label, set, generate, clear, reveal);
  area.append(field);
  return (/** @type {boolean} */ present) => {
    presence.textContent = t(lang, present ? 'present' : 'absent');
    generate.textContent = t(lang, present ? 'rotateGenerate' : 'generate');
    set.textContent = t(lang, present ? 'rotate' : 'set');
    if (candidate) clear.textContent = t(lang,'resetDraft');
    clear.disabled = !present;
  };
}

/** @param {Page} page @param {HTMLElement} parent @param {import('./management').Receiver} descriptor */
export function receiverTerms(page, parent, descriptor) {
  const {lang} = page;
  const area = group(parent, t(lang, 'receiver') + ' · ' + descriptor.handler);
  fact(area, t(lang, 'route'), descriptor.method + ' ' + descriptor.path);
  fact(area, t(lang, 'secret'), descriptor.secret);
  const declared = group(area, t(lang,'defaults'));
  fact(declared, t(lang,'limit'), descriptor.max_body_bytes);
  fact(declared, t(lang,'rpm'), descriptor.requests_per_minute);
  area.append(el('p', t(lang,'bearer')));
  return area;
}

/** @param {Page} page @param {HTMLElement} parent @param {string} id @param {import('./management').Receiver} descriptor */
export async function receiverSettings(page, parent, id, descriptor) {
  const path = [id, 'receivers',descriptor.handler];
  /** @type {import('./management').ReceiverState} */
  const state = await page.api.request(path);
  if (page.signal.aborted) return;
  const area = receiverTerms(page, parent, descriptor);
  receiverFacts(area, page, state);
  receiverConsent(page,parent,area,descriptor,{id,state});
}

/** @param {HTMLElement} area @param {Page} page @param {import('./management').ReceiverState} state */
function receiverFacts(area,page,state) {
  const {lang} = page;
  fact(area, t(lang,'endpoint'), state.endpoint || t(lang,'unavailable'));
  fact(area, t(lang,'permission'), t(lang,state.granted ? 'granted' : 'notGranted'));
  fact(area, t(lang,'handler'), t(lang,state.handler_enabled ? 'yes' : 'no'));
  fact(area, t(lang,'secret'), t(lang,state.token_present ? 'present' : 'absent'));
  fact(area, t(lang,'ingress'), t(lang,state.ingress_verified ? 'checked' : 'unchecked'));
  if (state.last_ingress_check) fact(area, t(lang,'verified'), timestamp(lang, state.last_ingress_check));
  const effective = group(area, t(lang,'effective'));
  fact(effective, t(lang,'limit'), state.effective_max_body_bytes ?? t(lang,'unavailable'));
  fact(effective, t(lang,'rpm'), state.effective_requests_per_minute ?? t(lang,'unavailable'));
  area.append(el('p', t(lang,'deploy')));
}

/** @param {Page} page @param {HTMLElement} parent @param {HTMLElement} area @param {import('./management').Receiver} descriptor
 * @param {{id:string, state:import('./management').ReceiverState}} target */
function receiverConsent(page, parent, area, descriptor, {id,state}) {
  const path = [id,'receivers',descriptor.handler], lang = page.lang;
  const grant = page.button(t(lang, state.granted ? 'revoke' : 'grant'), async () => {
    grant.disabled = true;
    const opts = state.granted ? {method:'POST'} : {method:'POST', body:{confirmation:state.confirmation}};
    try { await page.api.request([...path,state.granted ? 'revoke' : 'grant'], opts); }
    finally {
      parent.replaceChildren();
      if (!page.signal.aborted) await receiverSettings(page, parent, id, descriptor);
    }
  }, !state.granted && (!state.confirmation || !state.endpoint || !state.token_present));
  area.append(grant);
}
