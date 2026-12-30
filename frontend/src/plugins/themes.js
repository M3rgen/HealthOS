// The store's Themes tab: what the registry offers beside what is installed. It ends at "installed";
// the look itself is chosen in the theme gallery. A theme runs no code, so nothing here warns or asks
// for permissions (docs/plugins/THEMES.md).
import { ApiError } from '../api.js';
import { dropTheme } from '../theme-ids.js';
import { el, warning } from './manager-dom.js';
import { t } from './strings.js';
import { ThemeRefusal, themeCalls } from './theme-calls.js';
import { themeRules } from './theme-rules.js';
import './themes.css';

/** @typedef {import('./management').Page} Page */
/** @typedef {import('./management').ListedTheme} ListedTheme */
/** @typedef {ReturnType<typeof themeCalls>} Calls */

const COMMAND = 'docker compose exec -T app healthos theme ';

/** @type {Record<string, [string, string]>} */
const labels = {
  about: ['Tema yalnızca arayüzün görünümünü değiştirir, kod çalıştırmaz.', 'A theme changes how the interface looks. It runs no code.'],
  empty: ['Listede tema yok.', 'The list has no themes.'],
  file: ['Temaları bir dosyadan kurmak için sunucuda şu komutu çalıştırın:', 'To install themes from a file, run this command on the server:'],
  manage: ['Kurulu temaları görmek ve kaldırmak için:', 'To see and remove installed themes:'],
  changes: ['Yenilikler', 'What is new'],
  present: ['Kurulu', 'Installed'],
  different: ['Listede aynı sürümün içeriği farklı.', 'The list has different content for this version.'],
  installed: ['kuruldu. Kendiliğinden uygulanmaz.', 'installed. It is not applied by itself.'],
  updated: ['güncellendi.', 'updated.'],
  removed: ['kaldırıldı.', 'removed.'],
  confirm: ['Bu tema kullanılıyorsa arayüz varsayılan görünüme döner.', 'If this theme is in use, the interface returns to the default look.'],
  confirmRemove: ['Temayı kaldır', 'Remove theme'],
  older: ['Kurulu sürüm daha yeni. Listedeki eski sürüm kurulsun mu?', 'The installed version is newer. Install the older version from the list?'],
  confirmOlder: ['Eski sürümü kur', 'Install older version'],
  faults: ['sorun', 'problems'], fault: ['sorun', 'problem'],
  rule: ['Kural', 'Rule'], line: ['satır', 'line'], field: ['alan', 'field'],
  allowed: ['Tema yapımcısına not:', 'Note for the theme’s author:'],
  // The server's codes.
  registry_unavailable: ['Tema listesine ulaşılamadı.', 'The theme list could not be reached.'],
  theme_list_busy: ['Çok sık denendi. Biraz sonra yeniden deneyin.', 'Too many requests. Try again in a moment.'],
  theme_list_refused: ['HealthOS’un denetimi bu tema listesini reddetti. Listeyi yayımlayanın düzeltmesi gerekir.',
    'HealthOS’s checks refused this theme list. Its publisher has to fix it.'],
  theme_refused: ['HealthOS’un denetimi bu temayı reddetti. Tema yapımcısının düzeltmesi gerekir.',
    'HealthOS’s checks refused this theme. Its author has to fix it.'],
  theme_incompatible: ['Bu HealthOS sürümüne uygun değil.', 'Not made for this version of HealthOS.'],
  theme_not_listed: ['Tema artık listede yok. Yeniden denetleyin.', 'The theme is no longer listed. Check again.'],
  theme_changed: ['Tema bu arada değişti. Yeniden denetleyip kurun.', 'The theme has changed in the meantime. Check again, then install it.'],
  theme_limit: ['En çok 64 tema kurulabilir. Önce birini kaldırın.', 'At most 64 themes can be installed. Remove one first.'],
  theme_body_timeout: ['İstek sunucuya zamanında ulaşmadı. Yeniden deneyin.', 'The request did not reach the server in time. Try again.'],
  plugin_authentication_required: ['Bu kurulumda oturum açma ayarlı değil. Temalar bu sayfadan yönetilemez.',
    'No sign-in is configured on this installation. Themes cannot be managed on this page.'],
  plugin_same_origin_required: ['Sunucu isteğin bu sayfadan geldiğini doğrulayamadı. HealthOS’u kendi adresinden açın.',
    'The server could not confirm that the request came from this page. Open HealthOS at its own address.'],
  theme_storage_unavailable: ['Sunucu temaları saklayamıyor. HEALTHOS_PLUGIN_STATE_DIR klasörünü denetleyin.',
    'The server cannot store themes. Check the HEALTHOS_PLUGIN_STATE_DIR folder.'],
};

/** @param {Page} page @param {string} key */
const text = (page, key) => labels[key][page.lang === 'en' ? 1 : 0];

/** One sentence for any failed call. @param {Page} page @param {unknown} error */
function reason(page, error) {
  if (error instanceof ApiError) return error.message;
  return codeText(page, error instanceof ThemeRefusal ? error.problem.code : '');
}

/** @param {Page} page @param {string} code */
function codeText(page, code) {
  if (code === 'registry_off') return t(page.lang, 'off');
  return Object.hasOwn(labels, code) ? text(page, code) : t(page.lang, 'failed');
}

/** Every broken rule, folded behind their number: whoever installs a theme needs only the sentence above it.
 * @param {Page} page @param {HTMLElement} parent @param {import('./management').ThemeProblem} problem */
function brokenRules(page, parent, problem) {
  if (problem.rule === null) return;
  const faults = problem.refusals, count = faults.length;
  const box = el('details'), list = el('ul');
  list.className = 'plugin-changes';
  list.append(...faults.map(fault => brokenRule(page, fault)));
  // The server names at most 20.
  box.append(el('summary', `${count}${count === 20 ? '+' : ''} ${text(page, count === 1 ? 'fault' : 'faults')}`), list);
  parent.append(box);
}

/** @param {Page} page @param {import('./management').ThemeFault} fault */
function brokenRule(page, { rule, message, line, field, about, allowed }) {
  const item = el('li'), known = themeRules[Number(rule) - 1];
  const place = line ? `${text(page, 'line')} ${line}` : field ? `${text(page, 'field')} ${field}` : '';
  item.append(el('strong', [`${text(page, 'rule')} ${rule}`, about, place].filter(Boolean).join(' · ')));
  item.append(known ? el('p', known[page.lang === 'en' ? 1 : 0]) : english('p', message));
  if (allowed) {
    const note = el('p', text(page, 'allowed') + ' ');
    note.append(english('span', allowed));
    item.append(note);
  }
  return item;
}

/** The server's own words, for a rule this page does not know yet and for the author. @param {'p' | 'span'} tag @param {string | null} words */
function english(tag, words) {
  const node = el(tag, words ?? '');
  node.lang = 'en';
  return node;
}

/** The page follows what the server now has (theme-choice.js). @param {string} id */
const changed = id => document.dispatchEvent(new CustomEvent('healthos:themes', { detail: id }));

/** The installed themes as cards; null when the server could not say, which is not the same as none.
 * @param {PromiseSettledResult<Awaited<ReturnType<Calls['installed']>>>} call */
const inventory = call => (call.status === 'fulfilled'
  ? call.value.themes.map(theme => ({ ...theme, installed_version: theme.version, update: false, problem: null })) : null);

/** @param {Page} page */
export async function themesPage(page) {
  const calls = themeCalls(page.signal);
  const [installed, offered] = await Promise.allSettled([calls.installed(), calls.offered()]);
  if (page.signal.aborted) return;
  const listed = offered.status === 'fulfilled' ? offered.value.themes : [];
  const present = inventory(installed);
  const failures = [offered, installed].flatMap(call => (call.status === 'rejected' ? [call.reason] : []));
  const { locked, again } = storeState(page, failures, listed.length > 0);
  const grid = el('div');
  grid.className = 'theme-grid';
  const retry = again ? [button(page, 'outline', t(page.lang, 'retry'), () => page.open({ kind: 'themes' }))] : [];
  // With themes to choose from they come first; without, asking again does.
  page.panel.append(...(listed.length ? [grid, ...retry] : [...retry, grid]));
  for (const theme of listed) listedCard(page, grid, calls, theme, present);
  // Installed from a file, or taken off the list since: still here, and still removable.
  for (const kept of present ?? []) {
    if (listed.some(({ id }) => id === kept.id)) continue;
    if (locked) card(grid).append(...description(page, kept)); else themeCard(page, grid, calls, kept, null);
  }
}

/** @param {Page} page @param {HTMLElement} grid @param {Calls} calls @param {ListedTheme} theme
 * @param {ListedTheme[] | null} present */
function listedCard(page, grid, calls, theme, present) {
  const local = present?.find(({ id }) => id === theme.id);
  // The calls are independent. If the inventory changed between them, ask for a fresh list. Without an inventory
  // the list's own word on what is installed stands.
  if (present && (local?.version ?? null) !== theme.installed_version) {
    card(grid).append(el('strong', theme.name[page.lang]), el('p', text(page, 'theme_changed')));
    return;
  }
  const different = local?.version === theme.version && local.sha256 !== theme.sha256;
  themeCard(page, grid, calls, different ? local : theme, theme);
}

/** Why there is nothing to choose from, and the way in for a server that cannot reach the registry.
 * `locked`: the page may change nothing at all, because the installation has no login. `again`: asking the
 * registry once more can help.
 * @param {Page} page @param {unknown[]} failures @param {boolean} some the list offers something */
function storeState(page, failures, some) {
  const { panel } = page;
  const refusals = failures.flatMap(error => (error instanceof ThemeRefusal ? [error.problem] : []));
  const refused = /** @param {string} wanted */ wanted => refusals.some(({ code }) => code === wanted);
  const locked = refused('plugin_authentication_required');
  // What went wrong comes first: on a small phone little more than the first lines is in view.
  for (const line of new Set(failures.map(error => reason(page, error)))) warning(page, line);
  for (const refusal of refusals) brokenRules(page, panel, refusal);
  if (!some && !failures.length) panel.append(el('p', text(page, 'empty')));
  if (!some) commands(page, 'file', 'add - < themes.json');
  if (locked) commands(page, 'manage', 'list', 'remove ID');
  const about = el('p', text(page, 'about'));
  about.className = 'fine-print';
  panel.append(about);
  return { locked, again: !locked && !refused('registry_off') };
}

/** @param {Page} page @param {string} purpose @param {string[]} lines */
function commands(page, purpose, ...lines) {
  page.panel.append(el('p', text(page, purpose)), ...lines.map(line => el('code', COMMAND + line)));
}

/** @param {HTMLElement} grid */
function card(grid) {
  const node = el('section');
  node.className = 'theme-card';
  grid.append(node);
  return node;
}

/** @param {Page} page @param {HTMLElement} grid @param {Calls} calls @param {ListedTheme} theme @param {ListedTheme | null} offer */
function themeCard(page, grid, calls, theme, offer) {
  const node = card(grid);
  /** Cards repeat their buttons, so each also names its theme. @param {string} look @param {string} label @param {() => void | Promise<void>} action */
  const own = (look, label, action) => {
    const control = button(page, look, label, action);
    control.setAttribute('aria-label', `${label}: ${theme.name[page.lang]}`);
    return control;
  };
  /** @param {string} key */
  const done = key => {
    if (page.signal.aborted) return;
    page.message(`${theme.name[page.lang]} ${text(page, key)}`);
    theme = offer ?? theme;
    if (offer || theme.installed_version) paint(); else node.remove();
    (node.querySelector('button') ?? page.panel).focus();
  };
  const install = async (downgrade = false) => {
    try {
      const before = theme.installed_version;
      theme.installed_version = (await calls.install(theme, downgrade)).version;
      theme.update = false;
      changed(theme.id);
      done(before ? 'updated' : 'installed');
    } catch (error) {
      if (page.signal.aborted) return;
      const refusal = error instanceof ThemeRefusal ? error.problem : null;
      if (refusal?.code === 'theme_older') { ask('older', 'confirmOlder', () => install(true)); return; }
      page.message(reason(page, error));
      if (refusal && refusal.rule !== null) { theme.problem = refusal; paint(); }
    }
  };
  const remove = async () => {
    try { await calls.remove(theme.id); }
    catch (error) {
      if (!(error instanceof ThemeRefusal && error.problem.code === 'theme_not_installed')) {
        if (!page.signal.aborted) page.message(reason(page, error));
        return;
      }
    }
    (offer ?? theme).installed_version = null;
    (offer ?? theme).update = false;
    if (document.documentElement.dataset.theme === theme.id) dropTheme(); // Whether or not the server can say what is chosen now.
    changed(theme.id);
    done('removed');
  };
  /** A question in place of the card's buttons; the focus is on the way back, so a second Enter changes nothing.
   * @param {string} question @param {string} label @param {() => Promise<void>} action */
  function ask(question, label, action) {
    page.message('');
    const keep = own('outline', t(page.lang, 'keep'), () => { paint(); node.querySelector('button')?.focus(); });
    node.lastElementChild?.replaceChildren(el('p', text(page, question)), own('primary', text(page, label), action), keep);
    keep.focus();
  }
  function paint() {
    const box = el('div');
    box.className = 'plugin-actions';
    if (!theme.problem && theme.installed_version !== theme.version)
      box.append(own(theme.update ? 'primary' : 'outline', t(page.lang, theme.update ? 'update' : 'install'), () => install()));
    if (theme.installed_version) box.append(own('outline', t(page.lang, 'remove'), () => ask('confirm', 'confirmRemove', remove)));
    node.replaceChildren(...description(page, theme, offer), box);
  }
  paint();
}

/** The product's own button in the manager. @param {Page} page @param {string} look `primary` or `outline`
 * @param {string} label @param {() => void | Promise<void>} action */
function button(page, look, label, action) {
  const node = page.button(label, action);
  node.className = `button ${look}`;
  return node;
}

/** What a card shows above its buttons, in the gallery's order: the sample in the theme's own colours, its name and
 * style, then the version. @param {Page} page @param {ListedTheme} theme @param {ListedTheme | null} [offer] */
function description(page, theme, offer) {
  const { lang } = page, sample = el('span'), name = el('strong', theme.name[lang]);
  sample.className = 'theme-sample';
  theme.swatches.forEach((colour, i) => sample.style.setProperty(`--ink-${i}`, colour));
  name.setAttribute('role', 'heading');
  name.setAttribute('aria-level', '3');
  const parts = [sample, name, el('small', theme.style[lang])];
  if (theme.installed_version) {
    const state = el('p', `${text(page, 'present')} · ${theme.installed_version}${theme.update ? ` → ${theme.version}` : ''}`);
    state.className = 'plugin-installed';
    parts.push(state);
  }
  if (!theme.update && theme.installed_version !== theme.version) parts.push(el('p', `${t(lang, 'version')} ${theme.version}`));
  if (theme.update) parts.push(el('p', `${text(page, 'changes')}: ${theme.changes[lang]}`));
  if (offer && theme !== offer) parts.push(el('p', offer.name[lang] + ' · ' + text(page, 'different')));
  const why = el('div');
  if (theme.problem) problem(page, why, theme);
  return [...parts, .../** @type {HTMLElement[]} */ ([...why.children])];
}

/** @param {Page} page @param {HTMLElement} box @param {ListedTheme} theme */
function problem(page, box, { problem: why, healthos_min: from, healthos_max_exclusive: below }) {
  if (!why) return;
  const line = el('p', codeText(page, why.code));
  line.className = 'plugin-warning';
  box.append(line);
  if (why.code === 'theme_incompatible') box.append(el('p', `HealthOS ≥ ${from}, < ${below}`));
  brokenRules(page, box, why);
}
