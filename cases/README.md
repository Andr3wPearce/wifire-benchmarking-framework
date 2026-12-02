# Cases

One YAML file per fire; the file name is the case's name. A case holds the fire's
facts, never choices about how to model it (those are workflows).

| Field | Required | Meaning |
|---|---|---|
| `incident` | yes | the incident name |
| `t0` | yes | simulation clock zero, ISO 8601 UTC; every time in the framework is minutes since t0 |
| `window_h` | no (24) | hours of weather to fetch from t0 |
| `crs` | no (EPSG:5070) | the working CRS; CONUS Albers by default |
| `domain_wgs84` | no | [W, S, E, N]. Without it, the domain is the bounding box of the case's ignition points + `domain_buffer_km` |
| `domain_buffer_km` | no (10) | how far the derived domain extends past the ignition points. Pick it without looking at the reference (one value for all fires is the honest default); the reference block warns if the observed perimeter touches the edge |
| `ignitions.<name>` | no | `lat`, `lon`, `time_utc`, `source`. A workflow picks one by name (`case_ignition`, `which: <name>`); a fire without it is "unavailable" for that workflow |
| `reference` | no | `file` (a local GeoJSON in WGS84; one observation) or `url` (hosted; `sha256` pins the exact version), plus `observed_utc` (when it was observed: the prediction is scored at that time) and `source`. Without it, scores are "unavailable". Observations: only the reference and scoring steps see it; modeling steps get the case without it |
