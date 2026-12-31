# Initial load budget

`frontend/performance-budget.json` records a measured baseline, a 5% target margin and the
historical ceiling for every group. The target is `ceil(measured × 1.05)`; the enforced limit is
`min(target, ceiling)`. A capped group does **not** have the full target margin. Ceilings must not
increase without the maintainer's decision.

Measurement (November 11, 2026, Node 26, locked Vite 8.3.1, offline dependencies):

| Group | Measured bytes | Measured + 5% | Historical ceiling | Enforced limit |
| --- | ---: | ---: | ---: | ---: |
| Initial JS gzip | 50,852 | 53,395 | 56,000 | 53,395 |
| Initial CSS gzip | 19,965 | 20,964 | 20,000 | 20,000 (capped) |
| Deferred JS gzip | 168,342 | 176,760 | 170,000 | 170,000 (capped) |
| Deferred CSS gzip | 130 | 137 | 500 | 137 |
| Lazy JS gzip | 153,704 | 161,390 | 154,290 | 154,290 (capped) |
| Lazy CSS gzip | 14,554 | 15,290 | 14,650 | 14,650 (capped) |
| Map JS gzip | 442,202 | 464,320 | 459,980 | 459,980 (capped) |
| Themes tab JS gzip | 5,520 | 5,800 | 5,800 | 5,800 |
| Themes tab CSS gzip | 462 | 490 | 490 | 490 |
| `assets/boot-guard.js` gzip | 1,770 | 1,860 | 1,860 | 1,860 |
| `assets/theme-boot.js` gzip | 616 | 650 | 970 | 650 |
| Figure assets | 2,817,280 | 2,958,144 | 2,960,000 | 2,958,144 |

The initial, deferred and lazy JS, the initial and lazy CSS, the map and the two scripts were measured
again in the image on December 24, 2026, after the themes had left the build. One enforced limit fell
with that, to 650 B for `assets/theme-boot.js`; the others stand at their ceilings. The two lines of the
Themes tab keep the measurement they were written with; its code is 5,540 B since a later fix.

Initial JS was remeasured on December 22, 2026, with the figure's regions, the 60-day change view and
the themes. The maintainer approved raising its limit from 53,088 to 56,000, which is now also its
ceiling (60,000 before). It was measured again in the image on December 28, 2026, after the start
scripts had been bundled into fewer files: the enforced limit fell from the ceiling to 53,395 B.

Lazy JS and CSS (December 22, 2026) are everything else the page can load on demand: the trend card,
the change view, the theme gallery, the metric history, the plan and so on. Their target is rounded up
to the next 10 B, like that of the map, the Themes tab and the two scripts below. Every emitted script and stylesheet must be counted by some line: a
file that none counts stops the build. A new on-demand file is counted by the lazy lines without any
change here.

Map JS (December 24, 2026) is the workout map: every on-demand chunk that contains a module of
`maplibre-gl` or `pmtiles`, and every script such a chunk names by address; today that is one chunk and
the library's worker. The chunk also holds the small modules of ours that only the map uses
(`workout-map.js`, `workout-map-style.js`). It was part of the lazy JS before, where its size gave the
other scripts 5% of 585 KB to grow in instead of 5% of their own. The old ceiling of 614,270 B is
divided between the two lines: the lazy JS got its full margin as it measured before the rolling
numbers (146,938 B), and the map the remaining 459,980 B, about 4%, so that together they allow no more
than before.

Themes tab JS (approved December 24, 2026) is the plugin store's Themes tab: the chunk that holds
`frontend/src/plugins/themes.js`, which is fetched when the tab is opened. It has the tab's page and cards,
its calls (`theme-calls.js`) and the texts of the theme rules in Turkish and English (`theme-rules.js`), and
nothing else: `npm run test:build` stops when another module is in it or when something fetches it earlier.
Imported statically, the tab would take the store's own code into this line, which has no room for it.

Themes tab CSS is the stylesheet that comes with that chunk alone, `frontend/src/plugins/themes.css`, under
the same rule (confirmed by the maintainer on December 24, 2026). The gallery's cards, which the tab also shows, stay with the lazy CSS.

Two scripts are copied from `/public` as they are and run beside the modules: `assets/theme-boot.js`
puts the stored theme in place before the first paint, and `assets/boot-guard.js` shows a message when
the modules cannot start. Each has its own line under `publicScripts` (December 24, 2026; they were
reported without a limit before). Any other script or stylesheet in `/public` stops the build until it
has a line there.

What the lines do not catch: if other code imports the map statically, the bundler can put that code in
the map's chunk, and it then counts in the map line instead of the lazy one (`npm run test:build` stops
when the map line holds anything but the library's chunk and its worker, a plain build does not). Code
that only the map imports is seen by the map line alone, whose room is larger than its own size would
give it.

Figure assets were remeasured on November 20, 2026, when the single MakeHuman figure (1,425,016 B)
was replaced by a male and a female figure, and again on November 21, 2026 for the corrected
figures (male 934,564 B, female 1,150,856 B). The maintainer approved raising that ceiling from
1,950,000 to 2,680,000, and on November 28, 2026 to 2,960,000 for the rigged figures (2,817,280 B
with their textures), whose measurement the table still shows. The group sums every model the
figure manifest lists, so no figure can grow unnoticed although a viewer downloads only the one it
shows. In December 2026 the single male Atlas athlete replaced both figures and their textures: the
group is now 1,386,892 B, and the baseline and its limit were left unchanged.

Themes have no line, except that the colours of the default (Nile) are in the initial CSS. The others are
not built: the server installs them and serves the chosen one's stylesheet, uncompressed and at most
16 KiB, which `app/core/theme_sheet.py` enforces ([rule 2](plugins/THEMES.md#the-package-and-the-text)). A
page loads at most the chosen one, and another one while it is being tried. A theme stylesheet that
finds its way back into the build counts in the line of whatever loads it, or stops the build when
nothing does.

To update a measurement, build the image's frontend stage and read its report. The image is the judge:
the same files compress up to 0.6% smaller with a Mac's Node. From the repository root:

```sh
docker build --target frontend -t healthos-frontend .
docker run --rm healthos-frontend node -p 'const r = JSON.parse(fs.readFileSync("/app/static/performance-budget-report.json")), gzip = lines => Object.fromEntries(Object.entries(lines).map(([key, line]) => [key, line.gzip])); JSON.stringify({ budgets: { js: r.initial.js.gzip, css: r.initial.css.gzip, deferredJs: r.deferred.js.gzip, deferredCss: r.deferred.css.gzip, lazyJs: r.lazy.js.gzip, lazyCss: r.lazy.css.gzip, mapJs: r.map.js.gzip, themesTabJs: r.themesTab.js.gzip, themesTabCss: r.themesTab.css.gzip, figureAssets: r.figure.bytes }, publicScripts: gzip(r.publicScripts) }, null, 2)'
```

The output has the keys of `frontend/performance-budget.json`: copy each number that should change into
the `measured` field under the same key, and leave `ceiling` alone. Where the ceiling is above the
target (`deferredCss` and `figureAssets`), a higher `measured` also raises the enforced
limit, so refresh those lines only on purpose. Review the measurement and computed limit
diff, then run `npm run test:unit` and `npm run test:build` from `frontend`. Keep the 5% target and
historical ceilings unchanged. If a build already exceeds a limit, it writes no report; its `[budget]`
lines and its error print the measured bytes. Investigate the growth before changing the baseline. This
update is deliberate, never an automatic part of the build.

`build-budget.js` is a Vite production plugin; it does not depend on an npm script or a fixed output
directory. `npm run build`, `npx vite build`, CI's `--outDir` build and the browser runner's
programmatic build all go through the same check. It follows the static imports from the entry
HTML's module scripts, modulepreload and stylesheet roots, chunk CSS dependencies and local CSS
imports. Shared files are counted once. Images, fonts and source maps are not counted, except the 3D model and textures the deferred code
asks for at run time, and every model a figure manifest it reads (`/models/figures.json`) lists (`figureAssets`).

The report gives raw and gzip (level 9, per file) bytes separately for each group. On successful
builds the same values are written to `performance-budget-report.json`. Only the gzip totals of the
initial, deferred and lazy JS and CSS, the map's JS, the Themes tab's JS and CSS, each script copied from
`/public` and the figure's asset bytes are limited; equal passes,
and exceeding stops the build with an error stating measurement and limit. Body/three.js chunks and
their dependencies are reported separately. If body
or three.js, identified by module id, enters the static startup graph, the build fails regardless
of size. It also fails when `performance-budget.json` lacks the line of a group, names a group that is
not measured, or has a line that gives no limit (a missing `ceiling`, for example).

`npm run test:unit` tests the graph and limits; `npm run test:build` exercises a real Vite build with
a controlled JS or CSS overrun and an alternative output directory. Both are part of `make
test-browser`. Browser tests cover visibility, pending measurements, motion preference, focus and a
working interface on a load error.
