"""ESPN-Abruf (Baustein 1): Rohdaten der BWG Fantasy Liga je Woche als JSON ablegen.

Nutzt nur die öffentlichen Lese-Endpoints von ESPN und speichert jede Antwort
byte-genau unter data/raw/<saison>/wNN/<view>.json, das Transaktions-Archiv
unter data/raw/<saison>/transactions/. Ausnahmen (Auszüge statt Rohantwort):
kona_league_communication ohne Chat-Themen, wNN/mTeam.json ohne Absichten und Einstellungen der Manager (team_extract),
wNN/ros.json (Projektionen der Restwochen), pool/latest.json (Pool-Auszug),
basis/positionen_<vorjahr>.json (Punktsummen je NFL-Team, Position und Woche des Vorjahrs).

Ablage je Saison (--due):
    wNN/  mSettings, mTeam, mMatchupScore, mRoster        Kern: bestimmen, ob die Woche final ist
    wNN/  kona_player_info, ros.json, mStandings           Stand beim Abschluss der Woche (Spielerpool, ROS, ESPN-Simulation)
    wNN/  statkorrektur.json                               Stat-Korrekturen nach dem Dienstag (Auszug, nur bei Abweichung;
                                                           die Wochendateien bleiben byte-genau, siehe update_statkorrekturen)
    nfl/proTeamSchedules_wl.json                           NFL-Spielplan mit Byes, wird aktualisiert
    draft/mDraftDetail.json                                Draft und Keeper, einmalig
    basis/kona_dst_<vorjahr>.json, proTeamSchedules_wl_<vorjahr>.json   D/ST-Grundlage des Vorjahrs, einmalig
    basis/positionen_<vorjahr>.json                        Positions-Grundlage des Vorjahrs (QB, RB, WR, TE, K), einmalig;
                                                           beide Vorjahres-Auszüge neu, sobald sie nicht mehr zum
                                                           Liga-Scoring laut ESPN passen (check_prior_scoring)
    fantasypros/sitemap.json                               FantasyPros-Adressen je Position (scripts/fantasypros.py), wird aktualisiert
    nflverse/players.json                                  Geburtsdatum, Rookie-Saison und Draft je Pool-Spieler (scripts/nflverse.py), wird aktualisiert
Tageslauf (--transactions --pool --wetter --marktwert, Action stündlich von etwa 05:00 Uhr bis Mitternacht deutscher Zeit):
    transactions/                                          Transaktions-Archiv (mTransactions2 je Periode, Aktivitäten)
    pool/latest.json                                       Pool-Auszug: Status, Besitz, Verletzung, Waiver-Frist, Projektion;
                                                           dazu die Waiver-Reihenfolge der Teams (mTeam.waiverRank) sowie
                                                           IR-Slots und per Trade gekommene Spieler (mRoster)
    wetter/prognose/wNN_<UTC>.json, wetter/ist_<saison>.json   Wetter je Spiel (scripts/wetter.py, Open-Meteo)
    fantasycalc/latest.json                                Marktwerte je Pool-Spieler (scripts/fantasycalc.py), höchstens
                                                           ein Abruf je UTC-Tag
    news/<UTC>.json                                        News je Spieler (scripts/news.py, --news, vorbereitet, aus)

Aufrufe:
    python scripts/espn_fetch.py --weeks 1 2 3            # Kern-Views abrufen, Vorhandenes bleibt stehen
    python scripts/espn_fetch.py --weeks 3 --force        # vorhandene Dateien überschreiben
    python scripts/espn_fetch.py --due                    # alles Fällige samt Stat-Korrekturen (Action dienstags), siehe cmd_due
    python scripts/espn_fetch.py --transactions --pool --wetter --marktwert   # Tageslauf (Action stündlich), siehe cmd_daily
    python scripts/espn_fetch.py --transactions           # nur das Transaktions-Archiv fortschreiben
    python scripts/espn_fetch.py --summary                # Matchups aller lokalen Wochen ausgeben
    python scripts/espn_fetch.py --summary --weeks 1 2    # nur bestimmte Wochen
"""

import argparse
import json
import os
import sys
from datetime import date, datetime, timezone
from decimal import ROUND_HALF_UP, Decimal
from pathlib import Path

import requests

LEAGUE_ID = 1166555857
DEFAULT_SEASON = 2026
SEASON_URL = "https://lm-api-reads.fantasy.espn.com/apis/v3/games/ffl/seasons/{season}"
BASE_URL = SEASON_URL + "/segments/0/leagues/{league}"
LEAGUE_DEFAULTS_URL = SEASON_URL + "/segments/0/leaguedefaults/3"  # ligaunabhängig, Wochen-Ist älterer Saisons mit Rohstats
# Kern-Views je Woche → Schlüssel, der in einer brauchbaren Antwort vorhanden und nicht leer sein muss.
# Nur sie entscheiden, ob eine Woche final ist; weitere Dateien je Woche kommen dazu, ohne das zu ändern.
VIEWS = {
    "mSettings": "settings",
    "mTeam": "teams",
    "mMatchupScore": "schedule",
    "mRoster": "teams",
}
KEYS = dict(VIEWS, mStandings="teams")
TX_VIEW, COMM_VIEW = "mTransactions2", "kona_league_communication"
KONA_VIEW = "kona_player_info"
TEAM_VIEW = "mTeam"        # Wochenabruf: Auszug je Woche (team_extract); Tageslauf: nur waiverRank je Team
ROSTER_VIEW = "mRoster"    # Tageslauf: nur wer im IR-Slot steht (lineupSlotId 21) und wer per Trade kam
# Wochenabruf: wNN/mTeam.json ist ein Auszug (team_extract). Positivlisten für die oberste Ebene, je Team (nur diese
# Ligafelder) und je Manager (nur Name, Anzeigename, ID); was unter einem behaltenen Feld liegt, bleibt wie geliefert.
# Die *_DROP-Felder sind bekannt und fallen still weg; jedes andere Feld fällt auch weg, wird aber am Lauf gemeldet
# (dann hier einordnen: *_KEEP nur für Ligadaten, sonst *_DROP).
TOP_KEEP = frozenset({"draftDetail", "gameId", "id", "members", "scoringPeriodId", "seasonId", "segmentId", "status",
                      "teams"})
TEAM_KEEP = frozenset({
    "abbrev", "currentProjectedRank", "divisionId", "draftDayProjectedRank", "eliminated", "eliminationMatchupPeriod",
    "id", "isActive", "isTransactionLocked", "logo", "logoType", "name", "owners", "playoffSeed", "points",
    "pointsAdjusted", "pointsDelta", "primaryOwner", "rankCalculatedFinal", "rankFinal", "record",
    "transactionCounter", "valuesByStat", "waiverRank"})
TEAM_DROP = frozenset({"tradeBlock", "draftStrategy"})   # Absichten der Manager (Trade-Block, Keeper-Vormerkungen)
MEMBER_KEEP = frozenset({"displayName", "firstName", "id", "lastName"})
MEMBER_DROP = frozenset({"notificationSettings"})        # persönliche Benachrichtigungs-Einstellungen
SLOT_IR_ID = 21
ACQUIRED_BY_TRADE = "TRADE"  # acquisitionType eines Kadereintrags (sonst DRAFT, ADD)
KONA_FILE, ROS_FILE, STANDINGS_FILE = f"{KONA_VIEW}.json", "ros.json", "mStandings.json"
POOL_FILE = "latest.json"   # Pool-Auszug des Tageslaufs unter pool/ (je Lauf überschrieben, Historie in Git)
MIN_POOL = 300              # ein vollständiger Spielerpool hat rund 1050 aktive Spieler
DST_POSITION, NFL_TEAMS, NFL_GAMES = 16, 32, 17
OFFENSE_POSITIONS = {1: "QB", 2: "RB", 3: "WR", 4: "TE", 5: "K"}  # defaultPositionId → Kürzel (Positions-Grundlage)
POSITION_SLOTS = {1: "0", 2: "2", 3: "4", 4: "6", 5: "17", 16: "16"}  # defaultPositionId → Lineup-Slot für pointsOverrides
# Expertenränge (Beschluss Stephan 09.10.2026): ESPN-Experten veröffentlichen je Woche PPR-Ranglisten je Position, slotId =
# Lineup-Slot der Position wie in POSITION_SLOTS; rankSourceId 0 ist ESPNs Durchschnitt (averageRank), kein Experte
RANK_TYPE, RANK_AVERAGE_SOURCE = "PPR", 0
STAT_ACTUAL, STAT_PROJECTION, SPLIT_WEEK, STAT_PLAYED = 0, 1, 1, "210"  # statSourceId, statSplitTypeId, „hat gespielt“
MAX_WEEK = 17  # W1–14 Regular Season, W15–17 Playoffs
# Stat-Korrekturen finaler Wochen (Beschluss Stephan 06.10.2026, update_statkorrekturen): Auszug je Woche neben den
# unveränderten Wochendateien. Je korrigiertem Spieler steht der Ist-Eintrag von heute in der Datei, nur mit den
# Feldern aus IST_KEEP (am 06.10.2026 so geliefert, nur Zahlen und IDs); appliedStats (nur in mRoster, Punkte je Stat)
# fällt still weg, jedes andere Feld fällt auch weg, wird aber am Lauf gemeldet (dann hier einordnen).
STATKORREKTUR_FILE = "statkorrektur.json"   # nicht „korrektur“: nflverse.KORREKTUR ist etwas anderes
IST_KEEP = frozenset({"appliedTotal", "externalId", "id", "proTeamId", "scoringPeriodId", "seasonId", "statSourceId",
                      "statSplitTypeId", "stats"})
IST_DROP = frozenset({"appliedStats"})
KORREKTUR_RUHE = 3  # Kalenderwochen nach W17, in denen der Wochenabruf noch Korrekturen prüft; danach ruht er
SLOT_BENCH = 20     # Lineup-Slot Bank (Starter = weder Bank noch IR)
WEEK1_START = {2026: date(2026, 9, 8)}  # Dienstag, an dem NFL-Woche 1 beginnt; jede Woche läuft Di–Mo
TIMEOUT = 30  # Sekunden je Anfrage

REPO_DIR = Path(__file__).resolve().parent.parent
RAW_DIR = REPO_DIR / "data" / "raw"


class FetchError(Exception):
    """Abruf, Prüfung oder Lesen einer ESPN-Antwort ist fehlgeschlagen."""


def week_dir(season: int, week: int) -> Path:
    return RAW_DIR / str(season) / f"w{week:02d}"


def tx_dir(season: int) -> Path:
    return RAW_DIR / str(season) / "transactions"


def pool_dir(season: int) -> Path:
    return RAW_DIR / str(season) / "pool"


def season_files(season: int) -> dict[str, Path]:
    """Dateien je Saison, die nicht an einer Woche hängen."""
    base = RAW_DIR / str(season)
    return {"schedule": base / "nfl" / "proTeamSchedules_wl.json",
            "draft": base / "draft" / "mDraftDetail.json",
            "prior_schedule": base / "basis" / f"proTeamSchedules_wl_{season - 1}.json",
            "prior_dst": base / "basis" / f"kona_dst_{season - 1}.json",
            "prior_positions": base / "basis" / f"positionen_{season - 1}.json"}


def league_url(season: int) -> str:
    return BASE_URL.format(season=season, league=LEAGUE_ID)


def rel(path: Path) -> str:
    """Pfad relativ zum Repo, für lesbare Meldungen."""
    return path.relative_to(REPO_DIR).as_posix()


def to_points(value) -> Decimal:
    """ESPN-Punkte auf zwei Stellen, round half up.

    Über str(), damit Binär-Artefakte wie 479.58000000000004 nicht mitgerundet werden.
    """
    return Decimal(str(value)).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)


# ---------------------------------------------------------------- Abruf

def get_json(session: requests.Session, url: str, params: dict, headers: dict | None = None) -> tuple[bytes, dict]:
    """Eine GET-Anfrage mit Prüfung auf HTTP-Status, leere Antwort und JSON-Objekt; gibt Rohbytes und Daten zurück."""
    try:
        resp = session.get(url, params=params, headers=headers, timeout=TIMEOUT)
    except requests.RequestException as exc:
        raise FetchError(f"Netzwerkfehler: {exc}") from exc
    if resp.status_code != 200:
        raise FetchError(f"HTTP {resp.status_code}: {resp.text[:200]!r}")
    if not resp.content.strip():
        raise FetchError("leere Antwort")
    try:
        data = json.loads(resp.content)
    except ValueError as exc:
        raise FetchError(f"kein gültiges JSON: {exc}") from exc
    if not isinstance(data, dict):
        raise FetchError("Antwort ist kein JSON-Objekt")
    return resp.content, data


def check_echo(data: dict, season: int, period: int) -> None:
    """Die Antwort muss Liga, Saison und angefragte Periode zurückmelden."""
    echo = (data.get("id"), data.get("seasonId"), data.get("scoringPeriodId"))
    if echo != (LEAGUE_ID, season, period):
        raise FetchError(f"Antwort passt nicht (Liga, Saison, Woche) = {echo}, erwartet {(LEAGUE_ID, season, period)}")


def fetch_view(session: requests.Session, season: int, week: int, view: str) -> bytes:
    """Holt einen Liga-View für eine Woche, prüft die Antwort und gibt die Rohbytes zurück."""
    content, data = get_json(session, league_url(season), {"view": view, "scoringPeriodId": week})
    key = KEYS[view]
    if not data.get(key):
        raise FetchError(f"Antwort ohne Inhalt in '{key}'")
    check_echo(data, season, week)
    return content


def team_extract(data: dict) -> tuple[bytes, list[str]]:
    """mTeam ohne Absichten und Einstellungen der Manager: oberste Ebene nur TOP_KEEP, je Team nur TEAM_KEEP,
    je Manager nur MEMBER_KEEP.

    Entscheidung Stephan 01.10.2026: tradeBlock (Trade-Block-Status je Spieler), draftStrategy (Keeper-Vormerkungen)
    und notificationSettings gehören nicht ins öffentliche Repo. Positivliste statt Streichliste, damit ein Feld, das
    ESPN später auf einer dieser drei Ebenen ergänzt, nicht ungesehen mitkommt; die Namen solcher unbekannten Felder
    kommen als Liste zurück (Warnung am Lauf, nur der Feldname). Tiefer wird nicht gefiltert: Was unter einem
    behaltenen Feld liegt (record, valuesByStat, status …), bleibt wie geliefert. Diese Datei ist deshalb – wie
    kona_league_communication – nicht byte-genau, sondern kompakt neu geschrieben; Reihenfolge der Schlüssel und
    alle übrigen Werte bleiben die von ESPN.
    """
    teams, members = data.get("teams"), data.get("members", [])
    if not isinstance(teams, list) or not all(isinstance(t, dict) for t in teams):
        raise FetchError(f"{TEAM_VIEW} ohne Liste 'teams'")
    if not isinstance(members, list) or not all(isinstance(m, dict) for m in members):
        raise FetchError(f"{TEAM_VIEW} ohne Liste 'members'")
    unknown = ({k for k in data if k not in TOP_KEEP}
               | {f"teams.{k}" for t in teams for k in t if k not in TEAM_KEEP | TEAM_DROP}
               | {f"members.{k}" for m in members for k in m if k not in MEMBER_KEEP | MEMBER_DROP})
    out = {k: v for k, v in data.items() if k in TOP_KEEP}
    out["teams"] = [{k: v for k, v in t.items() if k in TEAM_KEEP} for t in teams]
    if "members" in data:
        out["members"] = [{k: v for k, v in m.items() if k in MEMBER_KEEP} for m in members]
    try:
        return json.dumps(out, ensure_ascii=False, separators=(",", ":")).encode("utf-8"), sorted(unknown)
    except UnicodeError as exc:  # z. B. ein einzelnes Surrogat in einem Namen
        raise FetchError(f"{TEAM_VIEW} nicht als UTF-8 schreibbar: {exc.reason}") from None


def fetch_team(session: requests.Session, season: int, week: int) -> bytes:
    """mTeam der Woche als Auszug (team_extract); geprüft wird wie bei jedem View die ganze Antwort."""
    content, unknown = team_extract(json.loads(fetch_view(session, season, week, TEAM_VIEW)))
    if unknown:
        warn(f"{TEAM_VIEW}: unbekannte Felder nicht gespeichert ({', '.join(unknown)}) – in scripts/espn_fetch.py "
             f"einordnen (TOP_KEEP, TEAM_KEEP, MEMBER_KEEP nur für Ligadaten, sonst TEAM_DROP, MEMBER_DROP)")
    return content


def kona_filter(stat_weeks: list[int], rank_week: int | None = None) -> dict:
    """X-Fantasy-Filter für den ganzen Spielerpool mit Wochenwerten (Ist und Projektion) der genannten Wochen.

    Ohne sortPercOwned antwortet ESPN auf limit mit HTTP 400 (FILTER_LIMIT_MISSING_SORT). Mit rank_week kommen nur die
    PPR-Ränge dieser Woche (alle acht ESPN-Experten; STANDARD und SUPERFLEX führt ESPN je Spieler nur von einer Quelle);
    ohne rank_week schickt ESPN die Ränge aller Wochen und Typen mit (am 09.10.2026 5,1 statt 2,9 MB).
    """
    players = {"limit": 2000, "filterActive": {"value": True},
               "sortPercOwned": {"sortPriority": 1, "sortAsc": False},
               "filterStatsForCurrentSeasonScoringPeriodId": {"value": stat_weeks}}
    if rank_week is not None:
        players["filterRanksForScoringPeriodIds"] = {"value": [rank_week]}
        players["filterRanksForRankTypes"] = {"value": [RANK_TYPE]}
    return {"X-Fantasy-Filter": json.dumps({"players": players})}


def check_pool(data: dict) -> list[dict]:
    """Ein brauchbarer Spielerpool: genug Spieler und alle 32 D/ST."""
    players = data.get("players")
    if not isinstance(players, list) or len(players) < MIN_POOL:
        raise FetchError(f"Spielerpool unvollständig ({len(players) if isinstance(players, list) else 0} Spieler)")
    dst = sum(1 for p in players if p.get("player", {}).get("defaultPositionId") == DST_POSITION)
    if dst != NFL_TEAMS:
        raise FetchError(f"Spielerpool mit {dst} statt {NFL_TEAMS} D/ST")
    return players


def fetch_kona_week(session: requests.Session, season: int, week: int) -> bytes:
    """Spielerpool mit Ist und Projektion der Woche und den Experten-Rängen dieser Woche (byte-genau).

    Besitz, Verletzung und Pool-Status sind der Stand beim Abruf – ESPN führt davon keine Historie.
    """
    content, data = get_json(session, league_url(season), {"view": KONA_VIEW}, kona_filter([week], rank_week=week))
    players = check_pool(data)
    if not any(s.get("seasonId") == season and s.get("scoringPeriodId") == week
               for p in players for s in p["player"].get("stats", [])):
        raise FetchError(f"Spielerpool ohne Werte für Woche {week}")
    return content


def ros_extract(data: dict, season: int, after_week: int) -> bytes:
    """Auszug der Projektionen je Restwoche (after_week+1 … 17) aus einer kona-Antwort, sortiert nach Spieler-ID.

    Ausnahme vom Byte-Prinzip (Entscheidung Stephan 28.09.2026): die Rohantwort ist 6,2 MB groß, zu 97 % Roh-Statistik;
    gebraucht wird nur appliedTotal je Woche. ESPNs Saisonwert (statSplitTypeId 0) ist schon ROS inklusive NFL-W18
    und wird deshalb nicht verwendet.
    """
    weeks = range(after_week + 1, MAX_WEEK + 1)
    players = {}
    for entry in check_pool(data):
        proj = {s["scoringPeriodId"]: s.get("appliedTotal", 0) for s in entry["player"].get("stats", [])
                if (s.get("seasonId"), s.get("statSourceId"), s.get("statSplitTypeId")) == (season, STAT_PROJECTION, SPLIT_WEEK)
                and s.get("scoringPeriodId") in weeks}
        if proj:
            players[entry["id"]] = {str(w): proj[w] for w in sorted(proj)}
    if len(players) < MIN_POOL:
        raise FetchError(f"ROS-Auszug mit nur {len(players)} Spielern")
    out = {"season": season, "after_week": after_week, "weeks": list(weeks),
           "quelle": "kona_player_info, statSourceId 1, statSplitTypeId 1: appliedTotal je Woche",
           "players": {str(pid): players[pid] for pid in sorted(players)}}
    return (json.dumps(out, ensure_ascii=False, separators=(",", ":")) + "\n").encode("utf-8")


def fetch_ros(session: requests.Session, season: int, week: int) -> bytes | None:
    """ROS-Stand nach Woche week; nach der letzten Woche gibt es keinen."""
    if week >= MAX_WEEK:
        return None
    rest = list(range(week + 1, MAX_WEEK + 1))
    _, data = get_json(session, league_url(season), {"view": KONA_VIEW}, kona_filter(rest))
    return ros_extract(data, season, week)


def fetch_schedule(session: requests.Session, season: int) -> bytes:
    """NFL-Spielplan einer Saison: je Team Bye-Woche und Spiele je Woche (Gegner, Anstoß)."""
    content, data = get_json(session, SEASON_URL.format(season=season), {"view": "proTeamSchedules_wl"})
    teams = (data.get("settings") or {}).get("proTeams")
    if not isinstance(teams, list) or sum(1 for t in teams if t.get("id")) != NFL_TEAMS:
        raise FetchError(f"NFL-Spielplan {season} ohne {NFL_TEAMS} Teams")
    return content


def fetch_draft(session: requests.Session, season: int) -> bytes | None:
    """Draft und Keeper der Saison; vor dem Draft gibt es nichts zu holen."""
    content, data = get_json(session, league_url(season), {"view": "mDraftDetail"})
    if (data.get("id"), data.get("seasonId")) != (LEAGUE_ID, season):
        raise FetchError("mDraftDetail passt nicht zu Liga und Saison")
    draft = data.get("draftDetail") or {}
    if not draft.get("drafted"):
        return None
    if not draft.get("picks"):
        raise FetchError("Draft ohne Picks")
    return content


def fetch_prior_dst(session: requests.Session, season: int, today: date) -> bytes:
    """Alle 32 D/ST mit ihren Wochenwerten des Vorjahrs (Liga-Scoring) – Grundlage „Off. zugelassen Vorjahr“.

    filterStatsForTopScoringPeriodIds liefert die letzten N Spiele je Spieler über die Saisongrenze hinweg;
    N deckt alle 17 Vorjahresspiele plus die bisherigen Spiele dieser Saison ab.
    """
    games = NFL_GAMES + max(calendar_week(season, today), 0) + 2
    players = {"limit": 50, "filterSlotIds": {"value": [DST_POSITION]},
               "sortPercOwned": {"sortPriority": 1, "sortAsc": False},
               "filterStatsForTopScoringPeriodIds": {"value": games, "additionalValue": [f"00{season - 1}"]}}
    content, data = get_json(session, league_url(season), {"view": KONA_VIEW},
                             {"X-Fantasy-Filter": json.dumps({"players": players})})
    entries = data.get("players")
    if not isinstance(entries, list) or len(entries) != NFL_TEAMS:
        raise FetchError(f"D/ST-Vorjahr: {len(entries) if isinstance(entries, list) else 0} statt {NFL_TEAMS} D/ST")
    for entry in entries:
        played = sum(1 for s in entry["player"].get("stats", [])
                     if (s.get("seasonId"), s.get("statSourceId"), s.get("statSplitTypeId")) == (season - 1, STAT_ACTUAL, SPLIT_WEEK)
                     and (s.get("stats") or {}).get(STAT_PLAYED) == 1)
        if played != NFL_GAMES:
            raise FetchError(f"D/ST-Vorjahr: {entry['player'].get('fullName')} mit {played} statt {NFL_GAMES} Spielen")
    return content


# ---------------------------------------------------------------- Positions-Grundlage des Vorjahrs (Session 8)

def scoring_table(settings: dict) -> dict[int, tuple[Decimal, dict[str, Decimal]]]:
    """Liga-Scoring aus dem settings-Block von mSettings: statId → (Punkte, abweichende Punkte je Lineup-Slot).

    pointsOverrides kommen nur für Slot "16" (D/ST) vor, z. B. statId 89 (0 Punkte zugelassen) dort 10 statt 12.
    """
    # Typen prüfen, nicht nur Felder: eine Liste statt eines Objekts gäbe sonst einen AttributeError, der den
    # Wochenabruf rot machte – der Abgleich der Vorjahres-Auszüge liest das Scoring in jedem Lauf
    block = settings.get("scoringSettings") if isinstance(settings, dict) else None
    items = block.get("scoringItems") if isinstance(block, dict) else None
    if not isinstance(items, list) or not items:
        raise FetchError("mSettings ohne scoringSettings.scoringItems")
    try:
        return {item["statId"]: (Decimal(str(item["points"])),
                                 {slot: Decimal(str(p)) for slot, p in (item.get("pointsOverrides") or {}).items()})
                for item in items}
    except (KeyError, TypeError, AttributeError, ArithmeticError) as exc:
        raise FetchError(f"Scoring-Eintrag unbrauchbar: {exc!r}") from exc


def league_points(stats: dict, table: dict[int, tuple[Decimal, dict[str, Decimal]]], slot: str) -> Decimal:
    """Punkte im Liga-Scoring aus Rohstats (Schlüssel als Text, z. B. "3"), ungerundet.

    Je statId der Tabelle: Wert × Punkte, für den Lineup-Slot slot die abweichenden Punkte, falls die Tabelle welche
    führt. Stats ohne Eintrag in der Tabelle zählen nicht.
    """
    total = Decimal(0)
    for stat_id, (points, overrides) in table.items():
        value = stats.get(str(stat_id))
        if value is not None:
            total += Decimal(str(value)) * overrides.get(slot, points)
    return total


def positions_extract(data: dict, prior_season: int, table: dict[int, tuple[Decimal, dict[str, Decimal]]]) -> dict:
    """Auszug der Positions-Grundlage aus einer leaguedefaults-Antwort des Vorjahrs (rein, deterministisch).

    Spieler mit defaultPositionId QB, RB, WR, TE oder K; je Wochen-Ist der Saison prior_season mit Einsatz (210 == 1)
    zählen die Punkte im Liga-Scoring beim NFL-Team des Spiels (proTeamId des Stat-Eintrags – nach einem Trade
    zählt jede Woche beim damaligen Team). Je (Team, Position, Woche) Summe der Punkte und Zahl der Spieler; Woche
    ohne Einsatz der Position: pts null, n 0. Nur Summen, keine Spieler-IDs oder Namen. Dazu das Scoring, mit dem
    der Auszug rechnet (positions_scoring), für den Abgleich mit dem Liga-Scoring laut ESPN (check_prior_scoring).
    """
    sums: dict[tuple[int, int, int], Decimal] = {}
    counts: dict[tuple[int, int, int], int] = {}
    for entry in data["players"]:
        player = entry["player"]
        pos = player.get("defaultPositionId")
        if pos not in OFFENSE_POSITIONS:
            continue
        for s in player.get("stats", []):
            if ((s.get("seasonId"), s.get("statSourceId"), s.get("statSplitTypeId")) != (prior_season, STAT_ACTUAL, SPLIT_WEEK)
                    or (s.get("stats") or {}).get(STAT_PLAYED) != 1):
                continue
            key = (s["proTeamId"], pos, s["scoringPeriodId"])
            sums[key] = sums.get(key, Decimal(0)) + league_points(s["stats"], table, POSITION_SLOTS[pos])
            counts[key] = counts.get(key, 0) + 1
    weeks = sorted({week for _, _, week in sums})
    teams = {}
    for team in sorted({team for team, _, _ in sums}):
        teams[str(team)] = {
            name: {"pts": [(float(to_points(sums[(team, pos, w)])) or 0.0) if (team, pos, w) in sums else None  # kein -0.0
                           for w in weeks],
                   "n": [counts.get((team, pos, w), 0) for w in weeks]}
            for pos, name in OFFENSE_POSITIONS.items()}
    return {"saison": prior_season,
            "quelle": f"leaguedefaults/3 kona_player_info der Saison {prior_season} (filterStatsForSourceIds [0], "
                      f"filterStatsForSplitTypeIds [1]); Punkte im Liga-Scoring aus mSettings {prior_season + 1}, aus den "
                      f"Rohstats neu gerechnet (appliedTotal dort ist ESPN-Standard); nur Einsätze (Stat 210 = 1); "
                      f"pts = Summe je NFL-Team des Spiels, Position (defaultPositionId) und Woche, n = Zahl der Spieler",
            "positionen": {str(pos): name for pos, name in OFFENSE_POSITIONS.items()},
            "wochen": weeks,
            **positions_scoring(table),
            "teams": teams}


def positions_dumps(extract: dict) -> bytes:
    """JSON mit einer Zeile je NFL-Team (Muster pool_dumps), UTF-8, Zeilenende "\\n"."""
    head = ",\n".join(f"{json.dumps(k)}:{json.dumps(v, ensure_ascii=False)}" for k, v in extract.items() if k != "teams")
    rows = ",\n".join(f"{json.dumps(team)}:{json.dumps(pos, ensure_ascii=False, separators=(',', ':'))}"
                      for team, pos in extract["teams"].items())
    return f'{{\n{head},\n"teams":{{\n{rows}\n}}\n}}\n'.encode("utf-8")


def check_positions(extract: dict) -> None:
    """Ein vollständiger Auszug: genau 32 NFL-Teams mit je 17 Wochen, in denen ein QB gespielt hat (fängt Teil-Antworten ab)."""
    teams = extract["teams"]
    if len(teams) != NFL_TEAMS:
        raise FetchError(f"Positionen Vorjahr: {len(teams)} statt {NFL_TEAMS} NFL-Teams")
    qb_weeks = {team: sum(1 for n in t["QB"]["n"] if n > 0) for team, t in teams.items()}
    short = {team: games for team, games in qb_weeks.items() if games != NFL_GAMES}
    if short:
        raise FetchError("Positionen Vorjahr: QB-Einsätze in " + ", ".join(
            f"{games} statt {NFL_GAMES} Wochen bei Team {team}" for team, games in short.items()))


def fetch_prior_positions(session: requests.Session, season: int,
                          table: dict[int, tuple[Decimal, dict[str, Decimal]]] | None = None) -> bytes:
    """Vorjahresgrundlage Positions-Matchup: je NFL-Team, Position (QB, RB, WR, TE, K) und Woche des Vorjahrs die
    Punktsumme im Liga-Scoring und die Zahl der Spieler mit Einsatz – ein Auszug von rund 25 KB statt 4,4 MB Rohantwort.

    Über die Liga reichen Spielerstats nur als Top-N-Spiele ins Vorjahr; leaguedefaults/3 liefert das Wochen-Ist der
    Saison mit Rohstats und dem NFL-Team je Spiel. appliedTotal ist dort ESPN-Standard-Scoring, deshalb rechnet der
    Auszug die Punkte mit dem Liga-Scoring der laufenden Saison (mSettings) aus den Rohstats neu (wie D/ST); table
    ist dieses Scoring, wenn der Aufrufer es schon geholt hat (check_prior_scoring), sonst holt es fetch_scoring.
    """
    if table is None:
        table = fetch_scoring(session, season)
    players = {"limit": 3000, "sortPercOwned": {"sortPriority": 1, "sortAsc": False},
               "filterStatsForSourceIds": {"value": [STAT_ACTUAL]}, "filterStatsForSplitTypeIds": {"value": [SPLIT_WEEK]}}
    _, data = get_json(session, LEAGUE_DEFAULTS_URL.format(season=season - 1), {"view": KONA_VIEW},
                       {"X-Fantasy-Filter": json.dumps({"players": players})})
    entries = data.get("players")
    if not isinstance(entries, list) or len(entries) < MIN_POOL:
        raise FetchError(f"Positionen Vorjahr: Spielerpool unvollständig "
                         f"({len(entries) if isinstance(entries, list) else 0} Spieler)")
    try:
        extract = positions_extract(data, season - 1, table)
    except (KeyError, TypeError, AttributeError, ArithmeticError) as exc:
        raise FetchError(f"Positionen Vorjahr: Antwort unbrauchbar ({exc!r})") from exc
    check_positions(extract)
    return positions_dumps(extract)


# ---------------------------------------------------------------- Vorjahres-Auszüge gegen das Liga-Scoring (08.12.2026)

def fetch_scoring(session: requests.Session, season: int) -> dict[int, tuple[Decimal, dict[str, Decimal]]]:
    """Liga-Scoring laut ESPN jetzt (mSettings ohne Woche) als scoring_table."""
    _, settings = get_json(session, league_url(season), {"view": "mSettings"})
    if (settings.get("id"), settings.get("seasonId")) != (LEAGUE_ID, season):
        raise FetchError(f"mSettings passt nicht zu Liga und Saison: {(settings.get('id'), settings.get('seasonId'))}")
    return scoring_table(settings.get("settings"))


def positions_scoring(table: dict[int, tuple[Decimal, dict[str, Decimal]]]) -> dict:
    """Das Liga-Scoring, wie es der Positions-Auszug festhält: Grundpunkte je statId („scoring“) und, nur wenn es welche
    gibt, die abweichenden Punkte der Slots von QB bis K („overrides“, Slot → statId → Punkte). Bisher gibt es Overrides
    nur für D/ST; ein TE-Premium etwa wäre einer für Slot 6 und änderte die Punkte des Auszugs."""
    held = {"scoring": {str(stat_id): float(table[stat_id][0]) for stat_id in sorted(table)}}
    overrides = {}
    for pos in OFFENSE_POSITIONS:
        slot = POSITION_SLOTS[pos]
        found = {str(stat_id): float(over[slot]) for stat_id, (_, over) in sorted(table.items()) if slot in over}
        if found:
            overrides[slot] = found
    if overrides:
        held["overrides"] = overrides
    return held


def positions_stale(extract: dict, table: dict[int, tuple[Decimal, dict[str, Decimal]]]) -> bool:
    """Rechnet der Positions-Auszug mit einem anderen Liga-Scoring als table (Grundpunkte, Overrides von QB bis K)?"""
    held = positions_scoring(table)
    return any(extract.get(key) != held.get(key) for key in ("scoring", "overrides"))


def dst_prior_weeks(data: dict, prior_season: int):
    """Vorjahreswochen im D/ST-Auszug, wie dst.prior_points sie zählt (Ist mit Einsatz): je (Spieler, Stat-Eintrag).
    Auch für die Notion-Referenztests, die appliedTotal im Liga-Scoring von W2 nachrechnen (test_dst, test_daten)."""
    for entry in data["players"]:
        player = entry["player"]
        if player.get("defaultPositionId") != DST_POSITION:
            continue
        for s in player.get("stats", []):
            if ((s.get("seasonId"), s.get("statSourceId"), s.get("statSplitTypeId")) == (prior_season, STAT_ACTUAL, SPLIT_WEEK)
                    and (s.get("stats") or {}).get(STAT_PLAYED) == 1):
                yield player, s


def dst_mismatches(data: dict, prior_season: int, table: dict[int, tuple[Decimal, dict[str, Decimal]]]) -> int:
    """Zahl der Vorjahreswochen im D/ST-Auszug (dst_prior_weeks), deren appliedTotal nicht den Rohstats im
    Liga-Scoring table entspricht (Slot 16, auf zwei Stellen). ESPN rechnet appliedTotal beim Abruf im Liga-Scoring von
    dann; der Auszug vom 29.09.2026 traf alle 544 Wochen 2025 (nachgerechnet 08.12.2026)."""
    slot = POSITION_SLOTS[DST_POSITION]
    return sum(to_points(league_points(s["stats"], table, slot)) != to_points(s["appliedTotal"])
               for _, s in dst_prior_weeks(data, prior_season))


def check_prior_scoring(session: requests.Session, season: int, files: dict[str, Path]
                        ) -> tuple[dict[int, tuple[Decimal, dict[str, Decimal]]] | None, set[Path], int]:
    """Abgleich der gespeicherten Vorjahres-Auszüge mit dem Liga-Scoring laut ESPN jetzt (jeder Wochenabruf).

    ESPN rechnet nach einer Scoring-Änderung auch Vergangenes neu (Stat 105, Oktober 2026), ein einmal geholter Auszug
    veraltet dann still: Der Positions-Auszug hält sein Scoring fest (positions_stale), beim D/ST-Auszug werden die
    Vorjahreswochen aus den Rohstats nachgerechnet (dst_mismatches); ein unlesbarer Auszug gilt ebenso als veraltet.
    Gibt (Scoring, veraltete Dateien, Fehler) zurück; ohne gespeicherten Auszug fragt er ESPN nicht (Scoring None).
    Meldungen nennen nur Datei und Fehlerart, nie Dateiinhalt (die Logs der Action sind öffentlich).
    """
    present = {key: files[key] for key in ("prior_dst", "prior_positions") if files[key].exists()}
    if not present:
        return None, set(), 0
    try:
        table = fetch_scoring(session, season)
    except FetchError as exc:
        print(f"  {'Liga-Scoring (mSettings)':<34} FEHLER – {exc}", file=sys.stderr)
        return None, set(), 1
    stale = set()
    for key, path in present.items():
        try:
            data = json.loads(path.read_bytes())   # direkt, damit die Meldung die Ursache nennt (JSONDecodeError)
            wrong = dst_mismatches(data, season - 1, table) if key == "prior_dst" else positions_stale(data, table)
        except (ValueError, KeyError, TypeError, AttributeError, ArithmeticError, OSError) as exc:
            warn(f"{rel(path)} unlesbar ({type(exc).__name__}) – der Auszug wird neu geholt")
            stale.add(path)
            continue
        if wrong:
            detail = f": {wrong} Vorjahreswochen passen nicht mehr" if key == "prior_dst" else " rechnet mit dem alten Scoring"
            warn(f"Liga-Scoring geändert – {rel(path)}{detail}, der Auszug wird neu geholt")
            stale.add(path)
    return table, stale, 0


def save_atomic(path: Path, content: bytes) -> None:
    """Schreibt erst eine .tmp-Datei und benennt sie dann um – kein halbes JSON bei Abbruch."""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_bytes(content)
    tmp.replace(path)


def fetch_week(session: requests.Session, season: int, week: int, force: bool, snapshot: bool = False) -> int:
    """Holt eine Woche und gibt die Zahl der Fehler zurück – alles oder nichts je Woche.

    Erst werden alle Dateien geholt, geschrieben wird nur, wenn alle geklappt haben. Sonst könnte ein final
    geschriebenes mMatchupScore neben einem veralteten mRoster liegen, und --due hielte die Woche für erledigt.
    mMatchupScore (trägt die Final-Markierung) wird als Letztes geschrieben. snapshot: dazu Spielerpool,
    ROS-Auszug und ESPN-Standings der Woche – das, was nur „jetzt“ zu haben ist.
    """
    print(f"Woche {week}")
    jobs = {f"{view}.json": (lambda v=view: fetch_view(session, season, week, v)) for view in VIEWS}
    jobs[f"{TEAM_VIEW}.json"] = lambda: fetch_team(session, season, week)  # Auszug statt Rohantwort
    if snapshot:
        jobs[STANDINGS_FILE] = lambda: fetch_view(session, season, week, "mStandings")
        jobs[KONA_FILE] = lambda: fetch_kona_week(session, season, week)
        jobs[ROS_FILE] = lambda: fetch_ros(session, season, week)
    fetched, errors = {}, 0
    for name, job in jobs.items():
        path = week_dir(season, week) / name
        if path.exists() and not force:
            print(f"  {name:<22} übersprungen – {rel(path)} existiert (--force zum Überschreiben)")
            continue
        try:
            content = job()
        except FetchError as exc:
            errors += 1
            print(f"  {name:<22} FEHLER – {exc}", file=sys.stderr)
            continue
        if content is not None:
            fetched[name] = content
    if errors:
        print(f"  Woche {week} nicht geschrieben – vorhandene Dateien bleiben unverändert.", file=sys.stderr)
        return errors
    for name in sorted(fetched, key=lambda n: n == "mMatchupScore.json"):
        path = week_dir(season, week) / name
        try:
            save_atomic(path, fetched[name])
        except OSError as exc:
            print(f"  {name:<22} FEHLER beim Schreiben – {exc}", file=sys.stderr)
            return errors + 1
        print(f"  {name:<22} {len(fetched[name]):>10,} Bytes -> {rel(path)}")
    korr = week_dir(season, week) / STATKORREKTUR_FILE
    if korr.exists() and fetched.keys() & ({f"{view}.json" for view in VIEWS} | {KONA_FILE}):
        # neue Grundlage (Handabruf mit --force): die Korrektur bezog sich auf die alten Dateien, --due prüft neu
        korr.unlink()
        print(f"  {STATKORREKTUR_FILE:<22} gelöscht – Woche neu geholt, der Wochenabruf prüft sie erneut")
    try:
        matchups = load_week_matchups(season, week, korrektur=False)
        if not matchups:  # z. B. Playoff-Woche, bevor ESPN das Bracket anlegt
            print(f"  Hinweis: ESPN führt für Woche {week} noch keine Paarungen – der Wochenabruf (--due) holt sie nach.")
        elif not all(m["final"] for m in matchups):
            print(f"  Hinweis: Woche {week} ist noch nicht abgeschlossen, Punkte vorläufig – "
                  f"der Wochenabruf (--due) holt sie nach.")
    except (FetchError, KeyError, ValueError):
        pass  # Fehler wurden oben schon gemeldet
    return errors


def cmd_fetch(season: int, weeks: list[int], force: bool) -> int:
    """Kern-Views der genannten Wochen (Handabruf für Test oder Notfall – Wochen holt der Wochenabruf).

    --due ergänzt für finale Wochen nur den Spielerpool; ROS-Auszug und mStandings entstehen nur, wenn --due die
    jüngste Woche selbst holt. Eine Woche mit --force neu geholt: ihre Stat-Korrektur fällt weg (neue Grundlage),
    der nächste Wochenabruf prüft sie erneut.
    """
    with requests.Session() as session:
        errors = sum(fetch_week(session, season, week, force) for week in weeks)
    if errors:
        print(f"\n{errors} Fehler – betroffene Dateien wurden nicht geschrieben.", file=sys.stderr)
        return 1
    return 0


# ---------------------------------------------------------------- Summary

def load_json(path: Path):
    try:
        return json.loads(path.read_bytes())
    except FileNotFoundError:
        raise FetchError(f"{rel(path)} fehlt – erst abrufen") from None
    except ValueError as exc:
        raise FetchError(f"{rel(path)} ist kein gültiges JSON: {exc}") from exc


def week_period(settings: dict, week: int) -> int:
    """Matchup-Periode einer NFL-Woche laut mSettings (settings-Block); matchupPeriods ordnet Perioden den Wochen zu,
    z. B. {"1": [1]}."""
    periods = settings["scheduleSettings"]["matchupPeriods"]
    period = next((int(mp) for mp, wks in periods.items() if week in wks), None)
    if period is None:
        raise FetchError(f"Woche {week} gehört laut mSettings zu keiner Matchup-Periode")
    return period


def load_statkorrektur(season: int, week: int) -> dict | None:
    """Stat-Korrektur einer Woche (wNN/statkorrektur.json, update_statkorrekturen); None ohne Datei."""
    path = week_dir(season, week) / STATKORREKTUR_FILE
    return load_json(path) if path.exists() else None


def load_week_matchups(season: int, week: int, korrektur: bool = True) -> list[dict]:
    """Liest die Matchups einer Woche aus den lokalen Rohdaten.

    Je Matchup: id, home, away (Teamname, away None bei Bye), home_id, away_id,
    home_points, away_points (Decimal, zwei Stellen) und final (False, solange ESPN kein Ergebnis führt).
    Hat ESPN die Woche nach dem Dienstag korrigiert (wNN/statkorrektur.json), gelten für korrigierte Spiele deren
    Punkte; final bleibt die Angabe der Wochendatei. korrektur=False liest nur die Wochendatei (is_final, fetch_week:
    eine kaputte Korrektur soll das Rechenwerk scheitern lassen, aber nie den Neuabruf einer finalen Woche auslösen).
    """
    folder = week_dir(season, week)
    settings = load_json(folder / "mSettings.json")["settings"]
    names = {t["id"]: t["name"] for t in load_json(folder / "mTeam.json")["teams"]}
    schedule = load_json(folder / "mMatchupScore.json")["schedule"]
    korr = {g["id"]: g["totalPoints"]
            for g in ((load_statkorrektur(season, week) if korrektur else None) or {}).get("spiele", [])}

    # mMatchupScore enthält den ganzen Spielplan; nur die Periode der Woche zählt
    period = week_period(settings, week)

    matchups = []
    for m in schedule:
        if m["matchupPeriodId"] != period:
            continue
        final = m.get("winner") != "UNDECIDED"
        row = {"id": m["id"], "final": final}
        for i, side in enumerate(("home", "away")):
            team = m.get(side)
            if team is None:
                row[side], row[f"{side}_id"], row[f"{side}_points"] = None, None, None
                continue
            row[f"{side}_id"] = team["teamId"]
            row[side] = names.get(team["teamId"], f"Team {team['teamId']}")
            # totalPoints ist erst nach Abschluss gefüllt; bis dahin steht der Zwischenstand in totalPointsLive
            points = team["totalPoints"] if final else team.get("totalPointsLive", 0)
            if final and m["id"] in korr:   # Stat-Korrektur nach dem Dienstag
                points = korr[m["id"]][i]
            row[f"{side}_points"] = to_points(points)
        matchups.append(row)
    return matchups


def local_weeks(season: int) -> list[int]:
    season_dir = RAW_DIR / str(season)
    return sorted(int(p.name[1:]) for p in season_dir.glob("w[0-9][0-9]") if p.is_dir())


def cmd_summary(season: int, weeks: list[int] | None) -> int:
    weeks = weeks or local_weeks(season)
    if not weeks:
        print(f"Keine lokalen Daten unter {rel(RAW_DIR / str(season))} – erst abrufen.", file=sys.stderr)
        return 1
    errors = 0
    for week in weeks:
        try:
            matchups = load_week_matchups(season, week)
        except (FetchError, KeyError, ValueError) as exc:
            errors += 1
            reason = f"fehlender Schlüssel {exc}" if isinstance(exc, KeyError) else exc
            print(f"\nWoche {week}: FEHLER – {reason}", file=sys.stderr)
            continue
        if not matchups:
            print(f"\nWoche {week}  (vorläufig – ESPN führt noch keine Paarungen)")
            continue
        status = "" if all(m["final"] for m in matchups) else "  (vorläufig – Woche läuft noch)"
        print(f"\nWoche {week}{status}   Heim : Gast")
        width = max(len(m["home"]) for m in matchups)
        for m in matchups:
            if m["away"] is None:
                print(f"  {m['home']:>{width}}  {m['home_points']:>7}   Bye")
            else:
                print(f"  {m['home']:>{width}}  {m['home_points']:>7} : {m['away_points']:<7}  {m['away']}")
    return 1 if errors else 0


# ---------------------------------------------------------------- Fällige Wochen (Action dienstags)

def calendar_week(season: int, day: date) -> int:
    """NFL-Woche, in der ein Tag liegt (Woche n läuft Di–Mo); vor dem Saisonstart 0 oder negativ."""
    start = WEEK1_START.get(season)
    if start is None:
        raise FetchError(f"Wochenkalender für Saison {season} fehlt (WEEK1_START)")
    return (day - start).days // 7 + 1


def is_final(season: int, week: int) -> bool:
    """Liegt die Woche lokal mit allen Views vor und sind alle ihre Paarungen abgeschlossen?

    Bye-Einträge (Playoffs, ohne Gegner) zählen nicht: ob ESPN dort je einen Sieger setzt, ist offen –
    sonst würde eine Playoff-Woche mit Bye jeden Dienstag neu geholt. Die Stat-Korrektur der Woche zählt nicht:
    final ist eine Eigenschaft der Wochendatei, und eine unlesbare statkorrektur.json darf die Dienstags-Dateien
    nicht über einen Neuabruf überschreiben (der Wochenabruf schreibt sie neu, update_statkorrektur).
    """
    folder = week_dir(season, week)
    if not all((folder / f"{view}.json").exists() for view in VIEWS):
        return False
    try:
        games = [m for m in load_week_matchups(season, week, korrektur=False) if m["away_id"] is not None]
    except (FetchError, KeyError, ValueError):
        return False
    return bool(games) and all(m["final"] for m in games)


def check_season_open(season: int, today: date) -> None:
    """Ab dem 1. August des Folgejahres ist die Saison vorbei: dann lieber rot als still weiterlaufen."""
    if today >= date(season + 1, 8, 1):
        raise FetchError(f"Saison {season} ist vorbei – für {season + 1} DEFAULT_SEASON und WEEK1_START umstellen "
                         f"(CLAUDE.md, Abschnitt Saisonwechsel)")


def due_weeks(season: int, today: date) -> list[int]:
    """Vergangene Wochen (Montag vor today oder früher), die lokal fehlen oder noch nicht final sind.

    Finale Wochen werden nie neu geholt: ESPN liefert bei jedem Abruf andere Bytes (Ownership, Status),
    das gäbe Commits ohne Inhalt. Spätere Stat-Korrekturen kommen als Auszug daneben (update_statkorrekturen).
    """
    return [week for week in range(1, last_past_week(season, today) + 1) if not is_final(season, week)]


def last_past_week(season: int, today: date) -> int:
    return min(calendar_week(season, today) - 1, MAX_WEEK)


def refresh_season_files(session: requests.Session, season: int, today: date) -> int:
    """Saisondateien: NFL-Spielplan, FantasyPros-Sitemap und nflverse-Stammdaten bei jedem Lauf (Verlegungen, neue
    Spieler); Draft, D/ST- und Positions-Vorjahr einmalig – die beiden Vorjahres-Auszüge neu, sobald sie nicht mehr
    zum Liga-Scoring laut ESPN passen (check_prior_scoring; der alte bleibt, bis ein neuer gespeichert ist).

    Gibt die Zahl der Fehler zurück; eine fehlgeschlagene Datei versucht der nächste Lauf erneut.
    """
    import fantasypros  # erst hier: das Modul importiert espn_fetch
    import nflverse     # ebenso
    files = season_files(season)
    table, stale, errors = check_prior_scoring(session, season, files)

    def prior_dst() -> bytes:
        # einen veralteten Auszug nur ersetzen, wenn der neue passt – sonst holte jeder Lauf ihn neu und committete
        # ihn (Besitz und Status ändern die Bytes), ohne dass er stimmt
        content = fetch_prior_dst(session, season, today)
        if files["prior_dst"] in stale:
            try:
                wrong = dst_mismatches(json.loads(content), season - 1, table)
            except (ValueError, KeyError, TypeError, AttributeError, ArithmeticError) as exc:
                raise FetchError(f"D/ST-Vorjahr: Antwort unbrauchbar ({type(exc).__name__})") from exc
            if wrong:
                raise FetchError(f"D/ST-Vorjahr passt auch nach dem Neuabruf in {wrong} Wochen nicht zum Liga-Scoring")
        return content

    jobs = [(files["schedule"], True, lambda: fetch_schedule(session, season)),
            (files["draft"], False, lambda: fetch_draft(session, season)),
            (files["prior_schedule"], False, lambda: fetch_schedule(session, season - 1)),
            (files["prior_dst"], False, prior_dst),
            (files["prior_positions"], False, lambda: fetch_prior_positions(session, season, table))]
    for path, refresh, job in jobs:
        if path.exists() and not refresh and path not in stale:
            continue
        try:
            content = job()
        except FetchError as exc:
            errors += 1
            print(f"  {path.name:<34} FEHLER – {exc}", file=sys.stderr)
            continue
        if content is None:
            print(f"  {path.name:<34} noch nicht verfügbar")
        elif path.exists() and path.read_bytes() == content:
            print(f"  {path.name:<34} unverändert")
        else:
            save_atomic(path, content)
            print(f"  {path.name:<34} {len(content):>10,} Bytes -> {rel(path)}")
    # beide fangen ihre Fehler selbst (siehe dort)
    return errors + fantasypros.update(session, season) + nflverse.update(session, season)


def backfill_kona(session: requests.Session, season: int, week: int) -> int:
    """Spielerpool einer finalen Woche nachholen, ohne die übrigen Dateien der Woche anzufassen.

    Punkte und Projektionen der Woche liefert ESPN rückwirkend; Besitz, Verletzung und Pool-Status sind der Stand
    beim Nachholen, nicht der von damals.
    """
    path = week_dir(season, week) / KONA_FILE
    try:
        content = fetch_kona_week(session, season, week)
    except FetchError as exc:
        print(f"  W{week:02d} {KONA_FILE:<22} FEHLER – {exc}", file=sys.stderr)
        return 1
    save_atomic(path, content)
    print(f"  W{week:02d} {KONA_FILE:<22} {len(content):>10,} Bytes -> {rel(path)} (nachgeholt)")
    return 0


def warn(message: str) -> None:
    """Warnung, die den Lauf nicht rot macht; in der GitHub Action erscheint sie als Hinweis am Lauf."""
    prefix = "::warning::" if os.environ.get("GITHUB_ACTIONS") == "true" else "Warnung: "
    print(prefix + message)


# ---------------------------------------------------------------- Stat-Korrekturen finaler Wochen (Wochenabruf)

def ist_filter(weeks: list[int]) -> dict:
    """X-Fantasy-Filter für den ganzen Spielerpool, nur mit dem Wochen-Ist (statSourceId 0, statSplitTypeId 1) der
    genannten Wochen – Projektionen, Saisonwerte und Ränge fallen weg.

    Wie kona_filter (ohne sortPercOwned HTTP 400); die drei Stat-Filter sind UND-verknüpft (geprüft 06.10.2026: W1–4
    in einem Aufruf, 1051 Spieler, 5,2 MB, gzip 0,66 MB – der größere Teil sind Spieler-Metadaten, jede weitere
    Woche kostet rund 0,2 MB).
    """
    players = {"limit": 2000, "filterActive": {"value": True},
               "sortPercOwned": {"sortPriority": 1, "sortAsc": False},
               "filterStatsForCurrentSeasonScoringPeriodId": {"value": list(weeks)},
               "filterStatsForSourceIds": {"value": [STAT_ACTUAL]},
               "filterStatsForSplitTypeIds": {"value": [SPLIT_WEEK]}}
    return {"X-Fantasy-Filter": json.dumps({"players": players})}


def ist_eintrag(player: dict, season: int, week: int) -> dict | None:
    """Wochen-Ist eines Spielers (statSourceId 0, statSplitTypeId 1) aus player.stats; None ohne Eintrag."""
    for s in player.get("stats") or []:
        if (s.get("seasonId"), s.get("scoringPeriodId"), s.get("statSourceId"), s.get("statSplitTypeId")) \
                == (season, week, STAT_ACTUAL, SPLIT_WEEK):
            return s
    return None


def roster_ist(data: dict, season: int, week: int) -> dict[int, dict]:
    """Wochen-Ist aller Kaderspieler einer mRoster-Antwort: Spieler-ID → Eintrag (Spieler ohne Eintrag fehlen)."""
    out = {}
    for team in data["teams"]:
        for e in team["roster"]["entries"]:
            player = e["playerPoolEntry"]["player"]
            stat = ist_eintrag(player, season, week)
            if stat is not None:
                out[player["id"]] = stat
    return out


def pool_ist(data: dict, season: int, weeks) -> dict[int, dict[int, dict]]:
    """Wochen-Ist aller Spieler einer kona-Antwort: Woche → Spieler-ID → Eintrag (nur die Wochen weeks)."""
    out = {week: {} for week in weeks}
    for entry in data["players"]:
        for s in entry["player"].get("stats") or []:
            if (s.get("seasonId"), s.get("statSourceId"), s.get("statSplitTypeId")) == (season, STAT_ACTUAL, SPLIT_WEEK) \
                    and s.get("scoringPeriodId") in out:
                out[s["scoringPeriodId"]][entry["id"]] = s
    return out


def fetch_current_schedule(session: requests.Session, season: int) -> list[dict]:
    """Liga-Spielplan von heute (mMatchupScore ohne scoringPeriodId): alle Paarungen, für finale Perioden mit den
    Endständen, wie ESPN sie nach Stat-Korrekturen führt (geprüft 06.10.2026: 329 KB, gzip 91 KB)."""
    _, data = get_json(session, league_url(season), {"view": "mMatchupScore"})
    if (data.get("id"), data.get("seasonId")) != (LEAGUE_ID, season):
        raise FetchError(f"mMatchupScore passt nicht zu Liga und Saison: {(data.get('id'), data.get('seasonId'))}")
    schedule = data.get("schedule")
    if not isinstance(schedule, list) or not schedule:
        raise FetchError("mMatchupScore ohne Spielplan")
    return schedule


def fetch_ist(session: requests.Session, season: int, weeks: list[int]) -> dict[int, dict[int, dict]]:
    """Wochen-Ist aller aktiven Spieler für alle Wochen weeks in einem Aufruf: Woche → Spieler-ID → Eintrag.

    Je Woche mindestens MIN_POOL Einträge (echt 665–696), sonst gilt die Antwort als Teilantwort (FetchError).
    filterActive lässt heute inaktive Spieler weg – für Kaderspieler fängt das der mRoster-Rückgriff auf.
    """
    _, data = get_json(session, league_url(season), {"view": KONA_VIEW}, ist_filter(weeks))
    try:
        check_pool(data)
        ist = pool_ist(data, season, weeks)
    except (KeyError, TypeError, AttributeError) as exc:
        raise FetchError(f"Ist-Abfrage unbrauchbar ({exc!r})") from exc
    short = [f"W{week} {len(ist[week])}" for week in weeks if len(ist[week]) < MIN_POOL]
    if short:
        raise FetchError(f"Ist-Abfrage unvollständig (Einträge {', '.join(short)})")
    return ist


def stored_ist(season: int, week: int, roster: dict) -> list[dict[int, dict]]:
    """Wochen-Ist laut Wochendateien als Quellen [mRoster, kona_player_info] (kona nur, wenn vorhanden): je Quelle
    Spieler-ID → Eintrag. Beide tragen dieselben Werte; verglichen wird mit beiden, weil das Rechenwerk beide liest
    (Kader aus mRoster, Spielerwerte, D/ST-Faktoren und Positions-Matchup aus kona)."""
    sources = [roster_ist(roster, season, week)]
    kona = week_dir(season, week) / KONA_FILE
    if kona.exists():
        sources.append(pool_ist(load_json(kona), season, [week])[week])
    return sources


def _pts(value) -> Decimal | None:
    return None if value is None else to_points(value)


def _scores(game: dict) -> list:
    """totalPoints [Heim, Gast] einer Paarung wie geliefert (Gast None bei Bye)."""
    return [game[side].get("totalPoints") if game.get(side) else None for side in ("home", "away")]


def _wertung(entry: dict) -> tuple:
    """Was an einem Ist-Eintrag in die Wertung eingeht: Punkte, Einsatz (Stat 210), NFL-Team des Spiels."""
    points = entry.get("appliedTotal")
    return (None if points is None else Decimal(str(points)), (entry.get("stats") or {}).get(STAT_PLAYED) == 1,
            entry.get("proTeamId"))


def _ist_auszug(entry: dict) -> dict:
    """Ist-Eintrag nach IST_KEEP, Schlüssel sortiert (Stats numerisch), damit die Datei stabil bleibt."""
    out = {k: entry[k] for k in sorted(entry) if k in IST_KEEP}
    if isinstance(out.get("stats"), dict):
        out["stats"] = dict(sorted(out["stats"].items(), key=lambda kv: (len(kv[0]), kv[0])))
    return out


def statkorrektur_extract(stored_games: list[dict], games_now: list[dict], stored: list[dict[int, dict]],
                          current: dict[int, dict], neu: set[int] = frozenset()) -> tuple[dict | None, list[str]]:
    """Stat-Korrekturen einer Woche (rein): Wochendateien gegen ESPN von heute.

    stored_games, games_now: Paarungen der Periode laut Wochendatei bzw. aktuellem Spielplan; stored: Wochen-Ist der
    Wochendateien je Quelle (stored_ist); current: Wochen-Ist von heute (Spieler-ID → Eintrag).
    Ein Spiel zählt, wenn totalPoints einer Seite (zwei Stellen) oder winner anders ist – Freilose der Playoffs (ohne
    Gegner) bleiben wie bei is_final außen vor; ein Spieler, wenn sich in mindestens einer Quelle Punkte
    (appliedTotal), Einsatz (Stat 210) oder NFL-Team des Spiels (proTeamId) unterscheiden – reine Rohstat-Änderungen
    ohne Punktwirkung (06.10.2026: sieben in W3) lösen nichts aus. Wer heute fehlt, gilt als unverändert (eine schon
    übernommene Korrektur reicht update_statkorrektur in current mit). Wer vorher keinen Eintrag hatte, zählt nur, wenn
    seine ID in neu steht (Kaderspieler beim Rückgriff auf mRoster, schon übernommene Spieler) und sein Ist
    punktwirksam ist (Punkte ≠ 0 oder Einsatz); „vorher“ ist dann leer (appliedTotal None). Andere Paarungen als in
    der Wochendatei sind ein Fehler (FetchError).

    Rückgabe ({"spiele", "spieler"} oder None ohne Abweichung, Namen unbekannter Felder im Ist-Eintrag). Je Spiel
    {id, home, away, totalPoints [Heim, Gast], winner, vorher {totalPoints, winner}}, je Spieler {id, vorher
    {appliedTotal, gespielt, proTeamId}, ist (Eintrag nach IST_KEEP)}; nur IDs und Zahlen, nach id sortiert.
    """
    now = {m["id"]: m for m in games_now}
    if set(now) != {m["id"] for m in stored_games}:
        raise FetchError("Paarungen der Woche weichen vom aktuellen Spielplan ab")
    spiele = []
    for old in sorted(stored_games, key=lambda m: m["id"]):
        new = now[old["id"]]
        teams = [(old.get(side) or {}).get("teamId") for side in ("home", "away")]
        if teams != [(new.get(side) or {}).get("teamId") for side in ("home", "away")]:
            raise FetchError(f"Spiel {old['id']}: andere Teams im aktuellen Spielplan")
        if teams[1] is None:   # Freilos: ob ESPN dort je einen Sieger setzt, ist offen (is_final)
            continue
        before, after = _scores(old), _scores(new)
        if [_pts(v) for v in before] != [_pts(v) for v in after] or old.get("winner") != new.get("winner"):
            spiele.append({"id": old["id"], "home": teams[0], "away": teams[1], "totalPoints": after,
                           "winner": new.get("winner"), "vorher": {"totalPoints": before, "winner": old.get("winner")}})
    spieler, unknown, known = [], set(), set().union(*stored)
    for pid in sorted((known | set(neu)) & set(current)):
        new = current[pid]
        if pid in known:
            old = next((src[pid] for src in stored if pid in src and _wertung(src[pid]) != _wertung(new)), None)
            if old is None:
                continue
            vorher = {"appliedTotal": old.get("appliedTotal"), "gespielt": _wertung(old)[1],
                      "proTeamId": old.get("proTeamId")}
        else:   # Ist-Eintrag erst nach dem Dienstag (nur beim Rückgriff auf mRoster)
            points, played, _ = _wertung(new)
            if not points and not played:
                continue
            vorher = {"appliedTotal": None, "gespielt": False, "proTeamId": None}
        unknown |= {k for k in new if k not in IST_KEEP | IST_DROP}
        spieler.append({"id": pid, "vorher": vorher, "ist": _ist_auszug(new)})
    return ({"spiele": spiele, "spieler": spieler} if spiele or spieler else None), sorted(unknown)


def check_statkorrektur(roster: dict, season: int, week: int, games_now: list[dict], spieler: list[dict]) -> list[str]:
    """Stimmt eine Korrektur in sich (rein)? Je Team mit Gegner: Σ der Starter (Slots aus mRoster der Woche, Ist aus
    der Korrektur, sonst aus der Wochendatei) = Team-Summe laut aktuellem Spielplan, auf zwei Stellen.

    Rückgabe: Befunde mit Team-IDs und Zahlen, leer = stimmig. Gilt für alle Teams der Woche, nicht nur für
    korrigierte Spiele – so fällt auch ein korrigierter Starter auf, dessen Team-Summe ESPN nicht mitgeändert hat.
    """
    fixes = {s["id"]: s["ist"] for s in spieler}
    totals = {m[side]["teamId"]: m[side].get("totalPoints") for m in games_now if m.get("home") and m.get("away")
              for side in ("home", "away")}
    teams = {t["id"]: t for t in roster["teams"]}
    problems = []
    for team_id in sorted(totals):
        if team_id not in teams:
            problems.append(f"Team {team_id} fehlt in {ROSTER_VIEW}")
            continue
        starters = Decimal(0)
        for e in teams[team_id]["roster"]["entries"]:
            if e["lineupSlotId"] in (SLOT_BENCH, SLOT_IR_ID):
                continue
            player = e["playerPoolEntry"]["player"]
            stat = fixes.get(player.get("id")) or ist_eintrag(player, season, week) or {}
            starters += Decimal(str(stat.get("appliedTotal", 0)))
        total = to_points(totals[team_id] or 0)
        if to_points(starters) != total:
            problems.append(f"Team {team_id}: Starter {to_points(starters)}, Spielstand {total}")
    return problems


def statkorrektur_doc(season: int, week: int, stand: str, body: dict) -> dict:
    """Kopf und Inhalt von wNN/statkorrektur.json."""
    return {"season": season, "woche": week, "stand": stand,
            "quelle": f"Wochendateien gegen ESPN von heute: mMatchupScore ohne scoringPeriodId (spiele: Paarungen mit "
                      f"anderem totalPoints oder winner) und {KONA_VIEW} mit filterStatsForSourceIds [0] und "
                      f"filterStatsForSplitTypeIds [1], bei Unstimmigkeit {ROSTER_VIEW} der Woche (spieler: Wochen-Ist "
                      f"mit anderem appliedTotal, Einsatz (Stat 210) oder proTeamId, Felder nach IST_KEEP); "
                      f"vorher = Wert der Wochendatei; stand = Abrufzeit (UTC) des Laufs, der die Datei zuletzt "
                      f"geändert hat",
            "spiele": body["spiele"], "spieler": body["spieler"]}


def statkorrektur_dumps(doc: dict) -> bytes:
    """JSON mit einer Zeile je Spiel und Spieler (Muster pool_dumps) – Diffs bleiben lesbar; UTF-8, Zeilenende "\\n"."""
    lists = ("spiele", "spieler")
    parts = [f"{json.dumps(k)}:{json.dumps(v, ensure_ascii=False)}" for k, v in doc.items() if k not in lists]
    for key in lists:
        rows = ",\n".join(json.dumps(r, ensure_ascii=False, separators=(",", ":")) for r in doc[key])
        parts.append(f'"{key}":[\n{rows}\n]' if rows else f'"{key}":[]')
    return ("{\n" + ",\n".join(parts) + "\n}\n").encode("utf-8")


def _anzahl(n: int, one: str, many: str) -> str:
    return f"{n} {one if n == 1 else many}"


def _ergebnis(points: list, winner: str | None) -> str:
    """Spielstand und Sieger, z. B. „199.56:250.91 (AWAY)“; nur Zahlen und ESPN-Kennungen."""
    return f"{':'.join(str(_pts(v)) for v in points if v is not None)} ({winner})"


def sieger_wechsel(week: int, spiele: list[dict]) -> list[str]:
    """Warnungen für Spiele, deren Ergebnis die Korrektur dreht – nach ESPN-Feld winner (zählt in den Playoffs) oder
    nach Punkten (zählt in der Regular Season)."""
    def result(points, winner):
        home, away = (_pts(v) for v in points)
        return winner, None if away is None else "HOME" if home > away else "AWAY" if home < away else "TIE"
    return [f"Stat-Korrektur dreht das Ergebnis: W{week} Spiel {g['id']} (Team {g['home']} gegen Team {g['away']}) "
            f"vorher {_ergebnis(g['vorher']['totalPoints'], g['vorher']['winner'])}, jetzt "
            f"{_ergebnis(g['totalPoints'], g['winner'])} – Tabelle, Serien und Rekorde ändern sich rückwirkend, "
            f"freigegebene Kernsätze prüfen"
            for g in spiele if result(g["totalPoints"], g["winner"]) != result(g["vorher"]["totalPoints"],
                                                                                g["vorher"]["winner"])]


def update_statkorrektur(session: requests.Session, season: int, week: int, schedule: list[dict],
                         current: dict[int, dict], stamp: str) -> None:
    """Eine finale Woche gegen ESPN von heute: wNN/statkorrektur.json schreiben, ändern oder löschen.

    Alles oder nichts je Woche: Erst wird geprüft, ob die Korrektur in sich stimmt (check_statkorrektur); wenn nicht,
    genau ein Rückgriff auf mRoster der Woche (z. B. ein Kaderspieler, den filterActive heute weglässt). Bleibt sie
    unstimmig (etwa ein Ausgleich des Commissioners), FetchError – die vorhandene Datei bleibt unverändert.
    Geschrieben wird nur bei anderem Inhalt (ohne stand), gelöscht, wenn ESPN wieder die Werte der Wochendateien führt.
    Ein schon korrigierter Spieler, der heute in der Ist-Antwort fehlt (filterActive, Teilantwort), behält seinen
    übernommenen Eintrag – eine Rücknahme gilt nur, wenn ESPN den alten Wert wieder liefert.
    """
    folder = week_dir(season, week)
    path = folder / STATKORREKTUR_FILE
    old = None
    if path.exists():
        try:
            old = load_json(path)
        except FetchError as exc:
            warn(f"{rel(path)} unlesbar ({exc}) – wird neu geschrieben")
    prior = {s["id"]: s["ist"] for s in (old or {}).get("spieler", [])}
    kept = {pid: entry for pid, entry in prior.items() if pid not in current}
    if kept:
        print(f"  W{week:02d}  {len(kept)} korrigierte Spieler heute ohne Ist-Eintrag – ihre Korrektur bleibt")
    current = {**kept, **current}
    period = week_period(load_json(folder / "mSettings.json")["settings"], week)
    stored_games = [m for m in load_json(folder / "mMatchupScore.json")["schedule"] if m["matchupPeriodId"] == period]
    games_now = [m for m in schedule if m.get("matchupPeriodId") == period]
    roster = load_json(folder / "mRoster.json")
    stored = stored_ist(season, week, roster)
    # neu: wer schon übernommen ist, zählt auch ohne Ist-Eintrag am Dienstag (sonst jedes Mal der Rückgriff)
    body, unknown = statkorrektur_extract(stored_games, games_now, stored, current, neu=set(prior))
    problems = check_statkorrektur(roster, season, week, games_now, body["spieler"]) if body else []
    if problems:
        print(f"  W{week:02d}  unstimmig ({'; '.join(problems)}) – {ROSTER_VIEW} der Woche als Rückgriff")
        fresh = roster_ist(json.loads(fetch_view(session, season, week, ROSTER_VIEW)), season, week)
        # Kaderspieler zählen hier auch ohne Ist-Eintrag am Dienstag (neu), sonst bliebe die Woche dauerhaft unstimmig
        body, unknown = statkorrektur_extract(stored_games, games_now, stored, {**current, **fresh},
                                              neu=set(prior) | set(fresh))
        problems = check_statkorrektur(roster, season, week, games_now, body["spieler"]) if body else []
        if problems:
            raise FetchError(f"unstimmig auch mit {ROSTER_VIEW} der Woche ({'; '.join(problems)})")
    if unknown:
        warn(f"Stat-Korrektur: unbekannte Felder im Ist-Eintrag nicht gespeichert ({', '.join(unknown)}) – in "
             f"scripts/espn_fetch.py einordnen (IST_KEEP nur für Zahlen und IDs, sonst IST_DROP)")
    if body is None:
        if path.exists():
            path.unlink()
            print(f"  W{week:02d}  keine Abweichung mehr -> {rel(path)} gelöscht")
            warn(f"Stat-Korrektur zurückgenommen: W{week} – ESPN führt wieder die Werte der Wochendateien "
                 f"({rel(path)} gelöscht)")
        else:
            print(f"  W{week:02d}  keine Abweichung")
        return
    summary = f"{_anzahl(len(body['spiele']), 'Spiel', 'Spiele')}, {_anzahl(len(body['spieler']), 'Spieler', 'Spieler')}"
    doc = statkorrektur_doc(season, week, stamp, body)
    if same_pool(old, doc):
        print(f"  W{week:02d}  {summary} unverändert (Stand {old['stand']})")
        return
    save_atomic(path, statkorrektur_dumps(doc))
    print(f"  W{week:02d}  {summary} -> {rel(path)}")
    for g in body["spiele"]:
        print(f"       Spiel {g['id']} (Team {g['home']} : Team {g['away']}): "
              f"{_ergebnis(g['vorher']['totalPoints'], g['vorher']['winner'])} -> "
              f"{_ergebnis(g['totalPoints'], g['winner'])}")
    for s in body["spieler"]:
        print(f"       Spieler {s['id']}: {s['vorher']['appliedTotal']} -> {s['ist'].get('appliedTotal')}")
    warn(f"Stat-Korrektur übernommen: W{week} – {summary} ({rel(path)})")
    for message in sieger_wechsel(week, body["spiele"]):
        warn(message)


def update_statkorrekturen(session: requests.Session, season: int, today: date, stamp: str) -> int:
    """Stat-Korrekturen finaler Wochen „analog zu ESPN“ übernehmen (Beschluss Stephan 06.10.2026) – Teil jedes
    Wochenabrufs (--due), auch wenn keine Woche fällig ist; gibt die Zahl der Fehler zurück.

    ESPN korrigiert Statistiken gewerteter Wochen nachträglich (meist bis Donnerstag der Folgewoche) und rechnet
    Team-Summen und abgeleitete Werte damit neu. Finale Wochen holt --due aber nie neu (due_weeks): Ein Neuabruf
    änderte auch die Felder mit Stand des Abrufs (Verletzung, Besitz, Status, positionalRatings), und die Dateien
    blieben nicht byte-genau. Deshalb ein Auszug je Woche neben den unveränderten Dateien (wNN/statkorrektur.json),
    den die Leser anwenden (load_week_matchups, rawdata.Season). Zwei Aufrufe für alle finalen Wochen zusammen:
    Spielplan von heute und das Wochen-Ist aller Spieler (fetch_ist); nur bei Unstimmigkeit je Woche ein mRoster.
    Nach W17 + KORREKTUR_RUHE Kalenderwochen ruht die Prüfung bis zum Saisonwechsel (keine Aufrufe).
    Ausfälle sind Warnungen: vorhandene Korrekturen bleiben, der nächste Wochenabruf prüft erneut.
    """
    try:
        if calendar_week(season, today) > MAX_WEEK + KORREKTUR_RUHE:
            return 0
        finals = [week for week in range(1, last_past_week(season, today) + 1) if is_final(season, week)]
    except FetchError as exc:
        print(f"Stat-Korrekturen: FEHLER – {exc}", file=sys.stderr)
        return 1
    if not finals:
        return 0
    print(f"Stat-Korrekturen: Woche {', '.join(map(str, finals))} gegen ESPN von heute")
    try:
        schedule = fetch_current_schedule(session, season)
        current = fetch_ist(session, season, finals)
    except FetchError as exc:
        print(f"  FEHLER – {exc}", file=sys.stderr)
        warn(f"Stat-Korrekturen nicht geprüft ({exc}) – vorhandene Korrekturen bleiben, der nächste Wochenabruf "
             f"prüft erneut")
        return 1
    errors = 0
    for week in finals:
        try:
            update_statkorrektur(session, season, week, schedule, current[week], stamp)
        except (FetchError, KeyError, TypeError, ValueError, AttributeError, IndexError, ArithmeticError,
                OSError) as exc:   # auch eine unerwartete Form der Antwort ist nur eine Warnung, der Lauf bleibt grün
            errors += 1
            reason = f"fehlender Schlüssel {exc}" if isinstance(exc, KeyError) else exc
            print(f"  W{week:02d}  FEHLER – {reason}", file=sys.stderr)
            warn(f"Stat-Korrektur W{week} nicht übernommen ({reason}) – die Woche bleibt beim bisherigen Stand, "
                 f"der nächste Wochenabruf prüft erneut")
    return errors


def cmd_due(season: int, today: date, stamp: str | None = None) -> int:
    """Alles Fällige: Saisondateien, nicht finale Wochen, fehlende Spielerpools finaler Wochen, Stat-Korrekturen.

    Saisondateien: NFL-Spielplan, Draft, Vorjahresgrundlagen basis/proTeamSchedules_wl_<vorjahr>.json,
    basis/kona_dst_<vorjahr>.json und basis/positionen_<vorjahr>.json (siehe refresh_season_files; beide neu, sobald
    sie nicht mehr zum Liga-Scoring laut ESPN passen).
    Finale Wochen werden nie überschrieben – auch nicht, wenn später eine Datei je Woche dazukommt; was ESPN dort
    später korrigiert, kommt als Auszug daneben (update_statkorrekturen, stamp = Abrufzeit UTC, Standard jetzt).
    Stand-Dateien (ROS-Auszug, mStandings) gibt es nur für die jüngste vergangene Woche: ESPN liefert sie nur
    „jetzt“, bei nachgeholten älteren Wochen stünde sonst ein späterer Stand unter der alten Woche.
    Nur Fehler bei fälligen Wochen machen den Lauf rot; Saisondateien, Nachholen und Stat-Korrekturen erzeugen
    Warnungen, damit ein kurzer ESPN-Fehler dort nicht den Commit einer korrekt geholten Woche verhindert.
    """
    stamp = stamp or datetime.now(timezone.utc).strftime("%Y-%m-%dT%H%MZ")
    try:
        check_season_open(season, today)
        weeks = due_weeks(season, today)
        last_past = last_past_week(season, today)
        backfill = [w for w in range(1, last_past + 1)
                    if w not in weeks and not (week_dir(season, w) / KONA_FILE).exists()]
    except FetchError as exc:
        print(f"FEHLER – {exc}", file=sys.stderr)
        return 1
    errors = side_errors = 0
    with requests.Session() as session:
        print("Saisondateien")
        side_errors += refresh_season_files(session, season, today)
        if weeks:
            print(f"Fällig: Woche {', '.join(map(str, weeks))}")
        for week in weeks:
            if week == last_past:
                errors += fetch_week(session, season, week, force=True, snapshot=True)
            else:  # nachgeholte ältere Woche: Kern plus Spielerpool, aber keine Stand-Dateien von heute
                week_errors = fetch_week(session, season, week, force=True)
                errors += week_errors
                if not week_errors:
                    side_errors += backfill_kona(session, season, week)
        if backfill:
            print(f"Spielerpool nachholen: Woche {', '.join(map(str, backfill))}")
        for week in backfill:
            side_errors += backfill_kona(session, season, week)
        if not weeks and not backfill:
            print(f"Keine Woche fällig: alle Wochen vor dem {today:%d.%m.%Y} liegen final und vollständig vor.")
        side_errors += update_statkorrekturen(session, season, today, stamp)
    if side_errors:
        warn(f"{side_errors} Fehler bei Saisondateien oder beim Nachholen (auch Stat-Korrekturen) – der nächste Lauf "
             f"versucht es erneut")
    if errors:
        print(f"\n{errors} Fehler – betroffene Wochen wurden nicht geschrieben.", file=sys.stderr)
        return 1
    return 0


# ---------------------------------------------------------------- Transaktions-Archiv (Teil des Tageslaufs)

def current_period(status_data: dict, season: int) -> int:
    """Laufende Scoring-Periode aus einer mStatus-Antwort: latestScoringPeriod, höchstens finalScoringPeriod.

    Bewusst nicht transactionScoringPeriod: eine Periode nach der laufenden liefert ESPN mit dem Inhalt der
    laufenden (geprüft 28.09.2026) – sie würde falsch archiviert. Einträge für die nächste Periode
    (FUTURE_ROSTER) stehen ohnehin in der laufenden.
    """
    if (status_data.get("id"), status_data.get("seasonId")) != (LEAGUE_ID, season):
        raise FetchError("mStatus passt nicht zu Liga und Saison")
    status = status_data.get("status") or {}
    latest_period = status.get("latestScoringPeriod", status_data.get("scoringPeriodId"))
    if not isinstance(latest_period, int):
        raise FetchError("mStatus ohne Scoring-Periode")
    return min(latest_period, status.get("finalScoringPeriod", MAX_WEEK))


def activity_only(data: dict) -> tuple[bytes, dict]:
    """kona_league_communication ohne Chat: nur Themen vom Typ ACTIVITY_* (Transaktionen, Einstellungen).

    Entscheidung Stephan 28.09.2026: Chat-Texte der Manager gehören nicht ins öffentliche Archiv.
    Diese Datei ist deshalb – wie wNN/ros.json – nicht byte-genau, sondern kompakt neu geschrieben.
    """
    topics = (data.get("communication") or {}).get("topics")
    if not isinstance(topics, list):
        raise FetchError("Antwort ohne Liste 'communication.topics'")
    kept = [t for t in topics if str(t.get("type", "")).startswith("ACTIVITY_")]
    filtered = dict(data, communication=dict(data["communication"], topics=kept))
    return json.dumps(filtered, ensure_ascii=False, separators=(",", ":")).encode("utf-8"), filtered


def archive_state(old: list[dict] | None, new: list[dict]) -> str:
    """Vergleich Archiv ↔ neue Antwort über die Eintrags-IDs: neu, gleich, geändert oder geschrumpft.

    „geschrumpft“ heißt: archivierte Einträge fehlen in der neuen Antwort (ESPN hat gelöscht).
    Reihenfolge zählt nicht, Statuswechsel eines Eintrags zählen als „geändert“.
    """
    if old is None:
        return "neu"
    old_by_id, new_by_id = ({e["id"]: e for e in entries} for entries in (old, new))
    if not old_by_id.keys() <= new_by_id.keys():
        return "geschrumpft"
    return "gleich" if old_by_id == new_by_id else "geändert"


def latest(folder: Path, pattern: str) -> Path | None:
    """Jüngste Datei zu einem Muster; Zeitstempel im Namen sortieren chronologisch."""
    files = sorted(folder.glob(pattern))
    return files[-1] if files else None


def archive_transactions(season: int, fetch, stamp: str) -> tuple[int, list[str]]:
    """Schreibt das Transaktions-Archiv fort und gibt (Fehlerzahl, Warnungen) zurück.

    fetch(params) liefert (Rohbytes, Daten) einer Liga-Anfrage. mTransactions2 wird je Periode
    0 … laufend geholt (ohne scoringPeriodId kommt nur die laufende) und in mTransactions2_pNN.json
    ersetzt, sobald sich Einträge ändern. Fehlen archivierte Einträge, bleibt die Datei stehen und die
    neue Antwort kommt als mTransactions2_pNN_<stamp>.json daneben. kona_league_communication
    (höchstens 50 Themen, gleitend) wird ohne Chat (activity_only) bei jeder Änderung als eigene Datei
    mit Zeitstempel abgelegt.
    """
    folder = tx_dir(season)
    errors, warnings = 0, []
    _, status_data = fetch({"view": "mStatus"})
    current = current_period(status_data, season)
    print(f"Laufende Periode laut ESPN: {current}")

    for period in range(current + 1):
        path = folder / f"{TX_VIEW}_p{period:02d}.json"
        try:
            content, data = fetch({"view": TX_VIEW, "scoringPeriodId": period})
            check_echo(data, season, period)
            answer_latest = (data.get("status") or {}).get("latestScoringPeriod")
            if isinstance(answer_latest, int) and period > answer_latest:
                print(f"  p{period:02d}  übersprungen – liegt nach der laufenden Periode {answer_latest} der Antwort")
                continue
            if "transactions" not in data:
                # Periode ohne Einträge (z. B. direkt nach dem Periodenwechsel): ESPN lässt die Liste ganz weg.
                # Keine Datei anlegen; eine schon archivierte Periode mit Einträgen bleibt stehen (wie beim Schrumpfen).
                if path.exists() and load_json(path)["transactions"]:
                    warnings.append(f"{TX_VIEW} p{period}: ESPN liefert für die archivierte Periode keine Liste – "
                                    f"{rel(path)} bleibt stehen")
                print(f"  p{period:02d}     0 Einträge  keine Liste (noch keine Transaktionen)")
                continue
            if not isinstance(data["transactions"], list):
                raise FetchError("Antwort mit 'transactions', aber ohne Liste")
            new = data["transactions"]
            state = archive_state(load_json(path)["transactions"] if path.exists() else None, new)
            if state in ("neu", "geändert"):
                save_atomic(path, content)
            elif state == "geschrumpft":
                warnings.append(f"{TX_VIEW} p{period}: ESPN liefert archivierte Einträge nicht mehr – "
                                f"{rel(path)} bleibt stehen, neue Antwort daneben")
                side = latest(folder, f"{TX_VIEW}_p{period:02d}_*.json")
                if side is None or archive_state(load_json(side)["transactions"], new) != "gleich":
                    save_atomic(folder / f"{TX_VIEW}_p{period:02d}_{stamp}.json", content)
        except (FetchError, OSError, KeyError) as exc:
            errors += 1
            print(f"  p{period:02d}  FEHLER – {exc}", file=sys.stderr)
            continue
        print(f"  p{period:02d}  {len(new):>4} Einträge  {state}")

    try:
        _, data = fetch({"view": COMM_VIEW})
        content, data = activity_only(data)
        topics = data["communication"]["topics"]
        previous = latest(folder, f"{COMM_VIEW}_*.json")
        state = archive_state(load_json(previous)["communication"]["topics"] if previous else None, topics)
        if state != "gleich":
            save_atomic(folder / f"{COMM_VIEW}_{stamp}.json", content)
        print(f"  {COMM_VIEW}  {len(topics)} Themen  {'unverändert' if state == 'gleich' else 'neue Datei'}")
    except (FetchError, OSError, KeyError) as exc:
        errors += 1
        print(f"  {COMM_VIEW}  FEHLER – {exc}", file=sys.stderr)
    return errors, warnings


def cmd_transactions(season: int, now: datetime) -> int:
    """Nur das Transaktions-Archiv (bisheriger Aufruf); der Tageslauf nutzt cmd_daily."""
    return cmd_daily(season, now, transactions=True)


# ---------------------------------------------------------------- Pool-Auszug (Tageslauf, Session 6)

POOL_KEYS = ("id", "status", "onTeamId", "proTeamId", "injuryStatus", "percentOwned", "percentChange", "percentStarted",
             "waiverProcessDate", "lastNewsDate", "proj_naechste_woche", "experten")


def expert_ranks(player: dict, week: int) -> dict[int, int]:
    """Veröffentlichte PPR-Ränge der ESPN-Experten für die Woche, je Quelle (rankSourceId → Rang) in der Liste der
    eigenen Position (slotId laut POSITION_SLOTS, nicht fremde Slots wie DB bei Spielern mit zweiter Position).

    Ohne Quelle 0 (ESPNs Durchschnitt) und ohne published=false: Das ist die Fortsetzung jeder Liste unterhalb der
    veröffentlichten Tiefe (QB 25, RB 50, WR 60, TE 25, K 20, D/ST 20), die ESPN nicht zeigt.
    """
    slot = POSITION_SLOTS.get(player.get("defaultPositionId"))
    out = {}
    for r in (player.get("rankings") or {}).get(str(week)) or []:
        if (r.get("rankType") == RANK_TYPE and r.get("published") is True and str(r.get("slotId")) == slot
                and r.get("rankSourceId") != RANK_AVERAGE_SOURCE and isinstance(r.get("rank"), int) and r["rank"] > 0):
            out.setdefault(r.get("rankSourceId"), r["rank"])
    return out


def pool_week(season: int, today: date) -> int:
    """Woche, deren Spiele als Nächstes anstehen: die Kalenderwoche (Di–Mo); vor der Saison W1, nach W17 W17."""
    return min(max(calendar_week(season, today), 1), MAX_WEEK)


def pool_extract(data: dict, season: int, week: int, stamp: str) -> dict:
    """Pool-Auszug aus einer kona-Antwort: je Spieler Status, Fantasy-Team, NFL-Team (proTeamId, 0 = ohne Team;
    seit 09.10.2026, damit Anstoß und Bye unter der Woche zum aktuellen Team passen), Verletzung, Besitz ESPN-weit
    (Anteil, Änderung, gestartet), Waiver-Frist, letzte ESPN-News, die Wochenprojektion der Woche week und die
    Expertenränge dieser Woche (experten: sortierte veröffentlichte Ränge ohne Quellen-IDs, None ohne Rang; Beschluss
    09.10.2026).

    Rund 250 KB statt 2,9 MB; Besitz, NFL-Team, Verletzung, Status und Ränge sind der Stand des Abrufs (ESPN führt keine
    Historie). Kein members-Feld, keine Texte – die Datei bleibt öffentlich unbedenklich. Kopf experten_quellen = Zahl
    der Experten mit veröffentlichter Liste für die Woche (0, solange ESPN die Woche noch nicht veröffentlicht hat).
    """
    rows, sources = [], set()
    for entry in check_pool(data):
        player = entry["player"]
        own = player.get("ownership") or {}
        proj = next((s.get("appliedTotal") for s in player.get("stats", [])
                     if (s.get("seasonId"), s.get("scoringPeriodId"), s.get("statSourceId"), s.get("statSplitTypeId"))
                     == (season, week, STAT_PROJECTION, SPLIT_WEEK)), None)
        ranks = expert_ranks(player, week)
        sources |= set(ranks)
        rows.append({"id": entry["id"], "status": entry.get("status"), "onTeamId": entry.get("onTeamId", 0),
                     "proTeamId": player.get("proTeamId"), "injuryStatus": player.get("injuryStatus"), "percentOwned": own.get("percentOwned"),
                     "percentChange": own.get("percentChange"), "percentStarted": own.get("percentStarted"),
                     "waiverProcessDate": entry.get("waiverProcessDate"), "lastNewsDate": player.get("lastNewsDate"),
                     "proj_naechste_woche": proj, "experten": sorted(ranks.values()) or None})
    rows.sort(key=lambda r: r["id"])
    return {"season": season, "woche": week, "stand": stamp, "experten_quellen": len(sources),
            "quelle": f"{KONA_VIEW} mit filterStatsForCurrentSeasonScoringPeriodId = [{week}] und "
                      f"filterRanksForScoringPeriodIds = [{week}] ({RANK_TYPE}), Auszug je Spieler; "
                      f"proTeamId = NFL-Team zum Abruf (0 = ohne Team); "
                      f"experten = veröffentlichte {RANK_TYPE}-Ränge der ESPN-Experten in der Liste der eigenen Position, "
                      f"aufsteigend, ohne Quellen-IDs, ohne ESPNs Durchschnitt (Quelle {RANK_AVERAGE_SOURCE}) und ohne "
                      f"unveröffentlichte; experten_quellen = Zahl der Experten mit veröffentlichter Liste für die Woche; "
                      f"waiver_reihenfolge = waiverRank je Team aus {TEAM_VIEW} (1 = zuerst), "
                      f"waiver_reihenfolge_stand = Abrufzeit ihrer letzten Änderung; "
                      f"ir_slot = Spieler-IDs im IR-Slot (lineupSlotId {SLOT_IR_ID}) je Team aus {ROSTER_VIEW}, "
                      f"ir_slot_stand = Abrufzeit ihrer letzten Änderung; "
                      f"trades = per Trade gekommene Kaderspieler (acquisitionType {ACQUIRED_BY_TRADE}) aus {ROSTER_VIEW}: "
                      f"Spieler-ID → [team_id, acquisitionDate]; "
                      f"stand = Abrufzeit (UTC) des letzten Laufs, der etwas geändert hat",
            "players": rows}


def pool_dumps(extract: dict) -> bytes:
    """JSON mit einer Zeile je Spieler – Diffs zwischen zwei Läufen bleiben lesbar."""
    head = ",\n".join(f"{json.dumps(k)}:{json.dumps(v, ensure_ascii=False)}" for k, v in extract.items() if k != "players")
    rows = ",\n".join(json.dumps(r, ensure_ascii=False, separators=(",", ":")) for r in extract["players"])
    return f'{{\n{head},\n"players":[\n{rows}\n]\n}}\n'.encode("utf-8")


def same_pool(old: dict | None, new: dict) -> bool:
    """Gleicher Inhalt bis auf den Stand (der ändert sich mit jedem Abruf)."""
    return old is not None and {k: v for k, v in old.items() if k != "stand"} == {k: v for k, v in new.items() if k != "stand"}


def fetch_pool(session: requests.Session, season: int, week: int) -> dict:
    """Ganzer Spielerpool mit den Wochenwerten (Ist und Projektion) und den Expertenrängen (PPR) der Woche week,
    ungeprüft (pool_extract prüft)."""
    _, data = get_json(session, league_url(season), {"view": KONA_VIEW}, kona_filter([week], rank_week=week))
    return data


def fetch_waiver_order(session: requests.Session, season: int) -> dict[str, int]:
    """Waiver-Reihenfolge laut mTeam (ein Aufruf): team_id (als Text, wie im JSON) → waiverRank, 1 = zuerst.

    Nur die Ränge – members, owners und Namen bleiben draußen, der Pool-Auszug ist öffentlich. Die Ränge müssen
    eine Reihenfolge 1 … n bilden, sonst gilt die Antwort als unbrauchbar (FetchError).
    """
    _, data = get_json(session, league_url(season), {"view": TEAM_VIEW})
    if (data.get("id"), data.get("seasonId")) != (LEAGUE_ID, season):
        raise FetchError(f"{TEAM_VIEW} passt nicht zu Liga und Saison: {(data.get('id'), data.get('seasonId'))}")
    teams = data.get("teams")
    if not isinstance(teams, list) or not teams:
        raise FetchError(f"{TEAM_VIEW} ohne Teams")
    order = {}
    for t in teams:
        if not isinstance(t.get("id"), int) or not isinstance(t.get("waiverRank"), int):
            raise FetchError(f"{TEAM_VIEW} ohne waiverRank (Team {t.get('id')})")
        order[str(t["id"])] = t["waiverRank"]
    if sorted(order.values()) != list(range(1, len(order) + 1)):
        raise FetchError(f"waiverRank ist keine Reihenfolge 1 … {len(order)}: {sorted(order.values())}")
    return dict(sorted(order.items(), key=lambda kv: int(kv[0])))


def fetch_ir_slots(session: requests.Session, season: int) -> dict[str, list[int]]:
    """Spieler im IR-Slot je Team laut mRoster (fetch_roster_state, erster Teil)."""
    return fetch_roster_state(session, season)[0]


def fetch_roster_state(session: requests.Session, season: int) -> tuple[dict[str, list[int]], dict[str, list]]:
    """IR-Slots und per Trade gekommene Spieler laut mRoster (ein Aufruf, laufende Periode).

    IR-Slots: team_id als Text → sortierte Spieler-IDs (leere Liste ohne IR-Spieler). Trades: Spieler-ID als Text →
    [team_id, acquisitionDate (Epoch-ms oder None)] für Einträge mit acquisitionType TRADE, nach ID sortiert – das
    Transaktions-Archiv nennt bei einem Trade keine Spieler, und acquisitionType steht nur im mRoster der laufenden
    Periode (archivierte Wochen tragen null). Nur IDs und Daten – Namen, Stats und Texte bleiben draußen, der
    Pool-Auszug ist öffentlich. Ohne Teams oder mit Einträgen ohne Slot gilt die Antwort als unbrauchbar (FetchError).
    Grund der IR-Slots: Wer auf IR stehen darf, zeigt ESPN nicht verlässlich (eligibleSlots nennt IR bei allen
    Spielern, am 30.09.2026 stand ein Spieler mit Status OUT im IR-Slot) – deshalb der tatsächliche Slot statt einer
    Regel."""
    _, data = get_json(session, league_url(season), {"view": ROSTER_VIEW})
    if (data.get("id"), data.get("seasonId")) != (LEAGUE_ID, season):
        raise FetchError(f"{ROSTER_VIEW} passt nicht zu Liga und Saison: {(data.get('id'), data.get('seasonId'))}")
    teams = data.get("teams")
    if not isinstance(teams, list) or not teams:
        raise FetchError(f"{ROSTER_VIEW} ohne Teams")
    out, trades = {}, {}
    for t in teams:
        entries = (t.get("roster") or {}).get("entries")
        if not isinstance(t.get("id"), int) or not isinstance(entries, list):
            raise FetchError(f"{ROSTER_VIEW} ohne Kader (Team {t.get('id')})")
        if any(not isinstance(e.get("lineupSlotId"), int) or not isinstance(e.get("playerId"), int) for e in entries):
            raise FetchError(f"{ROSTER_VIEW} mit Eintrag ohne Slot oder Spieler (Team {t['id']})")
        out[str(t["id"])] = sorted(e["playerId"] for e in entries if e["lineupSlotId"] == SLOT_IR_ID)
        for e in entries:
            if e.get("acquisitionType") == ACQUIRED_BY_TRADE:
                date = e.get("acquisitionDate")
                trades[e["playerId"]] = [t["id"], date if isinstance(date, int) else None]
    by_team = lambda kv: int(kv[0])  # noqa: E731
    return dict(sorted(out.items(), key=by_team)), {str(pid): v for pid, v in sorted(trades.items())}


def update_pool(session: requests.Session, season: int, now: datetime, stamp: str) -> tuple[int, dict | None]:
    """Holt den Pool-Auszug samt Waiver-Reihenfolge (mTeam), IR-Slots und Trades (mRoster) und schreibt
    pool/latest.json, wenn sich außer dem Stand etwas geändert hat. IR-Slots und Trades behandelt er wie die
    Reihenfolge (Ausfall: Warnung, Stand des letzten Laufs bleibt; Trades ohne eigenen Stand, sie tragen ihr Datum).

    Rückgabe (Fehler, aktueller Auszug oder None bei Fehler); bei unverändertem Inhalt ist es der gespeicherte Auszug
    mit seinem alten Stand. Den aktuellen Auszug braucht --news. Scheitert nur der mTeam-Aufruf, bleibt die
    Reihenfolge des letzten Laufs stehen (Warnung, kein Fehler): der Pool-Auszug ist das Hauptprodukt.
    waiver_reihenfolge_stand ist die Abrufzeit des Laufs, der die Reihenfolge zuletzt geändert hat – so sieht die App,
    wie alt sie wirklich ist, auch wenn der Pool selbst in einem Lauf mit mTeam-Ausfall neu geschrieben wurde.
    """
    path = pool_dir(season) / POOL_FILE
    try:
        week = pool_week(season, now.date())
        previous = None
        if path.exists():
            try:
                previous = load_json(path)
                if not isinstance(previous, dict) or "stand" not in previous or not isinstance(previous.get("players"), list):
                    raise FetchError("kein Pool-Auszug")
            except FetchError as exc:
                warn(f"{rel(path)} unlesbar ({exc}) – wird neu geschrieben")
                previous = None
        extract = pool_extract(fetch_pool(session, season, week), season, week, stamp)
        old_order, old_stand = (previous or {}).get("waiver_reihenfolge"), (previous or {}).get("waiver_reihenfolge_stand")
        try:
            order = fetch_waiver_order(session, season)
            extract["waiver_reihenfolge"] = order
            extract["waiver_reihenfolge_stand"] = old_stand if order == old_order and old_stand else stamp
        except FetchError as exc:
            warn(f"Waiver-Reihenfolge ({TEAM_VIEW}) nicht abrufbar, Stand des letzten Laufs bleibt: {exc}")
            extract["waiver_reihenfolge"], extract["waiver_reihenfolge_stand"] = old_order, old_stand
        old_ir, old_ir_stand = (previous or {}).get("ir_slot"), (previous or {}).get("ir_slot_stand")
        try:
            ir, trades = fetch_roster_state(session, season)
            extract["ir_slot"] = ir
            extract["ir_slot_stand"] = old_ir_stand if ir == old_ir and old_ir_stand else stamp
            extract["trades"] = trades
        except FetchError as exc:
            warn(f"IR-Slots ({ROSTER_VIEW}) nicht abrufbar, Stand des letzten Laufs bleibt: {exc}")
            extract["ir_slot"], extract["ir_slot_stand"] = old_ir, old_ir_stand
            extract["trades"] = (previous or {}).get("trades")
        # Expertenränge nur als Zahlen im (öffentlichen) Log; aus den Läufen ergibt sich, ab wann ESPN eine Woche füllt
        ranked = sum(1 for r in extract["players"] if r["experten"])
        expert = f"Expertenränge {extract['experten_quellen']} Quellen, {ranked} Spieler"
        # Ab Freitag (UTC, nach dem Donnerstagsspiel) einer laufenden Woche waren die Listen W1–W5 immer veröffentlicht;
        # 0 Quellen heißt dann eher, dass ESPN Filter oder Felder geändert hat, als „noch nicht veröffentlicht“
        if (not extract["experten_quellen"] and 1 <= calendar_week(season, now.date()) <= MAX_WEEK
                and now.weekday() in (4, 5, 6, 0)):
            warn(f"Expertenränge W{week}: ESPN liefert keine veröffentlichte Rangliste, obwohl die Woche läuft – "
                 f"Rangfilter und Felder in scripts/espn_fetch.py (expert_ranks) prüfen")
        if same_pool(previous, extract):
            print(f"  {POOL_FILE:<22} unverändert (W{week}, {len(extract['players'])} Spieler, {expert}, Stand {previous['stand']})")
            return 0, previous
        save_atomic(path, pool_dumps(extract))
    except (FetchError, KeyError, OSError) as exc:
        print(f"  {POOL_FILE:<22} FEHLER – {exc}", file=sys.stderr)
        return 1, None
    print(f"  {POOL_FILE:<22} W{week}, {len(extract['players']):,} Spieler, {expert} -> {rel(path)}")
    return 0, extract


# ---------------------------------------------------------------- Tageslauf (Action stündlich)

def cmd_daily(season: int, now: datetime, transactions: bool = False, pool: bool = False, wetter: bool = False,
              news: bool = False, marktwert: bool = False) -> int:
    """Tageslauf: Transaktions-Archiv, Pool-Auszug, Wetter, Marktwerte (FantasyCalc, höchstens einmal je UTC-Tag) und
    – vorbereitet, bleibt aber aus – News je Spieler.

    Jeder Teil läuft für sich, geschriebene Rohdaten bleiben auch stehen, wenn ein anderer Teil scheitert. Fehler bei
    ESPN (Transaktionen, Pool) und fehlende Grundlagen machen den Lauf rot; Ausfälle von Open-Meteo, FantasyCalc und
    der News-Abfrage sind Warnungen, denn der nächste Lauf folgt tagsüber eine Stunde später (stündlich von etwa
    05:00 Uhr bis Mitternacht deutscher Zeit, Plan in .github/workflows/tageslauf.yml).
    """
    stamp = now.strftime("%Y-%m-%dT%H%MZ")
    errors, warnings = 0, []
    try:
        check_season_open(season, now.date())
    except FetchError as exc:
        print(f"FEHLER – {exc}", file=sys.stderr)
        return 1
    with requests.Session() as session:
        if transactions:
            print("Transaktionen")
            try:
                tx_errors, tx_warnings = archive_transactions(
                    season, lambda params: get_json(session, league_url(season), params), stamp)
            except FetchError as exc:
                tx_errors, tx_warnings = 1, []
                print(f"  FEHLER – {exc}", file=sys.stderr)
            errors, warnings = errors + tx_errors, warnings + tx_warnings
        current = None
        if pool:
            print("Pool-Auszug")
            pool_errors, current = update_pool(session, season, now, stamp)
            errors += pool_errors
        if marktwert:
            import fantasycalc  # erst hier: das Modul importiert espn_fetch
            print("Marktwert (FantasyCalc)")
            warnings += fantasycalc.update(session, season, now)
        if wetter:
            import wetter as wetter_module  # erst hier: das Modul importiert espn_fetch
            print("Wetter")
            w_errors, w_warnings = wetter_module.run(session, season, now, stamp)
            errors, warnings = errors + w_errors, warnings + w_warnings
        if news and current is not None:
            import news as news_module  # erst hier: das Modul importiert espn_fetch
            print("News")
            n_errors, n_warnings = news_module.run(session, season, current, stamp)
            errors, warnings = errors + n_errors, warnings + n_warnings
    for warning in warnings:
        warn(warning)
    if errors:
        print(f"\n{errors} Fehler – betroffene Dateien wurden nicht geschrieben.", file=sys.stderr)
        return 1
    return 0


# ---------------------------------------------------------------- Aufruf

def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="ESPN-Rohdaten der BWG Fantasy Liga je Woche abrufen (nur lesend).")
    parser.add_argument("--weeks", type=int, nargs="+", metavar="N", help=f"Wochen 1–{MAX_WEEK}, z. B. --weeks 1 2 3")
    parser.add_argument("--season", type=int, default=DEFAULT_SEASON, help=f"Saison (Standard: {DEFAULT_SEASON})")
    parser.add_argument("--force", action="store_true", help="vorhandene Dateien überschreiben")
    parser.add_argument("--summary", action="store_true",
                        help="nicht abrufen, sondern Matchups aus den lokalen Dateien ausgeben")
    parser.add_argument("--due", action="store_true",
                        help="alles Fällige: Saisondateien, nicht finale Wochen samt Stand-Dateien, fehlende Spielerpools, "
                             "Stat-Korrekturen finaler Wochen")
    parser.add_argument("--transactions", action="store_true",
                        help="Tageslauf: Transaktions-Archiv fortschreiben (mTransactions2 je Periode, kona_league_communication)")
    parser.add_argument("--pool", action="store_true",
                        help="Tageslauf: Pool-Auszug pool/latest.json (Status, Besitz, Verletzung, Waiver-Frist, Projektion, Waiver-Reihenfolge)")
    parser.add_argument("--wetter", action="store_true",
                        help="Tageslauf: Wetterprognose der laufenden Woche und Ist-Wetter gespielter Spiele (Open-Meteo)")
    parser.add_argument("--marktwert", action="store_true",
                        help="Tageslauf: Marktwerte je Pool-Spieler von FantasyCalc (höchstens ein Abruf je UTC-Tag)")
    parser.add_argument("--news", action="store_true",
                        help="Tageslauf: News je Spieler mit geändertem lastNewsDate (nur mit --pool; Stufe 2, bleibt aus)")
    args = parser.parse_args(argv)
    if args.weeks:
        bad = [w for w in args.weeks if not 1 <= w <= MAX_WEEK]
        if bad:
            parser.error(f"ungültige Woche(n) {bad}, erlaubt 1–{MAX_WEEK}")
        args.weeks = sorted(set(args.weeks))
    daily = [flag for flag, on in (("--transactions", args.transactions), ("--pool", args.pool),
                                   ("--wetter", args.wetter), ("--marktwert", args.marktwert), ("--news", args.news)) if on]
    modes = [flag for flag, on in (("--summary", args.summary), ("--due", args.due)) if on] + daily[:1]
    if len(modes) > 1:
        parser.error(f"{' und '.join(modes)} schließen sich aus")
    if (args.due or daily) and (args.weeks or args.force):
        parser.error(f"{modes[0]} wählt selbst, was es holt – ohne --weeks und --force aufrufen")
    if args.news and not args.pool:
        parser.error("--news braucht --pool (Grundlage ist der aktuelle Pool-Auszug mit lastNewsDate je Spieler)")
    if args.summary and args.force:
        parser.error("--force passt nicht zu --summary (Summary ruft nichts ab)")
    if not modes and not args.weeks:
        parser.error("--weeks fehlt, z. B. --weeks 1 2 3")
    return args


def main(argv: list[str] | None = None) -> int:
    # nie an Sonderzeichen scheitern (auch bei Umleitung) und Fehler in richtiger Reihenfolge zeigen
    sys.stdout.reconfigure(errors="replace", line_buffering=True)
    sys.stderr.reconfigure(errors="replace")
    args = parse_args(argv)
    if args.summary:
        return cmd_summary(args.season, args.weeks)
    if args.due:
        now = datetime.now(timezone.utc)
        return cmd_due(args.season, now.date(), now.strftime("%Y-%m-%dT%H%MZ"))
    if args.transactions or args.pool or args.wetter or args.news or args.marktwert:
        return cmd_daily(args.season, datetime.now(timezone.utc), args.transactions, args.pool, args.wetter, args.news,
                         args.marktwert)
    return cmd_fetch(args.season, args.weeks, args.force)


if __name__ == "__main__":
    sys.exit(main())
