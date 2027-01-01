// A plain dark basemap for the workout map, read from the operator's own Protomaps (v4 schema)
// PMTiles file: land, water, green areas, roads and buildings, with no labels or icons, so the
// style needs no glyph or sprite files (docs/reference/maps.md). The colours come from the theme's
// tokens (styles/base.css, or its own sheet) and sit just above the page's own surfaces, so the route
// stays the brightest line in every theme, the light one included.

/** @typedef {'page' | 'surface' | 'text' | 'amber' | 'success' | 'bad' | 'sleep-icon'} Token */
/** @type {CanvasRenderingContext2D | null | undefined} */
let painter;
/**
 * A colour in any form a theme may write, as red, green, blue: the browser paints one pixel with it, and
 * grey when it is no colour. MapLibre itself knows neither oklch() nor color-mix(). The two usual hex
 * forms are read as text, so a browser that disturbs canvas readings still shows the project's themes.
 * @param {string} value @returns {number[]}
 */
export function channels(value) {
  if (/^#([\da-f]{3}){1,2}$/i.test(value)) {
    const digits = value.length > 4 ? value.slice(1) : value.slice(1).replace(/./g, '$&$&');
    return [0, 2, 4].map(at => parseInt(digits.slice(at, at + 2), 16));
  }
  painter ??= Object.assign(document.createElement('canvas'), { width: 1, height: 1 }).getContext('2d', { willReadFrequently: true });
  if (!painter || !value) return [128, 128, 128];
  painter.fillStyle = '#808080';
  painter.fillStyle = value; // Ignored when it is no colour.
  painter.clearRect(0, 0, 1, 1); // A see-through colour does not mix with the one before.
  painter.fillRect(0, 0, 1, 1);
  return [...painter.getImageData(0, 0, 1, 1).data.slice(0, 3)];
}
/** @param {Token} name */
const token = name => channels(getComputedStyle(document.documentElement).getPropertyValue(`--${name}`).trim());
/** `share` of `top` over `base`, as a colour MapLibre reads. @param {Token} base @param {Token} [top] @param {number} [share] */
function mix(base, top = base, share = 0) {
  const from = token(base), to = token(top);
  return `rgb(${from.map((value, i) => Math.round(value + (to[i] - value) * share)).join(',')})`;
}
const palette = () => ({
  land: mix('surface'), water: mix('page', 'sleep-icon', .14), green: mix('surface', 'success', .08),
  sand: mix('surface', 'amber', .05), urban: mix('surface', 'text', .02), building: mix('surface', 'text', .06),
  path: mix('surface', 'text', .12), minor: mix('surface', 'text', .15), major: mix('surface', 'text', .25), highway: mix('surface', 'text', .34),
  casing: mix('page'), route: mix('amber'), lap: mix('surface'), start: mix('success'), end: mix('bad'), cursor: mix('text'),
});
/** @typedef {ReturnType<typeof palette>} Palette */
const GREEN = ['park', 'forest', 'wood', 'nature_reserve', 'grass', 'grassland', 'meadow', 'garden', 'golf_course', 'cemetery',
  'playground', 'recreation_ground', 'scrub', 'village_green', 'allotments', 'protected_area', 'national_park'];

/** @param {number} low @param {number} high wide at zoom 18 @returns {import('maplibre-gl').ExpressionSpecification} */
const widths = (low, high) => ['interpolate', ['exponential', 1.6], ['zoom'], 10, low, 18, high];

/**
 * @param {string} id @param {string} kinds the roads' `kind` values @param {string} color @param {[number, number]} width
 * @returns {import('maplibre-gl').LineLayerSpecification}
 */
function roads(id, kinds, color, width) {
  return {
    id, type: 'line', source: 'basemap', 'source-layer': 'roads', minzoom: kinds === 'path' ? 13 : 6,
    filter: ['in', ['get', 'kind'], ['literal', kinds.split(' ')]],
    layout: { 'line-cap': 'round', 'line-join': 'round' },
    paint: { 'line-color': color, 'line-width': widths(...width), ...(kinds === 'path' ? { 'line-dasharray': [2, 1.5] } : {}) },
  };
}

/** @param {Palette} colors @returns {import('maplibre-gl').LayerSpecification[]} */
function baseLayers(colors) {
  const polygons = /** @type {import('maplibre-gl').FilterSpecification} */ (['==', ['geometry-type'], 'Polygon']);
  return [
    { id: 'background', type: 'background', paint: { 'background-color': colors.water } },
    { id: 'earth', type: 'fill', source: 'basemap', 'source-layer': 'earth', paint: { 'fill-color': colors.land } },
    { id: 'landcover', type: 'fill', source: 'basemap', 'source-layer': 'landcover',
      paint: { 'fill-color': ['match', ['get', 'kind'], ['forest', 'grassland', 'scrub'], colors.green, ['barren'], colors.sand, colors.urban] } },
    { id: 'landuse-green', type: 'fill', source: 'basemap', 'source-layer': 'landuse',
      filter: ['in', ['get', 'kind'], ['literal', GREEN]], paint: { 'fill-color': colors.green } },
    { id: 'water', type: 'fill', source: 'basemap', 'source-layer': 'water', filter: polygons, paint: { 'fill-color': colors.water } },
    { id: 'waterway', type: 'line', source: 'basemap', 'source-layer': 'water', filter: ['!=', ['geometry-type'], 'Polygon'],
      paint: { 'line-color': colors.water, 'line-width': widths(0.5, 6) } },
    { id: 'buildings', type: 'fill', source: 'basemap', 'source-layer': 'buildings', minzoom: 14,
      paint: { 'fill-color': colors.building, 'fill-opacity': 0.9 } },
    roads('roads-path', 'path', colors.path, [0.4, 2]),
    roads('roads-minor', 'minor_road other', colors.minor, [0.4, 9]),
    roads('roads-major', 'major_road', colors.major, [0.8, 14]),
    roads('roads-highway', 'highway', colors.highway, [1, 18]),
  ];
}

/** @param {Palette} colors @returns {import('maplibre-gl').LayerSpecification[]} */
function routeLayers(colors) {
  return [
    { id: 'route-casing', type: 'line', source: 'route', layout: { 'line-cap': 'round', 'line-join': 'round' },
      paint: { 'line-color': colors.casing, 'line-width': 7, 'line-opacity': 0.85 } },
    { id: 'route', type: 'line', source: 'route', layout: { 'line-cap': 'round', 'line-join': 'round' },
      paint: { 'line-color': colors.route, 'line-width': 3.5 } },
    { id: 'route-laps', type: 'circle', source: 'marks', filter: ['==', ['get', 'kind'], 'lap'],
      paint: { 'circle-radius': 4, 'circle-color': colors.lap, 'circle-stroke-color': colors.route, 'circle-stroke-width': 2 } },
    { id: 'route-ends', type: 'circle', source: 'marks', filter: ['!=', ['get', 'kind'], 'lap'],
      paint: { 'circle-radius': 6.5, 'circle-color': ['match', ['get', 'kind'], 'start', colors.start, colors.end],
        'circle-stroke-color': colors.casing, 'circle-stroke-width': 2 } },
    { id: 'route-cursor', type: 'circle', source: 'cursor',
      paint: { 'circle-radius': 7, 'circle-color': colors.cursor, 'circle-stroke-color': colors.route, 'circle-stroke-width': 3 } },
  ];
}

/** Every layer in the colours of the theme now on the page. */
export function mapLayers() {
  const colors = palette();
  return [...baseLayers(colors), ...routeLayers(colors)];
}

/**
 * The whole style: the basemap source from PMTiles and three GeoJSON sources the map fills.
 * @param {string} tiles a pmtiles:// URL; its header gives the zoom range and bounds
 * @returns {import('maplibre-gl').StyleSpecification}
 */
export function mapStyle(tiles) {
  const empty = /** @type {import('geojson').FeatureCollection} */ ({ type: 'FeatureCollection', features: [] });
  return {
    version: 8,
    sources: {
      basemap: { type: 'vector', url: tiles },
      route: { type: 'geojson', data: empty },
      marks: { type: 'geojson', data: empty },
      cursor: { type: 'geojson', data: empty },
    },
    layers: mapLayers(),
  };
}
