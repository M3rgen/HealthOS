// Keep the HTML silhouette until after a paint and the model enters the viewport.
// A bounded fallback also covers background tabs and broken observers; a model on a page or tab
// that is not shown (no layout box, or covered) waits for it, because the observer reports when it appears.
// Once the observer has reported, it (or the browser tab's return) ends that wait, not the timer.
// Leaving the page disposes the WebGL model and shows the silhouette again; a page restored from
// the back/forward cache waits for a paint and visibility once more and builds a fresh model.
import { queries } from './breakpoints.js';

const FALLBACK_MS = 5000;

/** @typedef {import('./body.js').BodyViewer} BodyViewer */
/** @typedef {import('./atlas-shape.js').ShapeInput} ShapeInput */
/** @typedef {import('./atlas-models.js').Figure} Figure */

/**
 * Waits for a paint and for the container to enter the viewport, then calls `start`.
 * @param {HTMLElement} container
 * @param {{waiting: () => boolean, start: () => void}} parts
 */
function createViewportWait(container, { waiting, start }) {
  const narrow = matchMedia(queries.overviewTabs);
  // An older browser without checkVisibility can only be asked for the layout box.
  const isShown = () => container.checkVisibility?.({ visibilityProperty: true }) ?? container.getClientRects().length > 0;
  let frame = 0, reported = false, intersecting = false;
  /** @type {ReturnType<typeof setTimeout> | undefined} */
  let fallback;
  /** @type {IntersectionObserver | undefined} */
  let observer;
  /** @type {MutationObserver | undefined} */
  let contents;
  // An observer entry may describe the previous layout, before a card was hidden.
  // On phones neither that entry nor the safety timer may fetch an unseen figure.
  function startWhenShown() {
    if (narrow.matches && (document.hidden || !isShown() || (observer && !intersecting))) return false;
    start();
    return true;
  }
  function startIfSeen() { if (!document.hidden && intersecting) startWhenShown(); }
  function observe() {
    if (!waiting()) return;
    try {
      const watch = new IntersectionObserver(entries => {
        if (observer !== watch) return;
        reported = true;
        intersecting = entries.some(entry => entry.isIntersecting);
        startIfSeen();
      });
      observer = watch;
      observer.observe(container);
    } catch {
      observer?.disconnect();
      observer = undefined;
      startWhenShown(); // No observer: an unseen phone figure keeps waiting on the timer.
      return;
    }
    // A full-size trend card hides the grid through CSS. Its removal can reveal the figure
    // without changing its layout box or intersection.
    const overview = container.closest('#overview');
    if (overview) {
      contents = new MutationObserver(startIfSeen);
      contents.observe(overview, { childList: true });
    }
  }
  function onFallback() {
    // Desktop retains its bounded background-tab fallback.
    if (isShown() && startWhenShown()) return;
    // An observer that works reports the panel's next appearance, and visibilitychange the tab's:
    // no timer is left behind. Without one, or while it has not reported, keep checking.
    if (reported && (document.hidden || !intersecting)) return;
    fallback = setTimeout(onFallback, FALLBACK_MS);
  }
  return {
    arm() {
      fallback = setTimeout(onFallback, FALLBACK_MS);
      frame = requestAnimationFrame(() => { frame = requestAnimationFrame(observe); });
    },
    stop() {
      clearTimeout(fallback);
      cancelAnimationFrame(frame);
      observer?.disconnect();
      contents?.disconnect();
      observer = contents = undefined;
      reported = intersecting = false;
    },
    startIfSeen,
  };
}

/**
 * What a new viewer needs again: the lit region, and the figure's shape with its one owner, the open
 * review's day, otherwise the shown day.
 * @param {() => BodyViewer | null} viewer
 */
function createState(viewer) {
  /** @type {ShapeInput} The neutral build until the page has a day to show. */
  let metrics = { shape: [0, 0, 0, 0] };
  /** @type {ShapeInput | null} */
  let review = null;
  /** @type {import('./atlas-light.js').Light | null} */
  let light = null;
  const apply = () => viewer()?.setBodyMetrics(review ?? metrics);
  return {
    /** A new viewer takes the current state. */
    start() {
      if (review) viewer()?.setViewing(true);
      apply();
      if (light) viewer()?.setLight(light);
    },
    /**
     * The shown day. While a review is open it is kept and applied when the review closes.
     * @param {ShapeInput} value a day's profile values and the record they are compared with
     */
    setBodyMetrics(value) { metrics = value; if (!review) apply(); },
    /** The review's day, or null when it gives the figure back. @param {ShapeInput | null} value */
    setReview(value) {
      if (!value !== !review) viewer()?.setViewing(Boolean(value));
      review = value;
      apply();
    },
    /** Lights a region of the figure, now or once it is there; null lights none. @param {import('./atlas-light.js').Light | null} value */
    setLight(value) { light = value; viewer()?.setLight(value); },
  };
}

/**
 * @param {HTMLElement} container
 * @param {{getMotion: () => boolean, load?: () => Promise<{createBody: (container: HTMLElement, motion: boolean, figure: Figure) => BodyViewer}>}} options
 */
export function setupBodyLoader(container, { getMotion, load = () => import('./body.js') }) {
  /** @type {BodyViewer | null} */
  let body = null;
  /** @type {Figure} Until setFigure is called the male figure is shown. */
  let figure = 'male';
  let started = false, disposed = false, failed = false, visit = 0;
  const reduced = matchMedia('(prefers-reduced-motion: reduce)');
  // The preference and reduced motion only: a hidden page or a panel without a layout box (a phone
  // tab) is the viewer's own business. It holds its clock there and must keep the preference.
  const motion = () => getMotion() && !reduced.matches;
  const updateMotion = () => body?.setMotion(motion());
  const state = createState(() => body);
  const wait = createViewportWait(container, { waiting: () => !started && !disposed, start });
  async function start() {
    if (started || disposed) return;
    started = true;
    wait.stop();
    const current = visit;
    try {
      const { createBody } = await load();
      if (current !== visit) return;
      body = createBody(container, motion(), figure);
      state.start();
      updateMotion();
    } catch {
      if (current !== visit) return;
      failed = true;
      container.dataset.modelFailed = 'true';
    }
  }
  const onVisibility = () => { updateMotion(); wait.startIfSeen(); };
  function arm() {
    wait.arm();
    document.addEventListener('visibilitychange', onVisibility);
    reduced.addEventListener('change', updateMotion);
  }
  function suspend() {
    if (disposed) return;
    disposed = true;
    visit++;
    wait.stop();
    document.removeEventListener('visibilitychange', onVisibility);
    reduced.removeEventListener('change', updateMotion);
    body?.dispose();
    body = null;
    // The disposed model removed its canvas; uncover the silhouette underneath.
    delete container.dataset.modelLoaded;
  }
  /** @param {PageTransitionEvent} event */
  function resume(event) {
    // A failed import is not retried; the silhouette stays.
    if (!event?.persisted || !disposed || failed) return;
    disposed = started = false;
    arm();
  }
  arm();
  window.addEventListener('pagehide', suspend);
  window.addEventListener('pageshow', resume);
  return {
    setBodyMetrics: state.setBodyMetrics,
    setReview: state.setReview,
    setLight: state.setLight,
    /** Lends the figure's clock (atlas-loop.js); false without a viewer. @type {BodyViewer['follow']} */
    follow: tick => body?.follow(tick) ?? false,
    /**
     * Shows the 'male' or 'female' figure (anything else means 'male'). Called before the model has
     * started loading, it decides which file is fetched: only the shown figure is downloaded.
     * @param {Figure} value
     */
    setFigure(value) { figure = value === 'female' ? 'female' : 'male'; body?.setFigure(figure); },
    updateMotion,
  };
}
