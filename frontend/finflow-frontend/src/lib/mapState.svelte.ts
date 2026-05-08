export const OBIS_LAYERS = [
    'Cephalopoda', 'Cetacea', 'Cheloniidae', 'Clupeidae',
    'Dermochelyidae', 'Elasmobranchii', 'Gadidae', 'Holocephali',
    'Istiophoridae', 'Odobenidae', 'Otariidae', 'Phocidae',
    'Pleuronectiformes', 'Scombridae', 'Sirenia', 'Sphenisciformes', 'Xiphiidae',
] as const;

export const ALL_LAYER_KEYS = [...OBIS_LAYERS, 'gfw_clean'] as const;
export type LayerKey = typeof ALL_LAYER_KEYS[number];

// Visually distinct colors per layer, bright enough on a dark basemap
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

export function toRgb([r, g, b]: [number, number, number]) {
    return `rgb(${r},${g},${b})`;
}

export function opacityForZoom(zoom: number): number {
    if (zoom < 3) return 0.22;
    if (zoom < 5) return 0.38;
    if (zoom < 7) return 0.55;
    return 0.70;
}

export function radiusMinPixelsForZoom(zoom: number): number {
    if (zoom < 3) return 1.5;
    if (zoom < 5) return 2;
    if (zoom < 7) return 2.5;
    return 3;
}

export function zoomLabel(zoom: number): string {
    if (zoom < 3) return 'Global';
    if (zoom < 5) return 'Continental';
    if (zoom < 7) return 'Regional';
    return 'Local';
}
