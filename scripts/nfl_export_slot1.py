"""Einmaliger Import der zweiten DSGVO-Auskunft von nfl.com nach data/history: Wochen von Asse's Cowboys (Slot 1)
2023–2025 und die Spiele 2023–2025 mit Slot 1, die diese Auskunft belegt.

Quelle ist der CSV-Export der Auskunft an das Konto von Slot 1 vom 02.12.2026 (16 Dateien in zwei ZIP), lokal außerhalb
des Repos; veröffentlicht werden nur Ligaergebnisse, mit Zustimmung des Kontos. Das Repo ist öffentlich: Das Skript
öffnet nur zwei Dateien – direkt aus den ZIP, ohne zu entpacken, oder aus einem entpackten Ordner – und liest daraus nur
die Spalten der Positivlisten in DATEIEN. Trades, Transaktionen, Add/Drops, Aufstellungswechsel, Wochenkader,
Waiver-Requests, Trophäen, Commissioner-Protokoll, Liga-Einstellungen, Positionen, Saisonstände, Nutzer und Liga-ID
liest es nicht, aus int_team auch nicht die Spalten zum Konto. Rohdateien kommen nie ins Repo, auch nicht die Namen
der ZIP.

- Wochen (league_team_week_stats): nur team_id 9 (= Slot 1, Mapping wie nfl_export.NFL_TEAM_SLOT), 2018–2025,
  game_id = 100000 + Saison. Die Datei ist eine Änderungshistorie: Je Saison und Woche gilt der Stand mit dem jüngsten
  updated_ts (nfl_export.latest: liegt ein Stand mit anderen Werten weniger als 9 h davor, bricht der Import ab), er
  muss week_over = 1 tragen. Regular Season: Punkte, Bank, PA = Differenz der kumulierten total_pts_against, All-Play
  der Woche (breakdown_*), Ergebnis aus matchup_result – es muss zur Änderung von total_wins/total_losses (genau ein
  Spiel) und zu den Punkten passen, total_pts muss um genau die Wochenpunkte wachsen. Playoff-Wochen (die drei Wochen
  danach): nur Punkte und Bank. 2023 W16 führt die Auskunft nur als leeren Platzhalter von vor der Saison (LUECKEN):
  Die Woche fällt weg; trägt sie einmal Werte, bricht der Import ab.
- Letzter Gegner je Saison (int_team): je Saison (Jahr von signupdate) eine Zeile mit oppteamname und winnerflag.
  Annahme: Das ist das Spiel der letzten Playoff-Woche (W17). Gegner über den Teamnamen der Saison in team_seasons.csv;
  die Endplätze beider Teams müssen ein Platzierungsspiel ergeben (1/2 Finale, 3/4, 5/6, 7/8, 9/10), der Sieger laut
  winnerflag muss den besseren Endplatz haben. Punkte nur von Slot 1 (der Gegner fehlt in der Auskunft): Status
  partial, zählt nie für Rekorde.
- Duelle mit Hugh Jass (DUELLE, je W8 2023–2025): Die Punkte des einen sind die PA des anderen, in beiden Richtungen und
  in keiner anderen Woche der Regular Season (gegen hugh_jass_2023_2025.csv aus der Disney-Auskunft). Daraus die drei
  Spiele mit Endstand (Status final) und je W8 der Gegner (Slot 2) in asses_cowboys_2023_2025.csv.
- Prüfungen, Abbruch bei jeder Abweichung: 2018–2022 jede Woche von Slot 1 wie team_weeks.csv (Phase, Punkte, Bank,
  All-Play, Ergebnis) und die PA wie games.csv – übernommen wird nichts; 2023–2025 Σ PF und letzte kumulierte PA wie
  pf/pa, W-L wie w/l in team_seasons.csv; dazu die Duelle und die Endplätze.

Geschrieben werden asses_cowboys_2023_2025.csv und in matchups_hist.csv die Spiele mit Quelle QUELLE (die übrigen
Zeilen bleiben unverändert).

Aufruf: python scripts/nfl_export_slot1.py <zip-oder-ordner> [<zip-oder-ordner> …] [--check]
  --check schreibt nichts und prüft nur, ob die Dateien in data/history der Auskunft entsprechen (Exit-Code 1 sonst).
"""

import argparse
import csv
import io
import sys
import zipfile
from collections import defaultdict
from datetime import date
from decimal import Decimal, InvalidOperation
from pathlib import Path

import espn_fetch as ef
import nfl_export as nx

ImportFehler = nx.ImportFehler

# Datei-Präfix im Export → Positivliste der gelesenen Spalten; sonst öffnet das Skript keine Datei
DATEIEN = {
    "wochen": ("nfl_fantasy_league_team_week_stats_", (
        "game_id", "team_id", "week", "pts", "bench_pts", "matchup_result", "total_wins", "total_losses", "total_pts",
        "total_pts_against", "breakdown_wins", "breakdown_losses", "breakdown_ties", "week_over", "updated_ts")),
    "gegner": ("nfl_fantasy_int_team_", ("teamid", "oppteamname", "winnerflag", "signupdate")),
}
TEAM_ID = 9
SLOT = nx.NFL_TEAM_SLOT[TEAM_ID]                 # 1 = Asse's Cowboys
SAISONS = range(2018, 2026)                      # Umfang der Wochentabelle in dieser Auskunft
VERGLEICH = nx.SAISONS                           # 2018–2022 stehen in team_weeks.csv, nur Vergleich
VERGLEICH_WOCHEN = 82                            # Wochen von Slot 1 2018–2022 (3 × 16 + 2 × 17), steht im Dateikopf
NEU = range(2023, 2026)                          # → asses_cowboys_2023_2025.csv
PO_WOCHEN = 3
TEAMS = 10
# Wochen, die die Auskunft nur als leeren Platzhalter führt (Stand vor der Saison, ohne Punkte, week_over 0)
LUECKEN = {(2023, 16)}
# Duelle mit Hugh Jass 2023–2025 (Notion-DB Matchups, Divisionen über Kreuz: je Saison ein Spiel)
DUELLE = {(2023, 8), (2024, 8), (2025, 8)}
HJ_SLOT = nx.HJ_SLOT

RS, PO = "RS", "PO"
REGULAR = nx.REGULAR
ERGEBNIS = nx.ERGEBNIS
CENT = Decimal("0.01")
# Platzierungsspiel nach dem besseren der beiden Endplätze (Runden wie in matchups_hist.csv und games.csv)
RUNDE = {1: nx.FINAL, 3: nx.PLATZ3, 5: nx.PLATZ5, 7: "Spiel um Platz 7", 9: "Spiel um Platz 9"}
QUELLE = "DSGVO-Auskunft"
FINAL, PARTIAL = "final", "partial"

DATEI = "asses_cowboys_2023_2025.csv"
MATCHUPS_DATEI = "matchups_hist.csv"
SPALTEN = ("season", "week", "phase", "slot", "pts", "bench_pts", "pts_against", "allplay_w", "allplay_l", "allplay_t",
           "opponent_slot", "result")
MATCHUPS = ("season", "week", "round", "slot_a", "slot_b", "pts_a", "pts_b", "winner_slot", "status", "source")
KOPF = (
    "# Umfang: nur Asse's Cowboys (Slot 1) 2023–2025; Regular Season (Phase RS, je 14 Wochen) mit PA, All-Play der Woche",
    "# und Ergebnis, Gegner (opponent_slot) nur je W8 gegen Hugh Jass; Playoff-Wochen 15–17 (Phase PO) nur mit Punkten",
    "# und Bank, ohne Gegner und Ergebnis. 2023 W16 fehlt: Die Auskunft führt die Woche nur als leeren Platzhalter.",
    "# Quelle: zweite DSGVO-Auskunft nfl.com (Export 02.12.2026, Konto von Slot 1), Wochentabelle: je Woche der letzte",
    "# Stand; PA als Differenz der kumulierten Punkte gegen, Ergebnis wie matchup_result und Bilanzänderung.",
    f"# Gegenprobe: 2018–2022 alle {VERGLEICH_WOCHEN} Wochen wie team_weeks.csv; je W8 2023–2025 das Duell mit Hugh Jass",
    "# wie hugh_jass_2023_2025.csv (scripts/nfl_export_slot1.py --check).",
)


# ---------------------------------------------------------------- Lesen

def _passt(name: str, prefix: str, tiefe: int) -> bool:
    """<prefix><Datum>.csv auf oberster Ebene oder höchstens tiefe Ordnerebenen tiefer (ein längeres Präfix einer
    anderen Datei zählt nicht, weil nach dem Präfix nur Ziffern stehen dürfen)."""
    parts = name.replace("\\", "/").split("/")
    base = parts[-1]
    return (len(parts) <= tiefe + 1 and base.startswith(prefix) and base.endswith(".csv")
            and base[len(prefix):-4].isdigit())


def quelltext(quellen: list[Path], prefix: str) -> str:
    """Inhalt der einen Datei <prefix><Datum>.csv über alle Quellen (ZIP: nur dieses Mitglied wird gelesen; Ordner:
    die Datei direkt darin oder einen Ordner tiefer)."""
    hits = []
    for path in quellen:
        if path.is_file() and zipfile.is_zipfile(path):
            with zipfile.ZipFile(path) as z:
                hits += [(path, n) for n in z.namelist() if _passt(n, prefix, 1)]
        elif path.is_dir():
            hits += [(p, None) for p in (*path.glob(f"{prefix}*.csv"), *path.glob(f"*/{prefix}*.csv"))
                     if _passt(p.relative_to(path).as_posix(), prefix, 1)]
        else:
            raise ImportFehler(f"weder ZIP noch Ordner: {path.name}")
    if len(hits) != 1:
        raise ImportFehler(f"{prefix}<Datum>.csv: {len(hits)} Treffer")
    path, member = hits[0]
    if member is None:
        data = path.read_bytes()
    else:
        with zipfile.ZipFile(path) as z:
            data = z.read(member)
    return data.decode("utf-8-sig")


def zeilen(text: str, key: str) -> list[dict]:
    """Zeilen einer Exportdatei, nur mit den Spalten der Positivliste."""
    prefix, columns = DATEIEN[key]
    reader = csv.DictReader(io.StringIO(text))
    missing = [c for c in columns if c not in (reader.fieldnames or [])]
    if missing:
        raise ImportFehler(f"{prefix}: Spalten fehlen: {', '.join(missing)}")
    return [{c: r[c] for c in columns} for r in reader]


def lesen(quellen: list[Path], key: str) -> list[dict]:
    return zeilen(quelltext(quellen, DATEIEN[key][0]), key)


def points(text: str) -> Decimal:
    """Punkte als Decimal; leer, kein Wert oder mehr als zwei Stellen bricht ab (keine stille Rundung)."""
    try:
        value = Decimal(text)
    except InvalidOperation:
        raise ImportFehler(f"kein Punktwert: „{text}“") from None
    if value != value.quantize(CENT):
        raise ImportFehler(f"Punktwert mit mehr als zwei Stellen: {text}")
    return value


def zahl(text: str) -> int:
    if not text.isdigit():
        raise ImportFehler(f"keine Zahl: „{text}“")
    return int(text)


def read_csv(path: Path) -> list[dict]:
    """CSV aus data/history; Kopfzeilen „# …“ (Umfang der Datei) fallen weg."""
    with open(path, encoding="utf-8", newline="") as f:
        return list(csv.DictReader(line for line in f if not line.startswith("#")))


# ---------------------------------------------------------------- Wochen

SCHLUESSEL = ("game_id", "team_id", "week", "updated_ts")


def _werte(r: dict) -> tuple:
    """Die Werte eines Stands (ohne Schlüssel und Zeitstempel) – vergleicht nx.latest, prüft die Lücke."""
    return tuple(r[c] for c in DATEIEN["wochen"][1] if c not in SCHLUESSEL)


def saison_wochen(season: int, versions: dict[int, list[dict]], n_rs: int) -> list[dict]:
    """Wochen einer Saison aus dem jeweils letzten Stand: Regular Season mit PA, All-Play und Ergebnis, danach drei
    Playoff-Wochen nur mit Punkten und Bank. Wochen aus LUECKEN fallen weg."""
    last = n_rs + PO_WOCHEN
    missing = sorted(set(range(1, last + 1)) - set(versions))
    if missing:
        raise ImportFehler(f"{season}: Wochen fehlen: {missing}")
    extra = sorted(set(versions) - set(range(1, last + 1)))
    if extra:
        raise ImportFehler(f"{season}: Wochen nach der letzten Playoff-Woche: {extra}")
    result, before = [], (0, 0, Decimal(0), Decimal(0))
    for week in range(1, last + 1):
        r = nx.latest(versions[week], _werte)
        if (season, week) in LUECKEN:
            if week <= n_rs or any(v not in ("", "0") for v in _werte(r)):
                raise ImportFehler(f"{season} W{week}: Lücke trägt Werte oder liegt in der Regular Season – LUECKEN prüfen")
            continue
        if r["week_over"] != "1":
            raise ImportFehler(f"{season} W{week}: kein finaler Stand")
        row = {"season": season, "week": week, "slot": SLOT, "pts": points(r["pts"]),
               "bench_pts": points(r["bench_pts"])}
        if week <= n_rs:
            now = (zahl(r["total_wins"]), zahl(r["total_losses"]), points(r["total_pts"]),
                   points(r["total_pts_against"]))
            step = (now[0] - before[0], now[1] - before[1])
            if step not in ((1, 0), (0, 1)):
                raise ImportFehler(f"{season} W{week}: Bilanz ändert sich nicht um genau ein Spiel")
            res = ERGEBNIS.get(r["matchup_result"])
            if res != ("W" if step == (1, 0) else "L"):
                raise ImportFehler(f"{season} W{week}: matchup_result passt nicht zur Bilanz")
            if now[2] - before[2] != row["pts"]:
                raise ImportFehler(f"{season} W{week}: kumulierte Punkte passen nicht zu den Wochenpunkten")
            pa = now[3] - before[3]
            if pa < 0:
                raise ImportFehler(f"{season} W{week}: kumulierte PA fällt")
            if res != ("W" if row["pts"] > pa else "L" if row["pts"] < pa else "T"):
                raise ImportFehler(f"{season} W{week}: Ergebnis passt nicht zu den Punkten")
            ap = tuple(zahl(r[k] or "0") for k in ("breakdown_wins", "breakdown_losses", "breakdown_ties"))
            if sum(ap) != TEAMS - 1:
                raise ImportFehler(f"{season} W{week}: All-Play nicht über {TEAMS - 1} Vergleiche")
            row.update(phase=RS, pts_against=pa, allplay_w=ap[0], allplay_l=ap[1], allplay_t=ap[2], opponent_slot=None,
                       result=res)
            before = now
        else:
            if r["matchup_result"] or any(r[k] for k in ("total_wins", "total_losses", "total_pts", "total_pts_against")) \
                    or any(r[k] not in ("", "0") for k in ("breakdown_wins", "breakdown_losses", "breakdown_ties")):
                raise ImportFehler(f"{season} W{week}: Playoff-Woche mit Ergebnis, Bilanz oder All-Play")
            row.update(phase=PO, pts_against=None, allplay_w=None, allplay_l=None, allplay_t=None, opponent_slot=None,
                       result=None)
        result.append(row)
    return result


def alle_wochen(rows: list[dict], rs_games: dict[int, int]) -> dict[int, list[dict]]:
    """Je Saison 2018–2025 die Wochen von Slot 1; nur team_id 9, nur diese Saisons."""
    versions = defaultdict(lambda: defaultdict(list))
    for r in rows:
        if r["team_id"] != str(TEAM_ID):
            raise ImportFehler(f"andere team_id als {TEAM_ID} in der Wochentabelle")
        versions[nx.season_of(r)][zahl(r["week"])].append(r)
    if sorted(versions) != list(SAISONS):
        raise ImportFehler(f"Saisons {sorted(versions)} statt {SAISONS.start}–{SAISONS.stop - 1}")
    return {season: saison_wochen(season, versions[season], rs_games[season]) for season in SAISONS}


# ---------------------------------------------------------------- Prüfung gegen data/history

def cell(value) -> str:
    return nx.cell(value)


def check_vergleich(wochen: dict[int, list[dict]], team_weeks: list[dict], games: list[dict]) -> int:
    """2018–2022: jede Woche von Slot 1 wie team_weeks.csv (Phase, Punkte, Bank, All-Play, Ergebnis), die PA wie
    games.csv. Gibt die Zahl der verglichenen Wochen zurück."""
    tw = {(int(r["season"]), int(r["week"])): r for r in team_weeks if int(r["slot"]) == SLOT}
    pa = {(int(g["season"]), int(g["week"])): Decimal(g["pts_b"] if int(g["slot_a"]) == SLOT else g["pts_a"])
          for g in games if g["round"] == REGULAR and SLOT in (int(g["slot_a"]), int(g["slot_b"]))}
    columns = ("phase", "pts", "bench_pts", "allplay_w", "allplay_l", "allplay_t", "result")
    n = 0
    for season in VERGLEICH:
        mine = {(season, w["week"]): w for w in wochen[season]}
        if set(mine) != {k for k in tw if k[0] == season}:
            raise ImportFehler(f"{season}: andere Wochen als team_weeks.csv")
        for key, w in mine.items():
            if tuple(cell(w[c]) for c in columns) != tuple(tw[key][c] for c in columns):
                raise ImportFehler(f"{season} W{key[1]}: weicht von team_weeks.csv ab")
            if w["phase"] == RS and w["pts_against"] != pa.get(key):
                raise ImportFehler(f"{season} W{key[1]}: PA weicht von games.csv ab")
            n += 1
    return n


def check_saisons(wochen: dict[int, list[dict]], seasons_rows: list[dict]) -> None:
    """2023–2025: Σ PF und Σ PA der Regular Season (= letzte kumulierte PA) wie pf/pa, W-L wie w/l in team_seasons.csv."""
    for season in NEU:
        rs = [w for w in wochen[season] if w["phase"] == RS]
        t = next((r for r in seasons_rows if (int(r["season"]), int(r["slot"])) == (season, SLOT)), None)
        if t is None:
            raise ImportFehler(f"{season}: Slot {SLOT} fehlt in team_seasons.csv")
        got = (sum((w["pts"] for w in rs), Decimal(0)), sum((w["pts_against"] for w in rs), Decimal(0)),
               sum(w["result"] == "W" for w in rs), sum(w["result"] == "L" for w in rs))
        if got != (Decimal(t["pf"]), Decimal(t["pa"]), int(t["w"]), int(t["l"])):
            raise ImportFehler(f"{season}: PF/PA/Bilanz weichen von team_seasons.csv ab")


def game_row(season: int, week: int, round_: str, a: tuple, b: tuple, winner: int, status: str) -> dict:
    """Zeile für matchups_hist.csv; a = (Slot, Punkte) des Siegers, b des Verlierers, Punkte None = fehlen."""
    return {"season": season, "week": week, "round": round_, "slot_a": a[0], "slot_b": b[0], "pts_a": a[1],
            "pts_b": b[1], "winner_slot": winner, "status": status, "source": QUELLE}


def duelle(wochen: dict[int, list[dict]], hj_rows: list[dict]) -> list[dict]:
    """Die Duelle mit Hugh Jass: In den Wochen aus DUELLE sind die Punkte des einen die PA des anderen (beide
    Richtungen), in keiner anderen Woche der Regular Season 2023–2025 auch nur eine Richtung. Daraus die Spiele mit
    Endstand, Sieger zuerst; in diesen Wochen setzt es Hugh Jass als Gegner (opponent_slot)."""
    hj = {(int(r["season"]), int(r["week"])): (Decimal(r["pts"]), Decimal(r["pts_against"]))
          for r in hj_rows if r["phase"] == RS and int(r["season"]) in NEU}
    both, either, games = set(), set(), []
    for season in NEU:
        for w in wochen[season]:
            key = (season, w["week"])
            if w["phase"] != RS:
                continue
            if key not in hj:
                raise ImportFehler(f"{season} W{w['week']}: fehlt in {nx.HJ_DATEI}")
            hj_pts, hj_pa = hj[key]
            fwd, back = w["pts"] == hj_pa, hj_pts == w["pts_against"]
            if fwd or back:
                either.add(key)
            if fwd and back:
                both.add(key)
                w["opponent_slot"] = HJ_SLOT
                mine, theirs = (SLOT, w["pts"]), (HJ_SLOT, hj_pts)
                a, b = (mine, theirs) if w["result"] == "W" else (theirs, mine)
                games.append(game_row(season, w["week"], REGULAR, a, b, a[0], FINAL))
    if both != DUELLE or either != DUELLE:
        raise ImportFehler(f"Duelle mit Hugh Jass: {sorted(either)} statt {sorted(DUELLE)}")
    return games


def letzte_spiele(rows: list[dict], wochen: dict[int, list[dict]], seasons_rows: list[dict],
                  rs_games: dict[int, int]) -> list[dict]:
    """Je Saison 2023–2025 das Spiel der letzten Playoff-Woche aus int_team (Annahme: der dort genannte letzte Gegner
    ist der Gegner in W17). Gegner über den Teamnamen der Saison; Endplätze und winnerflag müssen zusammenpassen.
    Punkte nur von Slot 1, Status partial."""
    names = {(int(r["season"]), int(r["slot"])): r["team_name"] for r in seasons_rows}
    place = {(int(r["season"]), int(r["slot"])): int(r["final_rank"]) for r in seasons_rows}
    by_season = {}
    for r in rows:
        if r["teamid"] != str(TEAM_ID):
            raise ImportFehler(f"andere teamid als {TEAM_ID} in int_team")
        try:
            season = date.fromisoformat(r["signupdate"][:10]).year
        except ValueError:
            raise ImportFehler(f"kein Datum in signupdate: „{r['signupdate']}“") from None
        if season in by_season:
            raise ImportFehler(f"int_team: Saison {season} doppelt")
        by_season[season] = r
    if sorted(by_season) != list(NEU):
        raise ImportFehler(f"int_team: Saisons {sorted(by_season)} statt {NEU.start}–{NEU.stop - 1}")
    games = []
    for season in NEU:
        r = by_season[season]
        hits = [slot for (s, slot), name in names.items() if s == season and name == r["oppteamname"]]
        if len(hits) != 1 or hits[0] == SLOT:
            raise ImportFehler(f"{season}: letzter Gegner nicht eindeutig zuzuordnen ({len(hits)} Treffer)")
        opp, week = hits[0], rs_games[season] + PO_WOCHEN
        mine = next((w for w in wochen[season] if w["week"] == week and w["phase"] == PO), None)
        if mine is None:
            raise ImportFehler(f"{season} W{week}: keine Punkte von Slot {SLOT}")
        p_mine, p_opp = place[(season, SLOT)], place[(season, opp)]
        better = min(p_mine, p_opp)
        if better not in RUNDE or max(p_mine, p_opp) != better + 1:
            raise ImportFehler(f"{season}: Endplätze {p_mine} und {p_opp} ergeben kein Platzierungsspiel")
        if r["winnerflag"] not in ("0", "1"):
            raise ImportFehler(f"{season}: winnerflag „{r['winnerflag']}“")
        if (r["winnerflag"] == "1") != (p_mine < p_opp):
            raise ImportFehler(f"{season}: Sieger laut winnerflag passt nicht zu den Endplätzen")
        mine_side, opp_side = (SLOT, mine["pts"]), (opp, None)
        a, b = (mine_side, opp_side) if p_mine < p_opp else (opp_side, mine_side)
        games.append(game_row(season, week, RUNDE[better], a, b, a[0], PARTIAL))
    return games


# ---------------------------------------------------------------- Schreiben

def to_csv(columns: tuple, rows: list[dict], head: tuple = ()) -> str:
    out = io.StringIO()
    for line in head:
        out.write(line + "\n")
    writer = csv.writer(out, lineterminator="\n")
    writer.writerow(columns)
    for r in rows:
        writer.writerow([cell(r[c]) for c in columns])
    return out.getvalue()


def matchups_text(rows: list[dict], neu: list[dict]) -> str:
    """matchups_hist.csv mit den Spielen dieser Auskunft: Zeilen mit Quelle QUELLE werden ersetzt, die übrigen bleiben
    inhaltlich unverändert; die ganze Datei wird nach Saison, Woche und erstem Slot sortiert (eine von Hand unsortiert
    angehängte Zeile meldet --check deshalb als Abweichung). Ein Spiel, das schon mit anderer Quelle dasteht, bricht ab."""
    def key(r):
        return int(r["season"]), int(r["week"]), frozenset((int(r["slot_a"]), int(r["slot_b"])))
    keep = [r for r in rows if r["source"] != QUELLE]
    doppelt = {key(r) for r in keep} & {key(g) for g in neu}
    if doppelt:
        raise ImportFehler(f"Spiel steht schon in {MATCHUPS_DATEI}: {sorted((s, w) for s, w, _ in doppelt)}")
    merged = keep + [{c: cell(g[c]) for c in MATCHUPS} for g in neu]
    merged.sort(key=lambda r: (int(r["season"]), int(r["week"]), int(r["slot_a"])))
    return to_csv(MATCHUPS, merged)


def build(quellen: list[Path]) -> dict[str, str]:
    """Beide Ausgabedateien als Text (Dateiname → Inhalt); prüft vorher alles, was der Auftrag verlangt."""
    history = ef.REPO_DIR / "data" / "history"
    seasons_rows = read_csv(history / "team_seasons.csv")
    rs_games = {int(r["season"]): int(r["rs_games"]) for r in read_csv(history / "seasons.csv")}
    matchups = read_csv(history / MATCHUPS_DATEI)
    if matchups and tuple(matchups[0]) != MATCHUPS:
        raise ImportFehler(f"{MATCHUPS_DATEI}: andere Spalten als erwartet")

    wochen = alle_wochen(lesen(quellen, "wochen"), rs_games)
    n = check_vergleich(wochen, read_csv(history / "team_weeks.csv"), read_csv(history / "games.csv"))
    if n != VERGLEICH_WOCHEN:
        raise ImportFehler(f"{n} verglichene Wochen 2018–2022 statt {VERGLEICH_WOCHEN} (Dateikopf)")
    check_saisons(wochen, seasons_rows)
    games = duelle(wochen, read_csv(history / nx.HJ_DATEI))
    games += letzte_spiele(lesen(quellen, "gegner"), wochen, seasons_rows, rs_games)
    return {
        DATEI: to_csv(SPALTEN, [w for s in NEU for w in wochen[s]], KOPF),
        MATCHUPS_DATEI: matchups_text(matchups, games),
    }


def main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(description="Zweite DSGVO-Auskunft nfl.com → data/history (Asse's Cowboys 2023–2025)")
    parser.add_argument("quellen", type=Path, nargs="+", help="ZIP der Auskunft oder entpackter Ordner (außerhalb des Repos)")
    parser.add_argument("--check", action="store_true", help="nichts schreiben, nur mit data/history vergleichen")
    args = parser.parse_args(argv)
    try:
        files = build(args.quellen)
    except ImportFehler as e:
        print(f"Abbruch: {e}", file=sys.stderr)
        return 1
    history = ef.REPO_DIR / "data" / "history"
    if args.check:
        stale = [name for name, text in files.items()
                 if not (history / name).exists() or (history / name).read_text(encoding="utf-8") != text]
        print("aktuell" if not stale else f"weicht ab: {', '.join(stale)}")
        return 1 if stale else 0
    for name, text in files.items():
        (history / name).write_text(text, encoding="utf-8", newline="\n")
        rows = sum(1 for line in text.splitlines() if not line.startswith("#")) - 1
        print(f"geschrieben: data/history/{name} ({rows} Zeilen)")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
