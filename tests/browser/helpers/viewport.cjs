// Height of the element that is actually on screen: inside the viewport and every clipping ancestor.
const visibleHeight = (page, selector) => page.locator(selector).evaluate(element => {
  let rect = element.getBoundingClientRect();
  let top = Math.max(rect.top, 0), bottom = Math.min(rect.bottom, innerHeight);
  for (let parent = element.parentElement; parent; parent = parent.parentElement) {
    const style = getComputedStyle(parent);
    if (/auto|scroll|hidden|clip/.test(style.overflowY)) {
      rect = parent.getBoundingClientRect();
      top = Math.max(top, rect.top);
      bottom = Math.min(bottom, rect.bottom);
    }
  }
  return Math.max(0, Math.round(bottom - top));
});

const visibleHistoryRows = page => page.evaluate(() => {
  const table = document.querySelector('#history-table').getBoundingClientRect();
  const head = document.querySelector('#history-table thead').getBoundingClientRect();
  return [...document.querySelectorAll('#history-rows tr')].filter(row => {
    const r = row.getBoundingClientRect();
    return r.top >= head.bottom - 1 && r.bottom <= table.bottom + 1;
  }).length;
});

module.exports = {visibleHeight, visibleHistoryRows};
