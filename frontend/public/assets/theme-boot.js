// Runs before the first paint: a static classic script in <head>, because the Content-Security-Policy
// forbids inline code. A stylesheet the parser writes holds back the first paint, one a script appends
// does not, so the stored theme (appearance-store.js) never flashes the default. Id pattern, address,
// attributes and ?theme=nil are those of src/theme-ids.js.
(function () {
  try {
    var theme = JSON.parse(localStorage.getItem('healthos.appearance')).theme;
    if (/[?&]theme=nil(&|$)/.test(location.search)) theme = 'nil';
    if (typeof theme !== 'string' || !/^[a-z0-9][a-z0-9-]{0,47}$/.test(theme)) return;
    document.documentElement.dataset.theme = theme;
    // eslint-disable-next-line no-unsanitized/method -- the id has only letters, digits and hyphens
    if (theme !== 'nil') document.write('<link rel="stylesheet" id="theme-sheet" data-theme-sheet="' + theme + '" href="/api/themes/' + theme + '.css?' + Math.random() + '">');
  } catch { /* Nothing stored or unreadable: the default look, Nil. */ }
})();
