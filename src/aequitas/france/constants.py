"""France geography, NAP evening window, official download URLs (only URLs we hit)."""

from __future__ import annotations

IRIS_TABLE_FILE = "iris_table.parquet"
IRIS_POLYGONS_FILE = "fr1_iris_polygons_2154.parquet"

# NAP catalog — format=gtfs is filtered client-side (API ignores ?format=).
NAP_DATASETS_URL = "https://transport.data.gouv.fr/api/datasets"

# IGN CONTOURS-IRIS, pinned to the edition of 1 January 2025. INSEE publishes RP 2023 on
# the IRIS geography of 1 January 2025, so this edition has exactly the census IRIS and
# undivided communes (48,512 metropolitan units). The unversioned WFS layer
# STATISTICALUNITS.IRIS:contours_iris serves the newest edition (2026: 48,522 units) and
# must not be used: 16 of its IRIS in 01194, 34172, 34270 and 44015 have no RP 2023 row.
IGN_IRIS_PRODUCT = "CONTOURS-IRIS 3.0 GPKG LAMB93 FXX"
IGN_IRIS_EDITION = "2025-01-01"
IGN_IRIS_ARCHIVE_URL = (
    "https://data.geopf.fr/telechargement/download/CONTOURS-IRIS/"
    "CONTOURS-IRIS_3-0__GPKG_LAMB93_FXX_2025-01-01/"
    "CONTOURS-IRIS_3-0__GPKG_LAMB93_FXX_2025-01-01.7z"
)
IGN_IRIS_ARCHIVE_FILE = "fr1_iris_contours_2025.7z"
IGN_IRIS_ARCHIVE_BYTES = 42_288_062
IGN_IRIS_ARCHIVE_SHA256 = "6d0dc95116e4bf53a30cffa380b40c1fe268a2bf653818bb277d4b819d43c06d"
IGN_IRIS_GPKG_MEMBER = (
    "CONTOURS-IRIS_3-0__GPKG_LAMB93_FXX_2025-01-01/CONTOURS-IRIS/"
    "1_DONNEES_LIVRAISON_2025-06-00117/CONTOURS-IRIS_3-0_GPKG_LAMB93_FXX-ED2025-01-01/iris.gpkg"
)
IGN_IRIS_GPKG_LAYER = "contours_iris"
IGN_IRIS_FEATURES = 48_512
IGN_IRIS_COLUMNS = ("code_iris", "code_insee", "nom_commune", "nom_iris", "type_iris")
# Sidecar receipt that binds the polygon parquet bytes to the pinned archive.
IRIS_POLYGONS_RECEIPT = "fr1_iris_polygons_2154.parquet.source.json"

# F-EDI 2021 IRIS — data.gouv resource id (redirect). Geography IRIS 01.01.2023.
FEDI_DATASET_SLUG = (
    "indice-de-defavorisation-sociale-edi-european-deprivation-index-"
    "pour-la-france-metropolitaine-version-2021"
)
FEDI_IRIS_RESOURCE = (
    "https://www.data.gouv.fr/api/1/datasets/r/8c8b3425-b6bf-40d5-8e02-559d40d687a6"
)
FEDI_COMMUNE_RESOURCE = (
    "https://www.data.gouv.fr/api/1/datasets/r/e507b4c1-da47-40f6-a006-ed1048d55cc5"
)

# Official source releases consumed by the France pack.
INSEE_IRIS_POP_ZIP = (
    "https://api.insee.fr/melodi/file/DS_RP_POPULATION_PRINC_IRIS/"
    "DS_RP_POPULATION_PRINC_IRIS_2023_CSV_FR"
)
INSEE_DENSITY_PAGE = "https://www.insee.fr/fr/information/8391822"
# The legacy downloader caches the 2024 file under a vintage-specific name.
INSEE_DENSITY_XLSX = (
    "https://www.insee.fr/fr/statistiques/fichier/6439600/grille_densite_7_niveaux_2024.xlsx"
)
FILOSOFI_IRIS_CANDIDATES = (
    "https://www.insee.fr/fr/statistiques/fichier/8229323/BASE_TD_FILO_IRIS_2021_DISP_CSV.zip",
)
INSEE_BPE_PAGE = "https://www.insee.fr/fr/statistiques/8217525"
DREES_APL_PAGE = (
    "https://data.drees.solidarites-sante.gouv.fr/explore/dataset/"
    "accessibilite-potentielle-localisee-apl-aux-professionnels-de-sante/"
)
SSMSI_CRIME_PAGE = (
    "https://www.data.gouv.fr/datasets/bases-statistiques-communale-departementale-et-regionale-"
    "de-la-delinquance-enregistree-par-la-police-et-la-gendarmerie-nationales"
)
EEA_PM25_PAGE = (
    "https://www.eea.europa.eu/en/datahub/datahubitem-view/c816f363-a892-4f62-86d1-0460437bc023"
)
GEOFABRIK_FRANCE_PBF = "https://download.geofabrik.de/europe/france-latest.osm.pbf"

# COG release used by build_iris_geography in the production pack.
COG_GEOGRAPHY_YEAR = 2025

# 13 metropolitan régions. Slugs match france-geojson `nom` folded.
FR_REGIONS: list[tuple[str, str, str]] = [
    ("auvergne-rhone-alpes", "Auvergne-Rhône-Alpes", "84"),
    ("bourgogne-franche-comte", "Bourgogne-Franche-Comté", "27"),
    ("bretagne", "Bretagne", "53"),
    ("centre-val-de-loire", "Centre-Val de Loire", "24"),
    ("corse", "Corse", "94"),
    ("grand-est", "Grand Est", "44"),
    ("hauts-de-france", "Hauts-de-France", "32"),
    ("ile-de-france", "Île-de-France", "11"),
    ("normandie", "Normandie", "28"),
    ("nouvelle-aquitaine", "Nouvelle-Aquitaine", "75"),
    ("occitanie", "Occitanie", "76"),
    ("pays-de-la-loire", "Pays de la Loire", "52"),
    ("provence-alpes-cote-dazur", "Provence-Alpes-Côte d'Azur", "93"),
]

REGION_NAME_BY_SLUG: dict[str, str] = {s: n for s, n, _ in FR_REGIONS}
REGION_SLUG_BY_CODE: dict[str, str] = {c: s for s, _n, c in FR_REGIONS}
REGION_SLUG_BY_NAME: dict[str, str] = {n.lower(): s for s, n, _c in FR_REGIONS}
FR_MODES = ("bus", "all")

# Mainland + Corsica WGS84. DOM out.
FR_BBOX = (-5.20, 41.30, 9.70, 51.20)  # west, south, east, north

EVENING_START_MIN = 19 * 60
FR_EVENING_NOTE = (
    "Evening on the France pack is departures at or after 19:00 on a NAP weekday "
    "calendar date. NAP feeds do not share one evening product."
)

# INSEE grille de densité 7 niveaux.
# 1–4 = centres + ceintures urbaines; 5–7 = bourgs ruraux + rural dispersé.
URBAN_DENSITY_MAX = 4
DENSITY_NOTE = (
    "Urban/rural is official INSEE grille communale de densité 7 niveaux (2025): "
    "levels 1–4 urban (grands/centres/petites villes/ceintures), 5–7 rural "
    "(bourgs + habitat dispersé). Joined commune → IRIS."
)

BUS_ROUTE_TYPES = frozenset({3, 11, *range(700, 800)})
ALL_PT_ROUTE_TYPES = frozenset(
    {
        0,
        1,
        2,
        3,
        4,
        5,
        6,
        7,
        11,
        12,
        *range(100, 200),
        *range(200, 300),
        *range(400, 500),
        *range(700, 800),
        *range(900, 1000),
    }
)

# Carpool (covoiturage) lines published as GTFS routes (FR-07b).
# Evidence: docs/plan/research/20261210-fr-carpool.md.
# GTFS has no carpool route_type: publishers use 3 (bus) or a private code (1550). A route is
# carpool when its route_desc says "ligne de covoiturage" or its agency_name names covoiturage.
# Stop and route names are not evidence: "Agen - Carpooling Stop" is a BlaBlaCar Bus coach stop.
# The read overlay gives these routes CARPOOL_ROUTE_TYPE, a project code outside every France
# mode set, so they leave bus and all-mode trips, stops and routes like any excluded type.
CARPOOL_ROUTE_TYPE = -1
CARPOOL_ROUTE_DESC_PATTERN = r"\blignes? de covoiturage\b"
CARPOOL_AGENCY_PATTERN = r"\bcovoit"
CARPOOL_REASON = (
    "carpool_line_not_public_transport: drivers are private car users matched on demand, "
    "so published departures are not scheduled vehicle trips"
)

LAMBERT93 = "EPSG:2154"

# Mainland départements 01–95 (Corsica 2A/2B). 20 unused (became 2A/2B).
MAINLAND_DEPS = (
    [f"{i:02d}" for i in range(1, 20)] + ["2A", "2B"] + [f"{i:02d}" for i in range(21, 96)]
)


def in_fr_bbox(lat: float, lon: float) -> bool:
    west, south, east, north = FR_BBOX
    return south <= lat <= north and west <= lon <= east


def slug_region(name: str) -> str:
    if name is None or (isinstance(name, float) and name != name):
        return "unknown"
    key = str(name).strip().lower()
    key = (
        key.replace("île", "ile")
        .replace("î", "i")
        .replace("ô", "o")
        .replace("é", "e")
        .replace("è", "e")
        .replace("ê", "e")
        .replace("à", "a")
        .replace("ç", "c")
        .replace("'", "")
        .replace("’", "")
    )
    aliases = {
        "ile-de-france": "ile-de-france",
        "ile de france": "ile-de-france",
        "provence-alpes-cote dazur": "provence-alpes-cote-dazur",
        "provence-alpes-cote-d-azur": "provence-alpes-cote-dazur",
        "paca": "provence-alpes-cote-dazur",
        "auvergne rhone alpes": "auvergne-rhone-alpes",
        "bourgogne franche comte": "bourgogne-franche-comte",
        "centre val de loire": "centre-val-de-loire",
        "hauts de france": "hauts-de-france",
        "nouvelle aquitaine": "nouvelle-aquitaine",
        "pays de la loire": "pays-de-la-loire",
        "grand est": "grand-est",
    }
    folded = key.replace(" ", "-")
    if folded in REGION_NAME_BY_SLUG:
        return folded
    if key in REGION_SLUG_BY_NAME:
        return REGION_SLUG_BY_NAME[key]
    return aliases.get(folded, folded)


def region_from_insee_reg(code: object) -> str:
    s = str(code or "").strip()
    if s.endswith(".0"):
        s = s[:-2]
    if len(s) == 1:
        s = s.zfill(2)
    return REGION_SLUG_BY_CODE.get(s, slug_region(s))


def iris_text(raw: object) -> str:
    s = str(raw or "").strip()
    if s.endswith(".0"):
        s = s[:-2]
    digits = "".join(ch for ch in s if ch.isdigit() or ch in "AB")
    if len(digits) >= 9:
        return digits[:9]
    if digits.isdigit():
        return digits.zfill(9)
    return s.zfill(9) if s else ""
