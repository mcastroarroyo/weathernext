#!/usr/bin/env bash
# INAMHI open GeoServer: hydrographic basins (34 polygons) simplified for the web -> web/cuencas_inamhi.topo.json
set -euo pipefail
cd "$(dirname "$0")"; mkdir -p inamhi web
curl -sf -m 300 -o inamhi/cuencas_inamhi.geojson \
  'https://geoservicios.inamhi.gob.ec/geoserver/ows?service=WFS&version=2.0.0&request=GetFeature&typeNames=geonode:cuencas_inamhi&outputFormat=application/json&srsName=EPSG:4326'
npx -y mapshaper@0.6 inamhi/cuencas_inamhi.geojson -filter-fields name_1 -rename-fields nombre=name_1 -simplify 2% keep-shapes \
  -o format=topojson web/cuencas_inamhi.topo.json quantization=1e5
ls -la web/cuencas_inamhi.topo.json
