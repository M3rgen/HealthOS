# HealthOS custom assets

Everything here is served by Vite from `/assets/...` (it lives in `frontend/public`). UI assets total about 190 KB.
Palette these files were drawn for (dark grey and amber; the default theme is Nil, and the built-in
tiles take the page's hue through `background-blend-mode`): page #181814, surface #20201c, amber #f0c478, muted #b9b7ae, plus the existing metric tokens. Every SVG uses `currentColor`, so the existing CSS tokens color them.

Provenance key:
- **Codex SVG**: hand-authored SVG code written by OpenAI Codex CLI (`codex exec`, model gpt-6.1-sol). It was rendered and checked visually, iterated, then minified by a local script. No third-party icon set was copied. This is original work for the project.
- **gpt-image-2**: raster generated with Codex's built-in image tool (gpt-image-2), then resized and encoded to WebP locally with Pillow. Output is AI-generated and was made for this project; no third-party stock is included.
- **Procedural**: generated with numpy and Pillow (seeded noise and analytic gradients). Original.

## Icons: `icons/` (24×24, stroke 1.75, round caps/joins, `fill="none"`, `stroke="currentColor"`)

| Path | UI slot it replaces / targets | Size | Made with | Provenance |
|---|---|---|---|---|
| icons/steps.svg | `.steps-card .metric-icon` (`data-icon="shoe"`) | 286 B | Codex SVG | original |
| icons/sleep.svg | `.sleep-card .metric-icon` (`data-icon="moon"`) | 230 B | Codex SVG | original |
| icons/heart.svg | `.heart-card .metric-icon` (`data-icon="heart"`) | 275 B | Codex SVG | original |
| icons/hrv.svg | HRV column/metric (new; pulse with R-R interval arrow) | 261 B | Codex SVG | original |
| icons/spo2.svg | SpO₂ column/metric (new) | 316 B | Codex SVG | original |
| icons/workout.svg | Spor tab / workouts (new) | 310 B | Codex SVG | original |
| icons/height.svg | Profile "Boy" measurement (new) | 323 B | Codex SVG | original |
| icons/weight.svg | Profile "Kilo" measurement (new) | 271 B | Codex SVG | original |
| icons/body-fat.svg | Profile "Yağ oranı" (new) | 331 B | Codex SVG | original |
| icons/muscle.svg | Profile "Kas oranı" (new) | 416 B | Codex SVG | original |
| icons/sync.svg | `#sync-button`, `#assistant-reconnect` (`data-icon="sync"`) | 267 B | Codex SVG | original |
| icons/download.svg | `#export-button` "CSV indir" (`data-icon="download"`) | 257 B | Codex SVG | original |
| icons/csv.svg | Optional CSV file glyph (alternative to download) | 322 B | Codex SVG | original |
| icons/plus.svg | `#add-measurement` (`data-icon="plus"`) | 226 B | Codex SVG | original |
| icons/calendar.svg | `#header-date` / date picker trigger (new) | 672 B | Codex SVG | original |
| icons/status.svg | Sistem tab / service status (new) | 258 B | Codex SVG | original |
| icons/close.svg | `#assistant-close`, `#metric-history-close` (`data-icon="close"`) | 199 B | Codex SVG | original |
| icons/send.svg | `#assistant-send` (`data-icon="send"`) | 209 B | Codex SVG | original |
| icons/stop.svg | `#assistant-stop` (`data-icon="stop"`) | 216 B | Codex SVG | original |
| icons/chat-new.svg | `#assistant-new` (`data-icon="chat-new"`) | 275 B | Codex SVG | original |
| icons/chevron-{down,up,left,right}.svg | `.calendar-control` buttons (currently inline filled triangles) | ~194 B each | Codex SVG | original |
| icons/sprite.svg | All of the above as `<symbol id="i-<name>">`, for `<svg><use href="/assets/icons/sprite.svg#i-steps"/></svg>` | 4.1 KB | local script from the files above | original |

## Umay: `umay/`

| Path | UI slot | Size | Made with | Provenance |
|---|---|---|---|---|
| umay/umay.webp | 512×512 full emblem (face plus protective wings and a bird diadem). Use for the chat header or any large image | 39 KB | gpt-image-2. The prompt used the earlier `src/assets/umay.png` avatar (since removed) as a character reference, so identity stays the same | AI-generated for HealthOS |
| umay/umay-256.webp | 256×256 version of the above | 14 KB | same | same |
| umay/umay-64.webp | `.assistant-avatar` (44px circle, replaces `/src/assets/umay.png`). Face-centred crop so it reads at small size | 2 KB | same, cropped | same |
| umay/umay-64@2x.webp | 128px retina version of the 44px avatar (`srcset`) | 4.8 KB | same, cropped | same |
| umay/umay-alt.webp | Alternate 512px emblem: flatter, more poster-like style, braids, large gold wings. Kept as an option only | 30 KB | gpt-image-2, no reference | AI-generated for HealthOS |
| umay/umay-glyph.svg | `.assistant-launcher` glyph (replaces `data-icon="asclepius"`): a spread-wing heraldic bird, Turkic-ornament feel, drawn in currentColor (it renders in `--button-ink` on the amber button) | 354 B | Codex SVG (3 design rounds, variant J) | original |

## Brand: `brand/`

| Path | UI slot | Size | Made with | Provenance |
|---|---|---|---|---|
| brand/healthos-mark.svg | `.brand .brand-mark` inline mark (48 viewBox, stroke currentColor, 3.5). A refined, symmetric pulse: same H plus ECG concept | 241 B | Codex SVG | original, derived from the existing mark |
| brand/healthos-mark-amber.svg | Same geometry, hard-coded #f0c478 (for `<img>` / README) | 236 B | Codex SVG | same |
| brand/favicon.svg | `<link rel="icon" type="image/svg+xml">` (replaces `/healthos-mark.svg`) | 315 B | Codex SVG | same |
| brand/favicon-small.svg | Small-size tuned geometry (stroke 5.5), the source for 16/32 PNG and ICO | 312 B | Codex SVG | same |
| brand/favicon-16.png, favicon-32.png | PNG fallbacks | 0.4 / 0.7 KB | resvg render | same |
| brand/favicon.ico | 16/32/48 multi-size ICO | 3 KB | resvg plus Pillow | same |
| brand/apple-touch-icon.png | `<link rel="apple-touch-icon">` 180px, full-bleed (iOS masks corners itself) | 1.9 KB | resvg | same |
| brand/icon-192.png, icon-512.png | Web manifest icons | 2.8 / 8.8 KB | resvg | same |

## Ambient: `bg/`

| Path | UI slot | Size | Made with | Provenance |
|---|---|---|---|---|
| bg/grain-tile.webp | `body` background: an opaque 256px seamless tile. Mean colour is exactly #181814 (±2–4 levels of warm grain), so text contrast is unchanged | 31 KB | Procedural (periodic FFT-filtered noise), lossless WebP | original |
| bg/grain-overlay.webp | Alternative: a transparent 256px grain to layer over any colour (alpha ≤ 18/255) | 23 KB | Procedural | original |
| bg/vignette.webp | Soft edge darkening, 320×200 RGBA. Stretch it over the viewport (`background-size:100% 100%`) | 4.4 KB | Procedural | original |

## Empty states: `empty/` (viewBox 160×120, stroke 1.75, currentColor; secondary lines use `stroke-opacity=.45`)

| Path | UI slot | Size | Made with | Provenance |
|---|---|---|---|---|
| empty/empty-no-data.svg | "Bu gün için veri yok": `.chart .empty-chart`, `.history-empty`, a day with no data | 500 B | Codex SVG | original |
| empty/empty-no-workouts.svg | "Bu ay antrenman yok": empty Spor/workouts month | 621 B | Codex SVG | original |
| empty/empty-google-disconnected.svg | "Google bağlı değil": unplugged connector, no Google branding | 613 B | Codex SVG | original |

## Integration notes

```css
/* Ambient page background: keeps #181814 as the fallback colour */
body{background:#181814 url(/assets/bg/grain-tile.webp) repeat}
body::before{content:"";position:fixed;inset:0;pointer-events:none;z-index:0;
  background:url(/assets/bg/vignette.webp) center/100% 100% no-repeat}
/* The pseudo-element is position:fixed, so it can never add page scroll (CONTRIBUTING.md: no page scrolling). */

/* Empty states */
.empty-illustration{width:160px;height:120px;color:var(--amber)}
```

- **Icons:** the viewBox changes from the current `0 0 40 40` / stroke 2.2 in `icons.js` to `0 0 24 24` / stroke 1.75. Existing CSS sizes (`.metric-icon` 34px, `.button-icon` 20px, `.assistant-icon` padding 8px) work unchanged. `.metric-top svg{stroke-width:1.8}` overrides the attribute in CSS. Drop that rule, or set it to 1.75, so the set stays consistent. Inner markup can be pasted into the `paths` map in `icons.js` after changing the wrapper viewBox to 24.
- **Launcher:** `umay-glyph.svg` replaces `asclepius`. The launcher has `color:var(--button-ink)`, so the glyph renders dark on amber.
- **Avatar:** `<img class="assistant-avatar" src="/assets/umay/umay-64.webp" srcset="/assets/umay/umay-64.webp 1x, /assets/umay/umay-64@2x.webp 2x" width="44" height="44" alt="">`. Use `umay-256.webp` / `umay.webp` for any larger header use. The WebP background is ~#201f1a, which blends with the `--surface` (#20201c) dialog.
- **Favicons:** `<link rel="icon" href="/assets/brand/favicon.svg" type="image/svg+xml"><link rel="icon" href="/assets/brand/favicon.ico" sizes="any"><link rel="apple-touch-icon" href="/assets/brand/apple-touch-icon.png">`.
