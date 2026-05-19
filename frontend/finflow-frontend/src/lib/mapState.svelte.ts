/**
 * Shared layer configuration and zoom-dependent rendering parameters.
 *
 * Centralises all values that drive visual appearance so that +page.svelte
 * stays focused on data flow and deck.gl layer construction.  Every export
 * is a pure function or a constant — no reactive state lives here.
 */

/** All OBIS taxonomic group identifiers, matching the layer= hive-partition
 *  directory names in the obis_structured dataset. */
export const OBIS_LAYERS = [
    'Cephalopoda', 'Cetacea', 'Cheloniidae', 'Clupeidae',
    'Dermochelyidae', 'Elasmobranchii', 'Gadidae', 'Holocephali',
    'Istiophoridae', 'Odobenidae', 'Otariidae', 'Phocidae',
    'Pleuronectiformes', 'Scombridae', 'Sirenia', 'Sphenisciformes', 'Xiphiidae',
] as const;

export const ALL_LAYER_KEYS = [...OBIS_LAYERS, 'gfw_clean'] as const;
export type LayerKey = typeof ALL_LAYER_KEYS[number];

/** Visually distinct RGB colours for each layer, chosen for contrast on the
 *  dark CartoDB basemap. */
export const LAYER_COLORS: Record<LayerKey, [number, number, number]> = {
    Cephalopoda:       [  0, 212, 255],
    Cetacea:           [  0, 230, 118],
    Cheloniidae:       [255, 193,   7],
    Clupeidae:         [204,  80, 255],
    Dermochelyidae:    [255,  82,  82],
    Elasmobranchii:    [ 64, 196, 255],
    Gadidae:           [129, 236, 104],
    Holocephali:       [255, 128, 171],
    Istiophoridae:     [255, 213,  80],
    Odobenidae:        [ 80, 255, 209],
    Otariidae:         [255, 122,  66],
    Phocidae:          [191, 148, 255],
    Pleuronectiformes: [103, 232, 249],
    Scombridae:        [253, 220, 100],
    Sirenia:           [160, 255, 195],
    Sphenisciformes:   [147, 197, 253],
    Xiphiidae:         [253, 186, 116],
    gfw_clean:         [255, 140,   0],
};

/** Common English names for each layer, shown in the sidebar. */
export const LAYER_DISPLAY_NAMES: Record<LayerKey, string> = {
    Cephalopoda:       'Squid & Octopus',
    Cetacea:           'Whales & Dolphins',
    Cheloniidae:       'Sea Turtles',
    Clupeidae:         'Herring & Sardines',
    Dermochelyidae:    'Leatherback Turtles',
    Elasmobranchii:    'Sharks & Rays',
    Gadidae:           'Cod & Haddock',
    Holocephali:       'Chimaeras',
    Istiophoridae:     'Billfish',
    Odobenidae:        'Walruses',
    Otariidae:         'Sea Lions',
    Phocidae:          'Seals',
    Pleuronectiformes: 'Flatfish',
    Scombridae:        'Tuna & Mackerel',
    Sirenia:           'Manatees & Dugongs',
    Sphenisciformes:   'Penguins',
    Xiphiidae:         'Swordfish',
    gfw_clean:         'GFW Vessels',
};

/** Converts an RGB tuple to a CSS rgb() string for inline Svelte styles. */
export function toRgb([r, g, b]: [number, number, number]) {
    return `rgb(${r},${g},${b})`;
}

/**
 * OBIS layer fill opacity, scaled by zoom level.
 *
 * Lower opacity at global zoom prevents individual hex cells from overwhelming
 * the basemap when thousands of them are rendered simultaneously.
 */
export function opacityForZoom(zoom: number): number {
    if (zoom < 3) return 0.22;
    if (zoom < 5) return 0.38;
    if (zoom < 7) return 0.55;
    return 0.70;
}

/** Human-readable zoom level label shown in the scale bar. */
export function zoomLabel(zoom: number): string {
    if (zoom < 3) return 'Global';
    if (zoom < 5) return 'Continental';
    if (zoom < 7) return 'Regional';
    return 'Local';
}

/**
 * H3 resolution for the current zoom level.
 *
 * Resolution is chosen so that a typical viewport at each zoom level contains
 * a few thousand cells — enough for meaningful density patterns without
 * overwhelming the renderer:
 *   res 2 ≈ 86 000 km²/cell  (global overview)
 *   res 3 ≈ 12 000 km²/cell  (continental)
 *   res 4 ≈  1 700 km²/cell  (regional)
 *   res 5 ≈    250 km²/cell  (local, ~9 km edge — matches 0.1° backend granularity)
 *   res 6 ≈     36 km²/cell  (close zoom, ~4 km edge)
 */
export function h3ResForZoom(zoom: number): number {
    if (zoom < 3) return 2;
    if (zoom < 5) return 3;
    if (zoom < 7) return 4;
    if (zoom < 9) return 5;
    return 6;
}

/**
 * H3HexagonLayer coverage (cell fill fraction) for the GFW vessel layer.
 *
 * At global zoom, hexagons fill most of their cell area so fishing intensity
 * reads as a dense heatmap.  At local zoom, coverage shrinks to ~35% so each
 * cell renders as a small hex-dot with visible gaps between neighbours —
 * allowing the eye to trace route corridors through the spacing pattern, the
 * same visual cue that ScatterplotLayer dots provide.
 */
export function gfwCoverageForZoom(zoom: number): number {
    if (zoom < 4) return 0.90;
    if (zoom < 6) return 0.70;
    if (zoom < 8) return 0.50;
    return 0.35;
}
