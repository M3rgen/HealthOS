import {el, fact, group} from './manager-dom.js';
import {t} from './strings.js';

/** @param {import('./management').Page} page @param {string} id
 * @param {{safe:boolean, releaseDigest:string}} options */
export async function readSourceSettings(page, id, {safe, releaseDigest}) {
  const {lang} = page;
  const route = [id, 'settings', 'read-source'];
  const parent = group(page.panel, t(lang,'readSource'));
  const section = el('div');
  parent.append(section);

  async function load() {
    /** @type {import('./management').ReadSourceState} */
    const state = await page.api.request(route);
    if (page.signal.aborted || !state.descriptor) return;
    section.replaceChildren();
    const revision = {release_sha256:state.release_sha256, generation:state.generation};
    fact(section, t(lang,'purposes'), state.descriptor.purpose[lang]);
    fact(section, t(lang,'state'), t(lang,state.approved ? 'readSourceApproved' : 'readSourcePending'));
    section.append(el('p', t(lang,'readSourceScope')));
    const label = el('label',t(lang,'readSourceURL'));
    const endpoint = el('input');
    endpoint.type = 'url';
    endpoint.required = true;
    endpoint.maxLength = 2048;
    endpoint.value = state.endpoint ?? '';
    endpoint.disabled = safe;
    label.append(endpoint);
    section.append(label,page.button(t(lang,'readSourceSave'), async () => {
      if (safe || !endpoint.reportValidity()) return;
      await page.api.request(route,{method:'PUT',body:{...revision, endpoint:endpoint.value}});
      await load();
    }, safe));
    const releaseMatches = savedBinding(section, lang, state, releaseDigest);
    if (state.confirmation && !safe && releaseMatches) approval(state, endpoint, state.descriptor.secret);
    if (state.approved) {
      section.append(page.button(t(lang,'readSourceRevoke'), async () => {
        await page.api.request([...route,'revoke'],{method:'POST',body:revision});
        await load();
      }));
    }
  }

  /** @param {import('./management').ReadSourceState} state @param {HTMLInputElement} endpoint @param {string} secret */
  function approval(state, endpoint, secret) {
    const matchesSaved = () => endpoint.value === state.endpoint;
    const credentialButtons = credential(page, section, [id,'secrets',secret], state, {load,matchesSaved});
    const approvalUnavailable = state.approved || !state.secret_present;
    const approve = page.button(t(lang,'readSourceApprove'), async () => {
      if (!matchesSaved()) return;
      await page.api.request([...route,'grant'],{method:'POST',body:{
        release_sha256:state.release_sha256, generation:state.generation,
        endpoint:state.endpoint, confirmation:state.confirmation,
      }});
      await load();
    }, approvalUnavailable);
    section.append(approve);
    const sync = () => {
      const dirty = !matchesSaved();
      for (const button of credentialButtons) button.disabled = dirty;
      approve.disabled = dirty || approvalUnavailable;
    };
    endpoint.addEventListener('input', sync);
    endpoint.addEventListener('change', sync);
  }
  await load();
}

/** @param {HTMLElement} section @param {import('./management').Language} lang
 * @param {import('./management').ReadSourceState} state @param {string} releaseDigest */
function savedBinding(section, lang, state, releaseDigest) {
  if (state.endpoint) {
    fact(section, t(lang,'readSourceSavedURL'), state.endpoint);
    fact(section, t(lang,'readSourceRelease'), state.release_sha256);
  }
  const matches = state.release_sha256 === releaseDigest;
  if (!matches) section.append(el('p', t(lang,'readSourceReleaseChanged')));
  return matches;
}

/** @param {import('./management').Page} page @param {HTMLElement} section
 * @param {string[]} route @param {import('./management').ReadSourceState} state
 * @param {{load:()=>Promise<void>, matchesSaved:()=>boolean}} actions */
function credential(page, section, route, state, {load,matchesSaved}) {
  const {lang} = page;
  const label = el('label',t(lang,'secret') + ' · ' + route[2]);
  const password = el('input');
  password.type = 'password';
  password.autocomplete = 'new-password';
  password.required = true;
  password.maxLength = 4096;
  label.append(password);
  const sourceReview = state.confirmation ?? undefined;
  fact(section,t(lang,'secret'),t(lang,state.secret_present ? 'present' : 'absent'));
  const buttons = [page.button(t(lang,state.secret_present ? 'rotate' : 'set'), async () => {
    if (!matchesSaved() || !password.reportValidity()) return;
    const value = password.value;
    password.value = '';
    await page.api.request(route,{method:'PUT',body:{value,rotate:state.secret_present},sourceReview});
    await load();
  })];
  if (state.secret_present) buttons.push(page.button(t(lang,'clear'), async () => {
    if (!matchesSaved()) return;
    await page.api.request(route,{method:'DELETE',sourceReview});
    await load();
  }));
  section.append(label, ...buttons);
  return buttons;
}
