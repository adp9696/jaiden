"""The sportsbooks Jaiden can see, with the names and colours the UI shows, and one place that turns whatever a
user (or the chat agent) types into the Odds API key. Pure data: no imports from the rest of the app."""
from __future__ import annotations

# key (Odds API bookmaker key), display name, brand colour, initials, picks are made here
BOOKS: list[dict[str, object]] = [
    {"key": "draftkings", "name": "DraftKings", "color": "#53d337", "ink": "#0b2a05", "initials": "DK", "pick": True},
    {"key": "fanduel", "name": "FanDuel", "color": "#1493ff", "ink": "#ffffff", "initials": "FD", "pick": True},
    {"key": "betmgm", "name": "BetMGM", "color": "#b8975a", "ink": "#ffffff", "initials": "MGM", "pick": True},
    {"key": "williamhill_us", "name": "Caesars", "color": "#1c3a2c", "ink": "#e8d9a8", "initials": "CZR", "pick": True},
    {"key": "espnbet", "name": "ESPN Bet", "color": "#d6001c", "ink": "#ffffff", "initials": "ESPN", "pick": True},
    {"key": "betrivers", "name": "BetRivers", "color": "#1b4f9c", "ink": "#ffffff", "initials": "BR", "pick": True},
    {"key": "fanatics", "name": "Fanatics", "color": "#1a1a1a", "ink": "#ffffff", "initials": "FAN", "pick": True},
    {"key": "hardrockbet", "name": "Hard Rock Bet", "color": "#4a1d96", "ink": "#ffd54a", "initials": "HR", "pick": True},
    {"key": "ballybet", "name": "Bally Bet", "color": "#c8102e", "ink": "#ffffff", "initials": "BB", "pick": False},
    {"key": "betparx", "name": "betPARX", "color": "#00a859", "ink": "#ffffff", "initials": "PX", "pick": False},
    {"key": "fliff", "name": "Fliff", "color": "#6c3df4", "ink": "#ffffff", "initials": "FL", "pick": False},
    {"key": "bovada", "name": "Bovada", "color": "#cc0000", "ink": "#ffffff", "initials": "BV", "pick": False},
    {"key": "betonlineag", "name": "BetOnline", "color": "#e8501a", "ink": "#ffffff", "initials": "BO", "pick": False},
    {"key": "lowvig", "name": "LowVig", "color": "#0f766e", "ink": "#ffffff", "initials": "LV", "pick": False},
    {"key": "mybookieag", "name": "MyBookie", "color": "#f59e0b", "ink": "#1f1300", "initials": "MB", "pick": False},
    {"key": "betus", "name": "BetUS", "color": "#1e3a8a", "ink": "#ffffff", "initials": "BUS", "pick": False},
    {"key": "circasports", "name": "Circa Sports", "color": "#111827", "ink": "#f5c518", "initials": "CIR", "pick": False},
    {"key": "pinnacle", "name": "Pinnacle", "color": "#e8731a", "ink": "#ffffff", "initials": "PIN", "pick": False},
    {"key": "prizepicks", "name": "PrizePicks", "color": "#7c3aed", "ink": "#ffffff", "initials": "PP", "pick": False},
    {"key": "underdog", "name": "Underdog", "color": "#f5d400", "ink": "#1a1a1a", "initials": "UD", "pick": False},
]
KEYS = [b["key"] for b in BOOKS]

ALIASES = {"caesars": "williamhill_us", "williamhill": "williamhill_us", "william hill": "williamhill_us",
           "espn": "espnbet", "espn bet": "espnbet", "thescore": "espnbet", "thescore bet": "espnbet",
           "hard rock": "hardrockbet", "hardrock": "hardrockbet", "hard rock bet": "hardrockbet",
           "mgm": "betmgm", "bet mgm": "betmgm", "dk": "draftkings", "draft kings": "draftkings", "fd": "fanduel",
           "fan duel": "fanduel", "bally": "ballybet", "bally bet": "ballybet", "parx": "betparx",
           "betonline": "betonlineag", "bet online": "betonlineag", "mybookie": "mybookieag", "my bookie": "mybookieag",
           "circa": "circasports", "circa sports": "circasports", "bet rivers": "betrivers", "underdog fantasy": "underdog",
           "prize picks": "prizepicks", "low vig": "lowvig", "bet us": "betus"}


def normalize(name: str) -> str | None:
    """A user's spelling -> the bookmaker key, or None when it isn't a book Jaiden knows."""
    n = " ".join((name or "").strip().lower().split())
    n = ALIASES.get(n, n)
    n = ALIASES.get(n.replace(" ", ""), n.replace(" ", ""))
    return n if n in KEYS else None


def normalize_list(names: list[str]) -> list[str]:
    out: list[str] = []
    for n in names or []:
        k = normalize(str(n))
        if k and k not in out:
            out.append(k)
    return out
