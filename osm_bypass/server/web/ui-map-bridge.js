// SPDX-License-Identifier: AGPL-3.0-or-later
// ui-map.js is an ES module (it imports MapLibre GL 6, which is published only as modules); this page's own
// scripts are classic and use its names as globals (ResultMap, toGeoJSON, splitFrontMatter, BASEMAPS…), so
// this module puts them there. index.html loads it first and the classic scripts with `defer`, which keeps them
// after it, in order. Bypass Web (browser/) imports ui-map.js directly instead.
import * as uiMap from "./ui-map.js";
Object.assign(globalThis, uiMap);
