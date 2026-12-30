// Sistem › Görünüm: the time zone choice and the figure animation. The values live in
// `state` (zoneChoice/zone/motion); the controls only show and change them.
import { $ } from './dom.js';
import { createDisplayPreferences, figureAnimation } from './display-preferences.js';
import { t } from './i18n/index.js';
import { state } from './state.js';

const system = t.systemStatus;
/** How long a browser that knows no animation preference waits for the server's before the default. */
const MOTION_WAIT_MS = 3000;

/** @param {string | null | undefined} value */
export const validZone = value => {
  if (!value) return false;
  try {
    new Intl.DateTimeFormat('en-US', { timeZone: value });
    return true;
  } catch {
    return false;
  }
};
const deviceZone = (() => {
  try {
    const value = Intl.DateTimeFormat().resolvedOptions().timeZone;
    return validZone(value) ? value : 'UTC';
  } catch {
    return 'UTC';
  }
})();
/** @param {string} choice */
const resolveZone = choice => (choice === 'auto' ? deviceZone : choice);

/** Selects a value, adding it to the list when it is not there. @param {HTMLSelectElement} select @param {string} value */
function showOption(select, value) {
  if (![...select.options].some(option => option.value === value)) select.add(new Option(value, value));
  select.value = value;
}

/**
 * The time zone choice on the page.
 * @param {string} saved this browser's saved choice @param {() => unknown} onZoneChanged
 */
function createZone(saved, onZoneChanged) {
  const control = $('timezone');
  /** The server's choice until applyArrived() shows it. @type {string | null} */
  let arrived = null;
  let loaded = false; // The first applyArrived() has run: a zone that arrives later is shown at once.
  /** @param {string} choice */
  function set(choice) {
    arrived = null;
    state.zoneChoice = choice;
    state.zone = resolveZone(choice);
    showOption(control, choice);
  }
  /** @type {HTMLElement} */ (control.querySelector('option[value="auto"]')).textContent = system.deviceZone(deviceZone);
  set(saved);
  /** Shows the zone that arrived last, unless another was chosen here since. */
  async function applyArrived() {
    loaded = true;
    if (arrived === null || arrived === state.zoneChoice) return;
    set(arrived);
    await onZoneChanged();
  }
  return {
    control,
    set,
    applyArrived,
    /** @param {string} choice @param {boolean} [now] shown at once when the page has loaded */
    arrive(choice, now) {
      arrived = choice;
      if (now && loaded) void applyArrived();
    },
  };
}

/**
 * Reads this browser's saved choice into `state` at once, so the first paint is already right.
 * A browser without a saved animation choice keeps the figure still (`animates`) until the server
 * has answered, the owner has chosen here, or MOTION_WAIT_MS has passed; then the default applies.
 * @param {{onZoneChanged: () => unknown, onMotionChanged: () => void}} handlers
 */
export function setupDisplaySettings({ onZoneChanged, onMotionChanged }) {
  const note = $('display-preferences-note');
  const noteText = { saved: note.textContent, saving: system.preferenceSaving, offline: system.preferenceOffline };
  const display = createDisplayPreferences({ validZone, onStatus(status) {
    // A live region: the same text written again could be announced again, every minute.
    if (note.textContent !== noteText[status]) note.textContent = noteText[status];
  } });
  const motionControl = $('model-motion');
  const stored = display.read();
  const zone = createZone(stored.timezone ?? 'auto', onZoneChanged);
  state.motion = figureAnimation(stored.motion);
  motionControl.checked = state.motion;
  let motionKnown = stored.motion !== undefined;
  /** The preference is `motion` from here on. @param {boolean} motion */
  function settleMotion(motion) {
    if (motionKnown && state.motion === motion) return;
    motionKnown = true;
    state.motion = motion;
    motionControl.checked = motion;
    onMotionChanged();
  }
  if (!motionKnown) setTimeout(() => settleMotion(state.motion), MOTION_WAIT_MS);

  /** @typedef {import('./display-preferences.js').DisplayChoice | null} Answer */
  /** Takes the preferences an answer brought. @param {Answer} preferences @param {boolean} [now] */
  function apply(preferences, now) {
    if (!preferences) return;
    settleMotion(figureAnimation(preferences.motion));
    zone.arrive(preferences.timezone ?? 'auto', now);
  }
  /** @param {Answer} preferences */
  const applyNow = preferences => apply(preferences, true);
  // Only the changed field is saved: the other may be a default nobody chose.
  zone.control.addEventListener('change', async () => {
    zone.set(zone.control.value);
    display.write({ timezone: state.zoneChoice }).then(applyNow);
    await onZoneChanged();
  });
  motionControl.addEventListener('change', () => {
    settleMotion(motionControl.checked);
    display.write({ motion: state.motion }).then(applyNow);
  });
  addEventListener('online', () => display.sync().then(applyNow));
  addEventListener('storage', () => { // Another tab's change; a value it has not stored changes nothing here.
    const { timezone, motion } = display.read();
    if (motion !== undefined) settleMotion(motion);
    if (timezone) zone.arrive(timezone, true);
  });
  return {
    /** Whether the figure may animate now: the preference, once it is known. */
    animates: () => motionKnown && state.motion,
    /**
     * Asks for the preferences saved on another device. The animation applies as soon as they are
     * known; the zone waits for applyZone(), because it fetches the page's data again.
     */
    async sync() {
      apply(await display.sync());
      settleMotion(state.motion); // Without an answer to take, this browser's choice (or the default) stays.
    },
    /** Shows the zone the last sync() brought, unless another was chosen here since. */
    applyZone: zone.applyArrived,
  };
}
