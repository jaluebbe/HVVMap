// Optional aerial image layer: LGV Hamburg orthophotos (WMS, leaf-on series).
// Off by default. Used by maplibre_map_hvv_base.js.

const AERIAL_WMS = 'https://geodienste.hamburg.de/wms_dop_zeitreihe_belaubt';
const AERIAL_LAYER = 'dop_zeitreihe_belaubt';
const AERIAL_YEAR = 2024;
const AERIAL_LGV_URL = 'https://www.hamburg.de/politik-und-verwaltung/behoerden/behoerde-fuer-stadtentwicklung-und-wohnen/aemter-und-landesbetrieb/landesbetrieb-geoinformation-und-vermessung';
const AERIAL_ATTRIBUTION = `Luftbild: <a href="${AERIAL_LGV_URL}" target="_blank">LGV Hamburg</a>, `
    + '<a href="https://www.govdata.de/dl-de/by-2-0" target="_blank">dl-de/by-2.0</a>';
// The WMS renders only below 1:5000, so tiles request oversized images;
// transparent outside Hamburg, where the basemap shows through.
const AERIAL_TILES = [
    { px: 1024, minzoom: 15, maxzoom: 16 },
    { px: 512, minzoom: 16, maxzoom: 24 },
];

function aerialTileUrl(px) {
    return `${AERIAL_WMS}?SERVICE=WMS&VERSION=1.3.0&REQUEST=GetMap&LAYERS=${AERIAL_LAYER}`
        + '&STYLES=&CRS=EPSG:3857&BBOX={bbox-epsg-3857}&FORMAT=image/vnd.jpeg-png&TRANSPARENT=TRUE'
        + `&WIDTH=${px}&HEIGHT=${px}&TIME=${AERIAL_YEAR}`;
}

// Above the basemap's roads and rails, below its place names and the live layers.
function aerialInsertBeforeId(map) {
    const layers = map.getStyle().layers;
    let lastTransport = -1;
    layers.forEach((l, i) => {
        if (['transportation', 'transportation_name'].includes(l['source-layer'])) {
            lastTransport = i;
        }
    });
    const next = layers.find((l, i) => i > lastTransport && l.type === 'symbol' && !l.id.startsWith('hvv-'));
    const live = layers.find((l) => l.id.startsWith('hvv-'));
    return (next || live || {}).id;
}

function createHvvAerialLayer(map) {
    const beforeId = aerialInsertBeforeId(map);
    const layerIds = AERIAL_TILES.map(({ px, minzoom, maxzoom }) => {
        const id = `aerial-${px}`;
        map.addSource(id, { type: 'raster', tileSize: 256, tiles: [aerialTileUrl(px)], attribution: AERIAL_ATTRIBUTION });
        map.addLayer({ id, type: 'raster', source: id, minzoom, maxzoom, layout: { visibility: 'none' } }, beforeId);
        return id;
    });
    function setVisible(show) {
        layerIds.forEach((id) => map.setLayoutProperty(id, 'visibility', show ? 'visible' : 'none'));
    }
    return { setVisible };
}
