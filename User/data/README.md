# Home-city atlas

`home_city_atlas.json.gz` contains region and city names, representative coordinates and simplified boundaries for the private “My city” picker. It contains public geographic data.

- Overseas regions and province labels come from [Natural Earth, 1:10m Admin 1 – States and Provinces](https://www.naturalearthdata.com/downloads/10m-cultural-vectors/10m-admin-1-states-provinces/), public domain. Where the layer contains lower-level subdivisions, the supported subdivisions are grouped into their first-level regions.
- Mainland city names, aliases and representative points come from the [GeoNames China export](https://download.geonames.org/export/dump/), [CC BY 4.0](https://www.geonames.org/export/).
- Mainland city polygons were aggregated from the [geoBoundaries CHN ADM2 snapshot](https://www.geoboundaries.org/api/current/gbOpen/CHN/ADM2/), matched to GeoNames names and their administrative codes. This source is attributed to the National Administration of Surveying, Mapping and Geoinformation of China and Revolutionary GIS and distributed under PDDL v1.0. Shapes are simplified for lookup. Unmatched coordinates leave manual selection available.

Rows are keyed by a stable region identifier. Each row holds the country code, country name, region and city names in English and Chinese, a representative latitude and longitude, normalized search aliases and polygons. Polygons hold a bounding box and flat rings in units of 0.0001 degree.

Live conditions are modeled data from [Open-Meteo](https://open-meteo.com/en/docs). Use the `CITY_WEATHER_FORECAST_URL` and `CITY_WEATHER_FORECAST_KEY` Django settings to configure a dedicated forecast endpoint. The local preview can use the public non-commercial endpoint.
