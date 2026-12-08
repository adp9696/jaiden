"""Team codes, names and venues for NFL (nflverse codes), NBA and MLB (ESPN codes)."""
from __future__ import annotations

import re

# code: (full name, lat, lon, roof)  roof: outdoors | dome | retractable
NFL = {
    "ARI": ("Arizona Cardinals", 33.5276, -112.2626, "retractable"),
    "ATL": ("Atlanta Falcons", 33.7554, -84.4008, "retractable"),
    "BAL": ("Baltimore Ravens", 39.2780, -76.6227, "outdoors"),
    "BUF": ("Buffalo Bills", 42.7738, -78.7870, "outdoors"),
    "CAR": ("Carolina Panthers", 35.2258, -80.8528, "outdoors"),
    "CHI": ("Chicago Bears", 41.8623, -87.6167, "outdoors"),
    "CIN": ("Cincinnati Bengals", 39.0955, -84.5160, "outdoors"),
    "CLE": ("Cleveland Browns", 41.5061, -81.6995, "outdoors"),
    "DAL": ("Dallas Cowboys", 32.7473, -97.0945, "retractable"),
    "DEN": ("Denver Broncos", 39.7439, -105.0201, "outdoors"),
    "DET": ("Detroit Lions", 42.3400, -83.0456, "dome"),
    "GB": ("Green Bay Packers", 44.5013, -88.0622, "outdoors"),
    "HOU": ("Houston Texans", 29.6847, -95.4107, "retractable"),
    "IND": ("Indianapolis Colts", 39.7601, -86.1639, "retractable"),
    "JAX": ("Jacksonville Jaguars", 30.3239, -81.6373, "outdoors"),
    "KC": ("Kansas City Chiefs", 39.0489, -94.4839, "outdoors"),
    "LA": ("Los Angeles Rams", 33.9535, -118.3392, "dome"),
    "LAC": ("Los Angeles Chargers", 33.9535, -118.3392, "dome"),
    "LV": ("Las Vegas Raiders", 36.0909, -115.1833, "dome"),
    "MIA": ("Miami Dolphins", 25.9580, -80.2389, "outdoors"),
    "MIN": ("Minnesota Vikings", 44.9736, -93.2575, "dome"),
    "NE": ("New England Patriots", 42.0909, -71.2643, "outdoors"),
    "NO": ("New Orleans Saints", 29.9511, -90.0812, "dome"),
    "NYG": ("New York Giants", 40.8135, -74.0745, "outdoors"),
    "NYJ": ("New York Jets", 40.8135, -74.0745, "outdoors"),
    "PHI": ("Philadelphia Eagles", 39.9008, -75.1675, "outdoors"),
    "PIT": ("Pittsburgh Steelers", 40.4468, -80.0158, "outdoors"),
    "SEA": ("Seattle Seahawks", 47.5952, -122.3316, "outdoors"),
    "SF": ("San Francisco 49ers", 37.4030, -121.9700, "outdoors"),
    "TB": ("Tampa Bay Buccaneers", 27.9759, -82.5033, "outdoors"),
    "TEN": ("Tennessee Titans", 36.1665, -86.7713, "outdoors"),
    "WAS": ("Washington Commanders", 38.9076, -76.8645, "outdoors"),
}
NFL_LEGACY = {"OAK": "LV", "SD": "LAC", "STL": "LA", "LAR": "LA", "WSH": "WAS", "JAC": "JAX", "LVR": "LV"}

NBA = {
    "ATL": ("Atlanta Hawks", 33.7573, -84.3963, "dome"), "BOS": ("Boston Celtics", 42.3662, -71.0621, "dome"),
    "BKN": ("Brooklyn Nets", 40.6826, -73.9754, "dome"), "CHA": ("Charlotte Hornets", 35.2251, -80.8392, "dome"),
    "CHI": ("Chicago Bulls", 41.8807, -87.6742, "dome"), "CLE": ("Cleveland Cavaliers", 41.4965, -81.6882, "dome"),
    "DAL": ("Dallas Mavericks", 32.7905, -96.8103, "dome"), "DEN": ("Denver Nuggets", 39.7487, -105.0077, "dome"),
    "DET": ("Detroit Pistons", 42.3410, -83.0552, "dome"), "GS": ("Golden State Warriors", 37.7680, -122.3877, "dome"),
    "HOU": ("Houston Rockets", 29.7508, -95.3621, "dome"), "IND": ("Indiana Pacers", 39.7640, -86.1555, "dome"),
    "LAC": ("LA Clippers", 33.9450, -118.3410, "dome"), "LAL": ("Los Angeles Lakers", 34.0430, -118.2673, "dome"),
    "MEM": ("Memphis Grizzlies", 35.1382, -90.0506, "dome"), "MIA": ("Miami Heat", 25.7814, -80.1870, "dome"),
    "MIL": ("Milwaukee Bucks", 43.0451, -87.9172, "dome"), "MIN": ("Minnesota Timberwolves", 44.9795, -93.2761, "dome"),
    "NO": ("New Orleans Pelicans", 29.9490, -90.0821, "dome"), "NY": ("New York Knicks", 40.7505, -73.9934, "dome"),
    "OKC": ("Oklahoma City Thunder", 35.4634, -97.5151, "dome"), "ORL": ("Orlando Magic", 28.5392, -81.3839, "dome"),
    "PHI": ("Philadelphia 76ers", 39.9012, -75.1720, "dome"), "PHX": ("Phoenix Suns", 33.4457, -112.0712, "dome"),
    "POR": ("Portland Trail Blazers", 45.5316, -122.6668, "dome"), "SAC": ("Sacramento Kings", 38.5802, -121.4997, "dome"),
    "SA": ("San Antonio Spurs", 29.4270, -98.4375, "dome"), "TOR": ("Toronto Raptors", 43.6435, -79.3791, "dome"),
    "UTAH": ("Utah Jazz", 40.7683, -111.9011, "dome"), "WSH": ("Washington Wizards", 38.8982, -77.0209, "dome"),
}
NBA_ALIASES = {"GSW": "GS", "NOP": "NO", "NYK": "NY", "SAS": "SA", "UTA": "UTAH", "WAS": "WSH", "BRK": "BKN",
               "PHO": "PHX", "CHO": "CHA", "LA CLIPPERS": "LAC", "LOS ANGELES CLIPPERS": "LAC"}

MLB = {
    "ARI": ("Arizona Diamondbacks", 33.4455, -112.0667, "retractable"), "ATL": ("Atlanta Braves", 33.8907, -84.4677, "outdoors"),
    "BAL": ("Baltimore Orioles", 39.2838, -76.6216, "outdoors"), "BOS": ("Boston Red Sox", 42.3467, -71.0972, "outdoors"),
    "CHC": ("Chicago Cubs", 41.9484, -87.6553, "outdoors"), "CHW": ("Chicago White Sox", 41.8299, -87.6338, "outdoors"),
    "CIN": ("Cincinnati Reds", 39.0974, -84.5066, "outdoors"), "CLE": ("Cleveland Guardians", 41.4962, -81.6852, "outdoors"),
    "COL": ("Colorado Rockies", 39.7559, -104.9942, "outdoors"), "DET": ("Detroit Tigers", 42.3390, -83.0485, "outdoors"),
    "HOU": ("Houston Astros", 29.7573, -95.3555, "retractable"), "KC": ("Kansas City Royals", 39.0517, -94.4803, "outdoors"),
    "LAA": ("Los Angeles Angels", 33.8003, -117.8827, "outdoors"), "LAD": ("Los Angeles Dodgers", 34.0739, -118.2400, "outdoors"),
    "MIA": ("Miami Marlins", 25.7781, -80.2196, "retractable"), "MIL": ("Milwaukee Brewers", 43.0280, -87.9712, "retractable"),
    "MIN": ("Minnesota Twins", 44.9817, -93.2776, "outdoors"), "NYM": ("New York Mets", 40.7571, -73.8458, "outdoors"),
    "NYY": ("New York Yankees", 40.8296, -73.9262, "outdoors"), "ATH": ("Athletics", 38.5804, -121.5137, "outdoors"),
    "PHI": ("Philadelphia Phillies", 39.9061, -75.1665, "outdoors"), "PIT": ("Pittsburgh Pirates", 40.4469, -80.0057, "outdoors"),
    "SD": ("San Diego Padres", 32.7076, -117.1570, "outdoors"), "SF": ("San Francisco Giants", 37.7786, -122.3893, "outdoors"),
    "SEA": ("Seattle Mariners", 47.5914, -122.3325, "retractable"), "STL": ("St. Louis Cardinals", 38.6226, -90.1928, "outdoors"),
    "TB": ("Tampa Bay Rays", 27.7683, -82.6534, "dome"), "TEX": ("Texas Rangers", 32.7473, -97.0847, "retractable"),
    "TOR": ("Toronto Blue Jays", 43.6414, -79.3894, "retractable"), "WSH": ("Washington Nationals", 38.8730, -77.0074, "outdoors"),
}
MLB_ALIASES = {"OAK": "ATH", "CWS": "CHW", "WAS": "WSH", "WSN": "WSH", "SDP": "SD", "SFG": "SF", "TBR": "TB",
               "KCR": "KC", "AZ": "ARI", "OAKLAND ATHLETICS": "ATH", "LAA ANGELS": "LAA"}

NHL = {
    "ANA": ("Anaheim Ducks", 33.8078, -117.8765, "dome"), "BOS": ("Boston Bruins", 42.3662, -71.0621, "dome"),
    "BUF": ("Buffalo Sabres", 42.8750, -78.8764, "dome"), "CAR": ("Carolina Hurricanes", 35.8033, -78.7220, "dome"),
    "CBJ": ("Columbus Blue Jackets", 39.9693, -83.0061, "dome"), "CGY": ("Calgary Flames", 51.0374, -114.0519, "dome"),
    "CHI": ("Chicago Blackhawks", 41.8807, -87.6742, "dome"), "COL": ("Colorado Avalanche", 39.7487, -105.0077, "dome"),
    "DAL": ("Dallas Stars", 32.7905, -96.8103, "dome"), "DET": ("Detroit Red Wings", 42.3411, -83.0553, "dome"),
    "EDM": ("Edmonton Oilers", 53.5469, -113.4979, "dome"), "FLA": ("Florida Panthers", 26.1584, -80.3256, "dome"),
    "LA": ("Los Angeles Kings", 34.0430, -118.2673, "dome"), "MIN": ("Minnesota Wild", 44.9448, -93.1010, "dome"),
    "MTL": ("Montreal Canadiens", 45.4961, -73.5693, "dome"), "NJ": ("New Jersey Devils", 40.7334, -74.1712, "dome"),
    "NSH": ("Nashville Predators", 36.1592, -86.7785, "dome"), "NYI": ("New York Islanders", 40.7123, -73.7270, "dome"),
    "NYR": ("New York Rangers", 40.7505, -73.9934, "dome"), "OTT": ("Ottawa Senators", 45.2969, -75.9272, "dome"),
    "PHI": ("Philadelphia Flyers", 39.9012, -75.1720, "dome"), "PIT": ("Pittsburgh Penguins", 40.4394, -79.9893, "dome"),
    "SEA": ("Seattle Kraken", 47.6221, -122.3540, "dome"), "SJ": ("San Jose Sharks", 37.3327, -121.9012, "dome"),
    "STL": ("St. Louis Blues", 38.6268, -90.2026, "dome"), "TB": ("Tampa Bay Lightning", 27.9427, -82.4519, "dome"),
    "TOR": ("Toronto Maple Leafs", 43.6435, -79.3791, "dome"), "UTAH": ("Utah Mammoth", 40.7683, -111.9011, "dome"),
    "VAN": ("Vancouver Canucks", 49.2778, -123.1089, "dome"), "VGK": ("Vegas Golden Knights", 36.1029, -115.1784, "dome"),
    "WPG": ("Winnipeg Jets", 49.8928, -97.1436, "dome"), "WSH": ("Washington Capitals", 38.8982, -77.0209, "dome"),
}
NHL_ALIASES = {"LAK": "LA", "L.A": "LA", "NJD": "NJ", "SJS": "SJ", "TBL": "TB", "T.B": "TB", "N.J": "NJ", "S.J": "SJ",
               "UTA": "UTAH", "UTAH HOCKEY CLUB": "UTAH", "UTAH MAMMOTH": "UTAH", "MAMMOTH": "UTAH", "VEG": "VGK",
               "WAS": "WSH", "MON": "MTL", "CLB": "CBJ", "CLS": "CBJ", "NAS": "NSH", "WIN": "WPG", "CAL": "CGY",
               "MONTRÉAL CANADIENS": "MTL", "ST LOUIS BLUES": "STL", "ARI": "UTAH", "ARIZONA COYOTES": "UTAH"}

TEAMS = {"nfl": NFL, "nba": NBA, "mlb": MLB, "nhl": NHL}
ALIASES = {"nfl": NFL_LEGACY, "nba": NBA_ALIASES, "mlb": MLB_ALIASES, "nhl": NHL_ALIASES}


def _norm(s: str) -> str:
    return re.sub(r"[^a-z0-9 ]", "", s.lower()).strip()


def resolve(sport: str, name: str | None) -> str | None:
    """Map a code, full name, nickname or city to the canonical team code."""
    if not name:
        return None
    sport = sport.lower()
    table, aliases = TEAMS[sport], ALIASES[sport]
    raw = name.strip()
    up = raw.upper()
    if up in table:
        return up
    if up in aliases:
        return aliases[up]
    n = _norm(raw)
    for code, (full, *_rest) in table.items():
        if _norm(full) == n:
            return code
    # nickname / city match (e.g. "Chiefs", "Kansas City", "Niners")
    if n in ("niners",):
        return "SF" if sport == "nfl" else None
    hits = [code for code, (full, *_r) in table.items()
            if n and (_norm(full).endswith(" " + n) or _norm(full).startswith(n + " ") or n in _norm(full).split())]
    if len(hits) == 1:
        return hits[0]
    hits = [code for code, (full, *_r) in table.items() if n and n in _norm(full)]
    return hits[0] if len(hits) == 1 else None


def full_name(sport: str, code: str) -> str:
    return TEAMS[sport].get(code, (code,))[0]


def venue(sport: str, home_code: str) -> dict | None:
    t = TEAMS[sport].get(home_code)
    if not t:
        return None
    return {"lat": t[1], "lon": t[2], "roof": t[3]}
