"""Power Ranking (Stärke μ) und Playoff-Simulation (Baustein 4).

Beschluss Stephan 28.09.2026 (docs/auftraege/session4_vorbereitung.md §2) mit den Antworten zu Session 4 (Frage 3, 8):
- Stärke μᵢ = (n·PF̄ᵢ + k·Pᵢ)/(n + k), k = 6 (K). Pᵢ kommt aus der Kader-Projektion (compute/players, je Woche
  übergeben); fehlt sie, gilt der Vorjahres-Prior Pᵢ = L̄ + 0,6·(PF/Spiel Vorjahr − L̄ Vorjahr).
- Erwartete All-Play-Quote Eᵢ = 1/(T − 1)·Σⱼ Φ((μᵢ − μⱼ)/(σ√2)) mit dem gepoolten σ (compute.pooled_sigma).
- Rang nach μ; Trend nur zwischen zwei Wochen mit derselben P-Quelle, sonst „neu“ (None).
- Playoff-Simulation: je Lauf μ̃ᵢ ~ N(μᵢ, σ²/(n + k)), dann PF je offene Woche ~ N(μ̃ᵢ + devᵢ,w, σ²); Seeding
  „espn“ (W + 0,5·T, dann PF) oder „liga“ (Regelwerk 2026 v3.7 §8: Top 3 je Division, Seeds nach dem Platz in der
  Division – 1–2 die Divisionssieger, 3/4 die Zweiten, 5/6 die Dritten, jeweils nach Bilanz, dann PF).
- Endplatz (Stufe 4, Session 9): das Feld „liga“ spielt W15–17 aus (play_bracket: Ligaregel §8 mit Runde 1 über Kreuz
  und Neusetzen in Runde 2, Spiele um Platz 5 und 3 nach Stephans Angabe vom 08.12.2026 – nicht in §8 –, Trostrunde
  als Annahme zur ESPN-Mechanik), gespielte Playoff-Spiele zählen wie ESPN sie meldet; daraus Endplatz-Verteilung und
  Draft-Position des Folgejahrs (umgekehrte Endplatzierung, linear, ohne Lotterie), nach W17 die feste Reihenfolge
  (final_places).
- Szenarien (08.12.2026): Bleibt nur noch eine Woche der Regular Season, zählt szenarien alle Ausgänge exakt ab –
  je Team und eigenem Ergebnis, ob Playoffs, Divisionssieg (Bye) und Seed 1 sicher, unmöglich oder offen sind, und
  wovon es abhängt (andere Spiele, bei gleicher Bilanz die Punkte).

Reine Funktionen. σ und die Team-Werte übergibt compute.py (kein Import von compute). Gerechnet wird mit Decimal,
nur Φ und die Simulation intern mit float; alle Ausgaben sind Decimal (gerundet wird erst beim Export).
"""

import csv
import itertools
import math
import random
from collections import Counter
from decimal import Decimal
from pathlib import Path

import espn_fetch as ef
import rawdata
from zahlen import ZERO, dec

K = 6                                    # k = σ²/E[(P − μ)²] mit der Projektion P als Ausgangswert (Kalibrierung
                                         # 29.09.2026: fest für die ganze Saison, Prüfung nur zwischen zwei Saisons)
PRIOR_SHARE = Decimal("0.6")             # Anteil der Vorjahresabweichung vom Ligaschnitt, der im Prior bleibt
RUNS = 10_000                            # Läufe der Playoff-Simulation
SEEDINGS = ("liga", "espn")              # Standard „liga“: Top 3 je Division, Seeds nach dem Platz in der Division
                                         # (Regelwerk 2026 v3.7 §8); „espn“: Top 6 gesamt nach W, dann PF (so setzt
                                         # ESPN ohne Korrektur)
QUELLE_VORJAHR, QUELLE_PROJEKTION = "vorjahr", "projektion"
REDAKTION_DIR = ef.REPO_DIR / "data" / "redaktion"   # freigegebene Kernsätze: power_ranking_<saison>.csv
KERNSATZ_FIELDS = ("woche", "slot", "kernsatz")
# Feldnamen der ESPN-Simulation in mStandings (teams[].currentSimulationResults) – noch an keiner Datei geprüft
ESPN_SIM_FIELDS = {"playoff": ("playoffPct", "playoffPercentage", "playoffPercent"),
                   "division": ("divisionWinPct", "divisionWinPercentage", "divisionPct")}
ESPN_SIM_TOLERANCE = Decimal("0.02")     # relative Abweichung der Summe vom Soll (6 Plätze, 2 Divisionen)
SQRT2 = math.sqrt(2)


def to_dec(value: float) -> Decimal:
    """float-Zwischenergebnis (Φ) als Decimal, auf 9 Stellen gekappt, damit Plattform-Ulps nicht durchschlagen."""
    return dec(round(value, 9))


# ---------------------------------------------------------------- Stärke μ

def league_mean(team_weeks: list[dict], week: int) -> Decimal:
    """L̄(w) = Ø PF aller Team-Wochen bis Woche w."""
    pfs = [r["pf"] for r in team_weeks if r["week"] <= week]
    if not pfs:
        raise ValueError(f"keine Team-Woche bis W{week}")
    return sum(pfs, ZERO) / len(pfs)


def prior_season(rows: list[dict], season: int) -> dict[int, Decimal]:
    """PF/Spiel je Franchise-Slot in der Regular Season `season` aus history/team_seasons: pf/(w + l)."""
    result = {}
    for r in rows:
        if int(r["season"]) != season:
            continue
        games = int(r["w"]) + int(r["l"])
        if games:
            result[int(r["slot"])] = dec(r["pf"]) / games
    return dict(sorted(result.items()))


def prior_p(l_bar: Decimal, pf_prev: dict[int, Decimal], l_bar_prev: Decimal | None, ids) -> dict[int, Decimal]:
    """Vorjahres-Prior Pᵢ = L̄ + 0,6·(PF/Spiel Vorjahr − L̄ Vorjahr); ohne Vorjahreszeile Pᵢ = L̄."""
    return {t: l_bar + PRIOR_SHARE * (pf_prev[t] - l_bar_prev) if t in pf_prev else l_bar for t in ids}


def strength(n: int, pf_mean: Decimal | None, p: Decimal, k: int = K) -> Decimal:
    """μ = (n·PF̄ + k·P)/(n + k); ohne gespieltes Spiel μ = P."""
    return (n * pf_mean + k * p) / (n + k) if n else p


def rank_teams(mu: dict[int, Decimal], pf_per_game: dict[int, Decimal]) -> dict[int, int]:
    """Rang 1…T nach μ; Gleichstand nach PF/Spiel, dann team_id."""
    order = sorted(mu, key=lambda t: (-mu[t], -pf_per_game[t], t))
    return {t: rang for rang, t in enumerate(order, start=1)}


def trend(rang_vorwoche: int | None, rang: int, quelle_vorwoche: str | None, quelle: str) -> int | None:
    """Rang Vorwoche − Rang jetzt (positiv = aufgestiegen); None ohne Vorwoche oder bei Wechsel der P-Quelle („neu“)."""
    if rang_vorwoche is None or quelle_vorwoche != quelle:
        return None
    return rang_vorwoche - rang


def strength_week(team_weeks: list[dict], week: int, ids: list[int], pf_prev: dict[int, Decimal],
                  l_bar_prev: Decimal | None, p_week: dict[int, Decimal] | None = None) -> dict:
    """Stärke aller Teams nach Woche `week`, nur aus den Team-Wochen bis dahin (kein gespeicherter Zwischenstand).

    p_week: P je Team aus der Kader-Projektion dieser Woche; None → Vorjahres-Prior. Ergebnis:
    {"week", "l_bar", "p_quelle", "teams": {team_id: {"n", "pf_mean", "p", "mu", "rang"}}}.
    """
    l_bar = league_mean(team_weeks, week)
    if p_week is None:
        p, quelle = prior_p(l_bar, pf_prev, l_bar_prev, ids), QUELLE_VORJAHR
    else:
        missing = [t for t in ids if t not in p_week]
        if missing:
            raise ValueError(f"Kader-Projektion W{week} ohne P für Team {', '.join(map(str, missing))}")
        p, quelle = {t: dec(p_week[t]) for t in ids}, QUELLE_PROJEKTION
    teams = {}
    for t in ids:
        pfs = [r["pf"] for r in team_weeks if r["team_id"] == t and r["week"] <= week]
        pf_mean = sum(pfs, ZERO) / len(pfs) if pfs else None
        teams[t] = {"n": len(pfs), "pf_mean": pf_mean, "p": p[t], "mu": strength(len(pfs), pf_mean, p[t])}
    ranks = rank_teams({t: v["mu"] for t, v in teams.items()},
                       {t: v["pf_mean"] if v["pf_mean"] is not None else ZERO for t, v in teams.items()})
    for t in ids:
        teams[t]["rang"] = ranks[t]
    return {"week": week, "l_bar": l_bar, "p_quelle": quelle, "teams": teams}


# ---------------------------------------------------------------- Erwartete All-Play-Quote

def phi(x: float) -> float:
    """Standardnormalverteilung Φ(x) = ½·(1 + erf(x/√2))."""
    return 0.5 * (1 + math.erf(x / SQRT2))


def win_probability(mu_a: Decimal, mu_b: Decimal, sigma: Decimal) -> Decimal:
    """Siegchance von a gegen b in einer Woche: Φ((μa − μb)/(σ√2))."""
    return to_dec(phi(float(mu_a - mu_b) / (float(sigma) * SQRT2)))


def expected_allplay(mu: dict[int, Decimal], sigma: Decimal) -> dict[int, Decimal]:
    """Eᵢ = 1/(T − 1)·Σ_{j≠i} Φ((μᵢ − μⱼ)/(σ√2)); Σ Eᵢ = T/2 (bei 10 Teams 5)."""
    ids = sorted(mu)
    s = float(sigma) * SQRT2
    return {i: to_dec(sum(phi(float(mu[i] - mu[j]) / s) for j in ids if j != i) / (len(ids) - 1)) for i in ids}


# ---------------------------------------------------------------- Kernsätze (Redaktion)

def kernsatz_path(season: int) -> Path:
    return REDAKTION_DIR / f"power_ranking_{season}.csv"


def read_kernsaetze(path: Path) -> dict[tuple[int, int], str]:
    """Freigegebene Kernsätze (Spalten woche, slot, kernsatz) als {(woche, slot): Text}; fehlt die Datei → leer.

    Nur Text, keine Wertung durch den Code. Leere Kernsätze zählen nicht; doppelte (woche, slot) sind ein Fehler.
    Fehlermeldungen nennen nur Datei und Zeile, nie den Text (Action-Logs sind öffentlich).
    """
    if not path.exists():
        return {}
    with open(path, encoding="utf-8-sig", newline="") as f:
        reader = csv.DictReader(f)
        missing = [c for c in KERNSATZ_FIELDS if c not in (reader.fieldnames or [])]
        if missing:
            raise ValueError(f"{path.name}: Spalte(n) {', '.join(missing)} fehlen")
        result = {}
        for row in reader:
            text = (row["kernsatz"] or "").strip()
            if not text:
                continue
            try:
                key = (int(row["woche"]), int(row["slot"]))
            except (TypeError, ValueError):
                raise ValueError(f"{path.name}, Zeile {reader.line_num}: woche und slot müssen ganze Zahlen sein") from None
            if key in result:
                raise ValueError(f"{path.name}, Zeile {reader.line_num}: Kernsatz für Woche {key[0]}, Slot {key[1]} doppelt")
            result[key] = text
    return result


# ---------------------------------------------------------------- Playoff-Simulation

def open_games(schedule: list[dict], settings: dict, through: int) -> list[dict]:
    """Offene Paarungen der Regular Season nach Woche `through` aus mMatchupScore.schedule.

    Offen = matchupPeriodId > Periode der Woche through und ≤ matchupPeriodCount (Periode ↔ Woche über
    matchupPeriods). Je Spiel {"id", "period", "weeks", "home", "away"}, sortiert nach Periode und id.
    """
    ss = settings["scheduleSettings"]
    periods = {int(mp): sorted(wks) for mp, wks in ss["matchupPeriods"].items()}
    current = next((mp for mp, wks in periods.items() if through in wks), None)
    if current is None:
        raise ValueError(f"Woche {through} gehört laut mSettings zu keiner Matchup-Periode")
    games = [{"id": m["id"], "period": m["matchupPeriodId"], "weeks": periods[m["matchupPeriodId"]],
              "home": m["home"]["teamId"], "away": m["away"]["teamId"]}
             for m in schedule
             if current < m["matchupPeriodId"] <= ss["matchupPeriodCount"] and m.get("home") and m.get("away")]
    return sorted(games, key=lambda g: (g["period"], g["id"]))


def bye_count(playoff_teams: int) -> int:
    """Freilose der ersten Playoff-Runde: nächste Zweierpotenz ≥ Playoff-Teams minus Playoff-Teams (6 → 2)."""
    return (1 << (playoff_teams - 1).bit_length()) - playoff_teams if playoff_teams > 0 else 0


# ---------------------------------------------------------------- Endplatz: Bracket W15–17 (Stufe 4)
# Ligaregel (Regelwerk 2026 v3.7 §8, Ligaarchiv v3.11; seit 08.12.2026 statt der Annahme „ohne Neusetzen“): sechs
# Playoff-Teams, je Division die besten drei nach Bilanz (W + 0,5·T), Tiebreak Total Points For; Seed 1 = Sieger der
# Regular Season, 2 = der andere Divisionssieger (beide Freilos in der ersten Runde), 3/4 = besserer/schlechterer
# Divisionszweiter, 5/6 = besserer/schlechterer Divisionsdritter (liga_order). Runde 1 (W15) über Kreuz: Zweiter der
# einen Division gegen den Dritten der anderen. Runde 2 (W16) neu gesetzt: Seed 1 gegen den schlechtesten verbliebenen
# Seed, Seed 2 gegen den anderen Sieger. W17: Finale. §8 nennt die Platzierungsspiele nicht; sie gelten nach Stephans
# Angabe (08.12.2026): in W16 die Verlierer der Runde 1 um Platz 5, in W17 die Verlierer der Runde 2 um Platz 3.
# Annahme zur ESPN-Mechanik bleiben die Trostrunde der vier übrigen (Seeds 7–10 nach Stand) als Leiter (nach jeder
# Runde: Sieger 7–8 auf Platz 7, Sieger 9–10 auf 8, Verlierer 7–8 auf 9, Verlierer 9–10 auf 10) und der Gleichstand
# (gewinnt der höhere Seed). ESPN setzt selbst anders (mSettings playoffReseed false), der Commissioner korrigiert von
# Hand – nach W15, W16 und W17 gegen die echten Paarungen prüfen, Abweichungen meldet bracket_warnings.
BRACKET_FIELD, BRACKET_TEAMS, BRACKET_ROUNDS, BRACKET_DIVISIONS = 6, 10, 3, 2
TIE = "T"


def bracket_passt(division: list, playoff_teams: int, rounds: int) -> bool:
    """Passt die Liga zum Bracket der Ligaregel? BRACKET_TEAMS Teams (division = Division je Team) in BRACKET_DIVISIONS
    Divisionen mit je mindestens drei Teams, BRACKET_FIELD Playoff-Teams und BRACKET_ROUNDS Playoff-Wochen."""
    sizes = Counter(division)
    return (len(division) == BRACKET_TEAMS and playoff_teams == BRACKET_FIELD and rounds == BRACKET_ROUNDS
            and len(sizes) == BRACKET_DIVISIONS and min(sizes.values()) >= BRACKET_FIELD // BRACKET_DIVISIONS)


def playoff_weeks(settings: dict) -> list[int]:
    """NFL-Wochen der Playoff-Perioden laut mSettings (Perioden nach matchupPeriodCount), aufsteigend, z. B. [15, 16, 17]."""
    ss = settings["scheduleSettings"]
    return sorted(w for mp, wks in ss["matchupPeriods"].items() if int(mp) > ss["matchupPeriodCount"] for w in wks)


def playoff_games(schedule: list[dict], settings: dict) -> tuple[dict, dict]:
    """Playoff-Spiele aus mMatchupScore.schedule (Stand-Woche): (entschieden, Paarungen).

    entschieden: (Woche, frozenset{Heim, Gast}) → Sieger-team_id laut ESPN-Feld winner (nicht der Punktevergleich,
    Beschluss 8) oder TIE; Paarungen: Woche → Menge der Paarungen mit Gegner, auch offene. Freilose (ohne Gast) fehlen.
    """
    ss = settings["scheduleSettings"]
    week_of = {int(mp): min(wks) for mp, wks in ss["matchupPeriods"].items() if int(mp) > ss["matchupPeriodCount"]}
    decided, pairs = {}, {}
    for m in schedule:
        week = week_of.get(m.get("matchupPeriodId"))
        if week is None or not m.get("home") or not m.get("away"):
            continue
        home, away = m["home"]["teamId"], m["away"]["teamId"]
        key = frozenset((home, away))
        pairs.setdefault(week, set()).add(key)
        winner = {"HOME": home, "AWAY": away, "TIE": TIE}.get(m.get("winner"))
        if winner is not None:
            decided[(week, key)] = winner
    return decided, pairs


def _other(a, b, winner):
    return b if winner == a else a


def play_bracket(seeds: list, game, division) -> list:
    """Endplätze 1–10 nach der Ligaregel oben. seeds = Teams in Seed-Reihenfolge 1–10 (1–6 Playoffs nach liga_order,
    7–10 Trostrunde nach Stand); division[team] = Division des Teams (für Runde 1 über Kreuz); game(runde, a, b) →
    Sieger, Runde 0–2 (W15–17); den Gleichstand entscheidet game nach dem Seed (der höhere gewinnt). Die Aufrufe kommen
    Runde für Runde (trace_bracket verlässt sich darauf)."""
    s = seeds
    rank = {t: i for i, t in enumerate(s)}

    def by_seed(a, b) -> tuple:
        return (a, b) if rank[a] < rank[b] else (b, a)

    def ladder(r: int, lad: list) -> list:
        top, bottom = game(r, lad[0], lad[1]), game(r, lad[2], lad[3])
        return [top, bottom, _other(lad[0], lad[1], top), _other(lad[2], lad[3], bottom)]

    # Runde 1 über Kreuz (Seeds 1–2 Freilos): Seed 3 gegen den Dritten der anderen Division, Seed 4 gegen den übrigen
    # Dritten; Trostrunde 7–8 und 9–10
    opp3 = s[5] if division[s[4]] == division[s[2]] else s[4]
    opp4 = s[4] if opp3 == s[5] else s[5]
    w3, w4 = game(0, s[2], opp3), game(0, s[3], opp4)
    lad = ladder(0, s[6:10])
    # Runde 2 neu gesetzt: Seed 1 gegen den schlechteren Sieger der Runde 1, Seed 2 gegen den besseren; Spiel um Platz 5
    # der Verlierer der Runde 1
    l3, l4 = _other(s[2], opp3, w3), _other(s[3], opp4, w4)
    better, worse = by_seed(w3, w4)
    semi1, semi2 = game(1, s[0], worse), game(1, s[1], better)
    fifth = game(1, *by_seed(l3, l4))
    lad = ladder(1, lad)
    # Runde 3: Finale, Spiel um Platz 3
    lost1, lost2 = _other(s[0], worse, semi1), _other(s[1], better, semi2)
    champ = game(2, *by_seed(semi1, semi2))
    third = game(2, *by_seed(lost1, lost2))
    lad = ladder(2, lad)
    return [champ, _other(semi1, semi2, champ), third, _other(lost1, lost2, third),
            fifth, _other(l3, l4, fifth)] + lad


def trace_bracket(seeds: list, decided: dict, weeks: list[int], division) -> tuple[dict, list | None, list]:
    """Bracket nur aus entschiedenen Spielen (decided wie playoff_games): Paarungen je Woche, soweit sie feststehen
    (bis einschließlich der ersten Runde mit offenem Spiel), Endplätze (None, solange ein Spiel offen ist oder ESPN
    ein Unentschieden meldet) und die Unentschieden [(Woche, a, b)]. division[team] wie in play_bracket."""
    rank = {t: i for i, t in enumerate(seeds)}
    pairs: dict[int, set] = {w: set() for w in weeks}
    state = {"open": len(weeks)}
    ties = []

    def game(r, a, b):
        w = weeks[r]
        if r <= state["open"]:
            pairs[w].add(frozenset((a, b)))
        res = decided.get((w, frozenset((a, b))))
        if res is None:
            state["open"] = min(state["open"], r)
        elif res == TIE:
            ties.append((w, a, b))
        else:
            return res
        return a if rank[a] < rank[b] else b

    places = play_bracket(seeds, game, division)
    known = {w: pairs[w] for i, w in enumerate(weeks) if i <= state["open"] and i < len(weeks)}
    return known, places if state["open"] == len(weeks) and not ties else None, ties


def bracket_warnings(known: dict, espn_pairs: dict, ties: list, gespielt: set | None = None) -> list[str]:
    """Abweichungen der ESPN-Paarungen von der Ligaregel samt Annahme zur Trostrunde (je Woche, die ESPN schon angelegt
    hat) und Unentschieden laut ESPN – beides heißt: prüfen, Stephan fragen (Auftrag Session 9, Schritte 7 und 8).
    gespielt = Wochen mit gewertetem Spiel; für eine Woche ohne (nur wenn gespielt angegeben ist) heißt die Warnung
    „noch kein Spiel gewertet“: Die Paarungen stammen aus dem einmaligen Abruf der Stand-Woche und können ESPNs Vorgabe
    vor der Korrektur des Commissioners sein (Gegenprüfung 08.12.2026). Nur team_ids."""
    fmt = lambda ps: ", ".join("–".join(map(str, sorted(p))) for p in sorted(ps, key=sorted))  # noqa: E731
    out = [f"Playoffs W{w}: Paarungen laut ESPN ({fmt(espn_pairs[w])}) weichen von der Ligaregel mit der Annahme zur "
           f"Trostrunde ({fmt(rule)}) ab – "
           + ("noch kein Spiel gewertet: Stand des Abrufs der Stand-Woche, vielleicht ESPNs Vorgabe vor der Korrektur "
              "des Commissioners; die Rechnung bleibt bei der Ligaregel, ESPN live prüfen"
              if gespielt is not None and w not in gespielt else
              "Paarungen und Annahme prüfen (CLAUDE.md, Playoff-Simulation), Stephan fragen")
           for w, rule in sorted(known.items()) if w in espn_pairs and espn_pairs[w] != rule]
    out += [f"Playoffs W{w}: ESPN meldet ein Unentschieden zwischen Team {a} und Team {b} – Endplatz offen, Stephan fragen"
            for w, a, b in ties]
    return out


def liga_order(order: list, division: list, playoff_teams: int) -> tuple[list, list]:
    """Seeding „liga“ (Regelwerk 2026 v3.7 §8) aus der Rangfolge order (bester zuerst nach Bilanz W + 0,5·T, dann PF;
    Einträge sind Indizes oder team_ids, division[i] die Division): je Division die besten playoff_teams/Divisionen,
    gesetzt nach dem Platz in der Division – erst die Divisionssieger, dann die Zweiten, dann die Dritten, je Platz nach
    Stand (Seed 1 ist so der Sieger der Regular Season); fehlen Plätze (Division zu klein), aufgefüllt nach Stand –
    danach alle übrigen nach Stand (Trostrunde). Rückgabe (alle Teams in Seed-Reihenfolge, Divisionssieger)."""
    divisions = sorted(set(division[i] for i in order))
    per_division = playoff_teams // len(divisions) if divisions else 0
    place, seen = {}, Counter()
    for i in order:
        place[i] = seen[division[i]]
        seen[division[i]] += 1
    liga = sorted((i for i in order if place[i] < per_division), key=place.__getitem__)   # stabil: je Platz nach Stand
    winners = [i for i in order if place[i] == 0]
    liga += [i for i in order if i not in liga][:max(0, playoff_teams - len(liga))]      # falls Divisionen zu klein
    return liga + [i for i in order if i not in liga], winners


def simulate(teams: list[dict], games: list[dict], mu: dict[int, Decimal], sigma: Decimal,
             p_dev: dict[int, dict[int, Decimal]] | None = None, runs: int = RUNS, seed: int = 0,
             playoff_teams: int = 6, k: int = K, bracket: dict | None = None) -> dict:
    """Playoff-Simulation (Beschluss §2); beide Seedings werten dieselben Läufe aus.

    teams: Zeilen mit team_id, division, games, w, t, pf (Stand nach Woche N); games: open_games; mu: μ je Team.
    Je Lauf μ̃ᵢ ~ N(μᵢ, σ²/(nᵢ + k)), dann je offene Woche w PFᵢ,w ~ N(μ̃ᵢ + devᵢ,w, σ²), devᵢ,w aus p_dev (sonst 0).
    Mehr PF gewinnt, gleich = T. Stand = (W + 0,5·T, PF). „liga“ (Regelwerk 2026 v3.7 §8, liga_order; der Commissioner
    setzt nach W14 von Hand, weil ESPN anders setzt): je Division die besten playoff_teams/Divisionen (6/2 = 3), gesetzt
    nach dem Platz in der Division (Divisionssieger auf Seed 1–2, Zweite auf 3–4, Dritte auf 5–6, je Platz nach Stand);
    „espn“: die besten playoff_teams nach Stand. Byes = Seeds 1…bye_count.
    Ausgabe je Seeding und Team: playoff, division, bye (Anteile 0–1), restsiege (Ø W + 0,5·T in den offenen
    Spielen), seeds (Anteil je Seed 1…playoff_teams) – als Decimal, exakt aus den Zählern. „liga“ trägt dazu je Team
    mit offenem Spiel naechstes = {"woche", "gegner", "p_sieg", "sieg", "niederlage"}: Anteil der Läufe, in denen das
    Team sein nächstes Spiel gewinnt, und Playoff-, Divisions- und Seed-1-Anteil unter den Läufen mit Sieg bzw.
    Niederlage (Unentschieden zählen nicht; ohne Lauf im Zweig None) – dieselben Läufe, kein eigener Zufall.
    Endplatz (Stufe 4): bracket = {"weeks": Playoff-Wochen, "entschieden": playoff_games[0]}; passt die Liga zum Bracket
    (bracket_passt), spielt jeder Lauf das Feld „liga“ nach play_bracket aus: entschiedene Spiele zählen wie ESPN sie
    meldet (TIE: höherer Seed), offene mit PF ~ N(μ̃ + dev, σ²) aus einem eigenen Zufallsstrom (die Läufe der Regular
    Season bleiben gleich). „liga“ trägt dann zusätzlich endplatz (Anteil je Platz 1–10), pick (erwartete Draft-Position
    des Folgejahrs = Ø (11 − Endplatz)), pick1 (Anteil Endplatz 10) und pick_top3 (Anteil Endplatz 8–10); „espn“
    bekommt keine Endplatz-Verteilung.
    """
    if runs < 1:
        raise ValueError("runs muss mindestens 1 sein")
    ids = sorted(t["team_id"] for t in teams)
    idx = {t: i for i, t in enumerate(ids)}
    by_id = {t["team_id"]: t for t in teams}
    size = len(ids)
    s = float(sigma)
    mu0 = [float(mu[t]) for t in ids]
    sd_mu = [s / math.sqrt(by_id[t]["games"] + k) for t in ids]
    half_wins0 = [2 * by_id[t]["w"] + by_id[t]["t"] for t in ids]      # halbe Siege: W zählt 2, T zählt 1
    pf0 = [float(by_id[t]["pf"]) for t in ids]
    division = [by_id[t]["division"] for t in ids]
    dev = p_dev or {}
    plan = [(idx[g["home"]], idx[g["away"]],
             [(float(dev.get(g["home"], {}).get(w, 0)), float(dev.get(g["away"], {}).get(w, 0))) for w in g["weeks"]])
            for g in games]
    byes = bye_count(playoff_teams)
    # nächstes Spiel je Team (erstes offenes nach Periode): Ergebnis je Lauf für die bedingten Anteile („naechstes“)
    first_of_game = [[] for _ in plan]
    next_game = {}
    for gi, g in enumerate(games):
        for i, home in ((idx[g["home"]], True), (idx[g["away"]], False)):
            if i not in next_game:
                next_game[i] = (gi, home)
                first_of_game[gi].append((i, home))
    branch_counts = {i: {res: [0, 0, 0, 0] for res in ("sieg", "niederlage")} for i in next_game}  # n, PO, Div, S1
    # Endplatz (Stufe 4): nur wenn die Liga zum Bracket passt; eigener Zufallsstrom für die Playoff-Wochen
    with_bracket = bracket is not None and bracket_passt(division, playoff_teams, len(bracket["weeks"]))
    if with_bracket:
        b_weeks, decided = bracket["weeks"], bracket["entschieden"]
        b_gauss = random.Random(seed * 1000 + 17).gauss
        b_dev = [[float(dev.get(t, {}).get(w, 0)) for w in b_weeks] for t in ids]
        place_counts = [[0] * size for _ in ids]

    rng = random.Random(seed)
    gauss = rng.gauss
    half_wins_sum = [0] * size
    division_wins = [0] * size
    seed_counts = {name: [[0] * playoff_teams for _ in ids] for name in SEEDINGS}
    for _ in range(runs):
        mt = [gauss(m, sd) for m, sd in zip(mu0, sd_mu)]
        hw, pf = half_wins0[:], pf0[:]
        branch = {}
        for gi, (h, a, devs) in enumerate(plan):
            ph = pa = 0.0
            for dh, da in devs:
                ph += gauss(mt[h] + dh, s)
                pa += gauss(mt[a] + da, s)
            pf[h] += ph
            pf[a] += pa
            if ph > pa:
                hw[h] += 2
            elif pa > ph:
                hw[a] += 2
            else:
                hw[h] += 1
                hw[a] += 1
            for i, home in first_of_game[gi]:
                if ph != pa:
                    branch[i] = "sieg" if (ph > pa) == home else "niederlage"
        order = sorted(range(size), key=lambda i: (hw[i], pf[i]), reverse=True)  # stabil: Gleichstand nach team_id
        liga, winners = liga_order(order, division, playoff_teams)
        for i in winners:
            division_wins[i] += 1
        seeded = {"liga": liga[:playoff_teams], "espn": order[:playoff_teams]}
        for name in SEEDINGS:
            counts = seed_counts[name]
            for pos, i in enumerate(seeded[name]):
                counts[i][pos] += 1
        for i in range(size):
            half_wins_sum[i] += hw[i]
        if branch:
            playoff_set, winner_set = set(seeded["liga"]), set(winners)
            for i, res in branch.items():
                c = branch_counts[i][res]
                c[0] += 1
                c[1] += i in playoff_set
                c[2] += i in winner_set
                c[3] += bool(seeded["liga"]) and seeded["liga"][0] == i
        if with_bracket:
            rank = {i: r for r, i in enumerate(liga)}

            def game(r, a, b, rank=rank, mt=mt):
                res = decided.get((b_weeks[r], frozenset((ids[a], ids[b]))))
                if res is not None and res != TIE:
                    return a if res == ids[a] else b
                if res is None:   # offen: simulieren
                    pa, pb = b_gauss(mt[a] + b_dev[a][r], s), b_gauss(mt[b] + b_dev[b][r], s)
                    if pa != pb:
                        return a if pa > pb else b
                return a if rank[a] < rank[b] else b   # Gleichstand (auch TIE laut ESPN): höherer Seed

            for place, i in enumerate(play_bracket(liga, game, division)):
                place_counts[i][place] += 1

    def share(count: int) -> Decimal:
        return Decimal(count) / runs

    def naechstes(i: int) -> dict:
        gi, home = next_game[i]
        g = games[gi]
        cnt = branch_counts[i]
        n = cnt["sieg"][0] + cnt["niederlage"][0]
        return {"woche": g["weeks"][0], "gegner": g["away"] if home else g["home"],
                "p_sieg": Decimal(cnt["sieg"][0]) / n if n else None,
                **{res: {"playoff": Decimal(c[1]) / c[0], "division": Decimal(c[2]) / c[0],
                         "seed1": Decimal(c[3]) / c[0]} if c[0] else None for res, c in cnt.items()}}

    result = {}
    for name in SEEDINGS:
        result[name] = {}
        for i, t in enumerate(ids):
            counts = seed_counts[name][i]
            result[name][t] = {
                "playoff": share(sum(counts)), "division": share(division_wins[i]), "bye": share(sum(counts[:byes])),
                "restsiege": Decimal(half_wins_sum[i] - runs * half_wins0[i]) / (2 * runs),
                "seeds": [share(c) for c in counts],
            }
            if name == "liga" and i in next_game:
                result[name][t]["naechstes"] = naechstes(i)
            if with_bracket and name == "liga":
                places = place_counts[i]
                result[name][t].update(
                    endplatz=[share(c) for c in places],
                    pick=Decimal(sum(c * (size - p) for p, c in enumerate(places))) / runs,   # Pick = 11 − Endplatz
                    pick1=share(places[-1]), pick_top3=share(sum(places[-3:])))
    return result


# ---------------------------------------------------------------- Szenarien der letzten Woche (08.12.2026)
# Bleibt von der Regular Season nur eine Periode, in der jedes Team genau einmal spielt, zählt szenarien alle Ausgänge
# exakt ab (ohne Unentschieden): je Kombination der Sieger die möglichen Seedings „liga“ (Regel wie liga_order, eigene
# Aufzählung in tops/tiers; test_szenarien_gegen_zufallspunkte vergleicht beide). Die Punkte der
# Woche sind dabei frei – jede reelle Zahl, nur hat der Sieger mehr als der Verlierer; bei gleicher Bilanz entscheiden
# die Total Points For. Ob eine Reihenfolge zu den Siegern passt, ist ein System strikter Differenz-Ungleichungen in den
# Wochenpunkten (_loesung, Bellman–Ford). „Möglich“ heißt deshalb rechnerisch möglich, auch bei großem Rückstand –
# den zeigt der Abstand der PF vor der Woche, die Chance laut Simulation steht in sim.liga[t]["naechstes"].
SZENARIO_ZIELE = ("playoff", "division", "seed1")   # Playoffs, Divisionssieg (bei 6 aus 2 Divisionen = Freilos), Seed 1
SZENARIO_GRENZE = 200_000                # Obergrenze der Prüfungen je Aufruf; darüber keine Szenarien (None)


class _ZuViele(Exception):
    pass


def _loesung(n: int, edges: list) -> list | None:
    """Werte x₀…xₙ₋₁ mit x_v − x_u < w je Kante (u, v, w, 1) bzw. ≤ w je Kante (u, v, w, 0), oder None, wenn es keine
    gibt. Bellman–Ford von einer gedachten Quelle (Abstand 0 zu allen) mit lexikographischen Gewichten (w, −1) für
    strikte Kanten (w − ε): unlösbar genau dann, wenn ein Kreis Σ w < 0 hat oder Σ w = 0 mit einer strikten Kante.
    Ergebnis je Knoten (d, e) für x = d + e·ε mit hinreichend kleinem ε > 0."""
    dist = [(ZERO, 0)] * n
    for _ in range(n + 1):
        changed = False
        for u, v, w, strict in edges:
            cand = (dist[u][0] + w, dist[u][1] - strict)
            if cand < dist[v]:
                dist[v] = cand
                changed = True
        if not changed:
            return dist
    return None


def _orders(group: list, hw: dict):
    """Alle Reihenfolgen von group, in denen die Bilanz (halbe Siege hw) nicht steigt."""
    blocks = {}
    for t in group:
        blocks.setdefault(hw[t], []).append(t)
    for parts in itertools.product(*(itertools.permutations(blocks[h]) for h in sorted(blocks, reverse=True))):
        yield [t for part in parts for t in part]


def _dnf(target: set, allowed: set, n_vars: int) -> list[tuple]:
    """Kürzeste ODER-Liste von UND-Bedingungen über n_vars Spiele (Belegung = Tupel von Bits, Bedingung = Tupel mit
    0, 1 oder None), die jede Belegung in target abdeckt und keine außerhalb von allowed: Primimplikanten, dann eine
    kleinste Überdeckung (vollständig gesucht; Bedingungen dürfen sich überschneiden) mit möglichst wenigen Bedingungen
    und Literalen. [()]-artig: eine Bedingung nur aus None = immer."""
    if not target:
        return []

    def cover(term):
        return frozenset(a for a in itertools.product((0, 1), repeat=n_vars)
                         if all(b is None or a[i] == b for i, b in enumerate(term)))

    terms = {term: cover(term) for term in itertools.product((0, 1, None), repeat=n_vars)}
    valid = {term for term, cov in terms.items() if cov <= allowed and cov & target}
    primes = [term for term in valid
              if not any(term[:i] + (None,) + term[i + 1:] in valid for i, b in enumerate(term) if b is not None)]
    literals = lambda sel: sum(b is not None for term in sel for b in term)  # noqa: E731
    best: list = []

    def search(uncovered: frozenset, chosen: list):
        nonlocal best
        if best and (len(chosen), literals(chosen)) >= (len(best), literals(best)):
            return
        if not uncovered:
            best = list(chosen)
            return
        x = min(uncovered)
        candidates = sorted((p for p in primes if x in terms[p]),
                            key=lambda p: (-len(terms[p] & uncovered), -p.count(None), [2 if b is None else b for b in p]))
        for term in candidates:
            search(uncovered - terms[term], chosen + [term])

    search(frozenset(target), [])
    return sorted(best, key=lambda term: (sum(b is not None for b in term), [2 if b is None else b for b in term]))


def szenarien(teams: list[dict], games: list[dict], playoff_teams: int) -> dict | None:
    """Szenarien der letzten offenen Woche der Regular Season (siehe oben).

    teams: compute_teams-Zeilen (team_id, division, w, t, pf); games: open_games. Nur wenn alle offenen Spiele in einer
    Periode liegen, jedes Team genau einmal spielt und die Divisionen zum Seeding passen (playoff_teams durch die Zahl der
    Divisionen teilbar, jede Division mindestens so groß wie ihre Playoff-Plätze), sonst None (auch, wenn es mehr als
    SZENARIO_GRENZE Prüfungen bräuchte).
    Ergebnis {"woche", "spiele": [{"id", "home", "away"}], "teams": [{"team_id", "gegner", "heim", "ziele": {Ziel:
    Status}, "seeds", "sieg": Zweig, "niederlage": Zweig}]}, Zweig = {"seeds", Ziel: {"status", "wege", "punkte",
    "gegen"}}; Status ja (sicher), nein (unmöglich) oder offen; seeds = mögliche Seeds aufsteigend, 0 = draußen.
    wege (nur bei offen): Bedingungen, unter denen das Ziel sicher ist; punkte: Bedingungen, unter denen die Punkte
    entscheiden (gelesen nach den wegen, „sonst“, und dürfen deren Ausgänge mit abdecken); beide als ODER-Liste von
    UND-Listen [Sieger, Verlierer] der anderen Spiele, die leere UND-Liste heißt „in jedem Fall“. gegen: Teams mit
    gleicher Bilanz, an deren PF-Vergleich mit dem Team das Ziel in einem offenen Ausgang hängt (für Playoffs und
    Division aus der eigenen Division), mit abstand = PF des Teams − PF des anderen vor der Woche.
    """
    if not games or len({g["period"] for g in games}) != 1:
        return None
    ids = sorted(t["team_id"] for t in teams)
    by_id = {t["team_id"]: t for t in teams}
    played = Counter(t for g in games for t in (g["home"], g["away"]))
    if sorted(played) != ids or set(played.values()) != {1}:
        return None
    divisions = sorted({by_id[t]["division"] for t in ids})
    members = {d: [t for t in ids if by_id[t]["division"] == d] for d in divisions}
    k = playoff_teams // len(divisions)
    if k < 1 or playoff_teams % len(divisions) or min(len(m) for m in members.values()) < k:
        return None
    node = {t: i for i, t in enumerate(ids)}
    pf = {t: by_id[t]["pf"] for t in ids}
    hw0 = {t: 2 * by_id[t]["w"] + by_id[t]["t"] for t in ids}
    budget = [SZENARIO_GRENZE]

    def ok(edges: list) -> bool:
        budget[0] -= 1
        if budget[0] < 0:
            raise _ZuViele
        return _loesung(len(ids), edges) is not None

    def above(a, b):   # a vor b bei gleicher Bilanz: PF_a + s_a > PF_b + s_b ⇔ s_b − s_a < PF_a − PF_b
        return node[a], node[b], pf[a] - pf[b], 1

    def tops(d, hw, base) -> list:
        """Die möglichen besten k der Division d in Reihenfolge, je mit den Kanten, die sie verlangen."""
        out = []

        def rec(seq, rem, edges):
            if len(seq) == k:
                out.append((seq, edges))
                return
            best = max(hw[t] for t in rem)
            for c in (t for t in rem if hw[t] == best):
                extra = [above(c, r) for r in rem if r != c and hw[r] == best]
                if extra and not ok(base + edges + extra):
                    continue
                rec(seq + [c], [r for r in rem if r != c], edges + extra)
        rec([], members[d], [])
        return out

    def seedings(hw, base) -> set:
        found = set()
        for combo in itertools.product(*(tops(d, hw, base) for d in divisions)):
            edges = base + [e for _, es in combo for e in es]
            if len(combo) > 1 and any(es for _, es in combo) and not ok(edges):
                continue

            def tiers(j, edges, seeds):
                if j == k:
                    found.add(tuple(seeds))
                    return
                for perm in _orders([seq[j] for seq, _ in combo], hw):
                    extra = [above(a, b) for a, b in zip(perm, perm[1:]) if hw[a] == hw[b]]
                    if extra and not ok(edges + extra):
                        continue
                    tiers(j + 1, edges + extra, seeds + perm)
            tiers(0, edges, [])
        return found

    m = len(games)

    def winners_of(mask):   # Bit j = 1: Heimteam von Spiel j gewinnt
        return [(g["home"], g["away"]) if mask >> j & 1 else (g["away"], g["home"]) for j, g in enumerate(games)]

    def setup(mask):
        hw = dict(hw0)
        for w, _ in winners_of(mask):
            hw[w] += 2
        return hw, [(node[w], node[l], ZERO, 1) for w, l in winners_of(mask)]   # s_l − s_w < 0

    n_div = len(divisions)
    reached = {"playoff": lambda t, out: t in out, "division": lambda t, out: t in out[:n_div],
               "seed1": lambda t, out: out[0] == t}

    def ziel_item(t, ziel, masks, others, outcomes) -> dict:
        status = {}
        for mask in masks:
            hits = {reached[ziel](t, out) for out in outcomes[mask]}
            status[mask] = "ja" if hits == {True} else "nein" if hits == {False} else "offen"
        values = set(status.values())
        item = {"status": next(iter(values)) if len(values) == 1 else "offen"}
        if item["status"] != "offen":
            return item

        def literals(term):   # Bit 1: Heimteam gewinnt
            return [[games[j]["home"], games[j]["away"]] if b else [games[j]["away"], games[j]["home"]]
                    for j, b in zip(others, term) if b is not None]
        sub = {mask: tuple(mask >> j & 1 for j in others) for mask in masks}
        ja = {sub[mask] for mask, s in status.items() if s == "ja"}
        offen = {sub[mask] for mask, s in status.items() if s == "offen"}
        item["wege"] = [literals(term) for term in _dnf(ja, ja, len(others))]
        item["punkte"] = [literals(term) for term in _dnf(offen, ja | offen, len(others))]
        gegen = set()
        for mask in (mk for mk, s in status.items() if s == "offen"):
            hw, base = setup(mask)
            # x zählt nur, wenn genau am PF-Vergleich mit x das Ziel hängt: Von den übrigen Teams gleicher Bilanz liegen
            # gerade so viele vor t, wie Platz ist (frei), und beide Reihenfolgen von t und x sind dabei machbar. Ein Team,
            # das nur zusammen mit einem anderen vorbeizieht, entscheidet nie allein (Gegenprüfung 08.12.2026).
            bereich = [x for x in ids if ziel == "seed1" or by_id[x]["division"] == by_id[t]["division"]]
            gleich = [x for x in bereich if x != t and hw[x] == hw[t]]
            frei = (k - 1 if ziel == "playoff" else 0) - sum(hw[x] > hw[t] for x in bereich)
            for x in gleich:
                if x in gegen or frei < 0:
                    continue
                rest = [y for y in gleich if y != x]
                for vor in itertools.combinations(rest, frei):
                    fix = [above(y, t) for y in vor] + [above(t, y) for y in rest if y not in vor]
                    if ok(base + fix + [above(t, x)]) and ok(base + fix + [above(x, t)]):
                        gegen.add(x)
                        break
        item["gegen"] = sorted(({"team_id": x, "abstand": pf[t] - pf[x]} for x in gegen),
                               key=lambda g: (g["abstand"], g["team_id"]))
        return item

    try:
        outcomes = {mask: seedings(*setup(mask)) for mask in range(1 << m)}
        result = []
        for t in ids:
            gi = next(j for j, g in enumerate(games) if t in (g["home"], g["away"]))
            home = games[gi]["home"] == t
            others = [j for j in range(m) if j != gi]
            entry = {"team_id": t, "gegner": games[gi]["away"] if home else games[gi]["home"], "heim": home}
            for res in ("sieg", "niederlage"):
                bit = 1 if (res == "sieg") == home else 0
                masks = [mask for mask in range(1 << m) if (mask >> gi & 1) == bit]
                entry[res] = {"seeds": sorted({out.index(t) + 1 if t in out else 0
                                               for mask in masks for out in outcomes[mask]})}
                entry[res].update({ziel: ziel_item(t, ziel, masks, others, outcomes) for ziel in SZENARIO_ZIELE})
            status = {z: {entry[res][z]["status"] for res in ("sieg", "niederlage")} for z in SZENARIO_ZIELE}
            entry["ziele"] = {z: next(iter(s)) if len(s) == 1 else "offen" for z, s in status.items()}
            entry["seeds"] = sorted(set(entry["sieg"]["seeds"]) | set(entry["niederlage"]["seeds"]))
            result.append(entry)
    except _ZuViele:
        return None
    return {"woche": games[0]["weeks"][0], "spiele": [{"id": g["id"], "home": g["home"], "away": g["away"]}
                                                      for g in games], "teams": result}


# ---------------------------------------------------------------- ESPN-Vergleich

def espn_simulation(ssn: rawdata.Season) -> dict[int, dict] | None:
    """ESPN-Playoff-Simulation aus mStandings (teams[].currentSimulationResults), nur zum Vergleich.

    Die Feldnamen sind noch an keiner echten Datei geprüft (mStandings gibt es erst ab dem Wochenabruf W3). Gelesen
    werden playoffPct und divisionWinPct (samt Varianten in ESPN_SIM_FIELDS). Ob ESPN Anteile oder Prozent liefert,
    entscheidet die Summe: Σ Playoff = Playoff-Plätze (Anteil) bzw. 100 × Plätze (Prozent), ebenso Σ Division =
    Zahl der Divisionen. Passt die Struktur nicht, ist das Ergebnis None; eine unstimmige Division-Summe gibt
    division None. Ausgabe je Team: {"playoff", "division"} als Anteil 0–1 (Decimal), sortiert nach team_id.
    """
    try:
        data = ssn.standings()
        ss = ssn.settings()["scheduleSettings"]
        expected = {"playoff": Decimal(ss["playoffTeamCount"]), "division": Decimal(len(ss["divisions"]))}
    except (ef.FetchError, KeyError, TypeError):
        return None
    if not isinstance(data, dict) or not isinstance(data.get("teams"), list) or not data["teams"]:
        return None
    values: dict[str, dict[int, Decimal]] = {"playoff": {}, "division": {}}
    for team in data["teams"]:
        sim = team.get("currentSimulationResults") if isinstance(team, dict) else None
        tid = team.get("id") if isinstance(team, dict) else None
        if not isinstance(sim, dict) or not isinstance(tid, int) or isinstance(tid, bool):
            return None
        for field, names in ESPN_SIM_FIELDS.items():
            raw = next((sim[n] for n in names if n in sim), None)
            if isinstance(raw, (int, float)) and not isinstance(raw, bool):
                values[field][tid] = dec(raw)
    scaled = {}
    for field, per_team in values.items():
        scaled[field] = None
        if len(per_team) != len(data["teams"]):
            continue
        total = sum(per_team.values(), ZERO)
        for factor in (Decimal(1), Decimal(100)):
            target = expected[field] * factor
            if target and abs(total - target) <= ESPN_SIM_TOLERANCE * target:
                scaled[field] = {t: v / factor for t, v in per_team.items()}
                break
    if scaled["playoff"] is None:
        return None
    return {t: {"playoff": scaled["playoff"][t],
                "division": scaled["division"][t] if scaled["division"] is not None else None}
            for t in sorted(scaled["playoff"])}


# ---------------------------------------------------------------- Einstieg

def espn_ranks(teams: list[dict]) -> dict[int, int] | None:
    """Endplatz laut ESPN aus mTeam: rankFinal (Handkorrektur des Commissioners), sonst rankCalculatedFinal – nur wenn
    alle Teams einen Wert über 0 haben (bis zum Saisonende stehen beide auf 0), sonst None."""
    ranks = {t["id"]: t.get("rankFinal") or t.get("rankCalculatedFinal") for t in teams}
    return ranks if ranks and all(isinstance(r, int) and r > 0 for r in ranks.values()) else None


def final_places(teams: list[dict], settings: dict, decided: dict, espn_pairs: dict,
                 espn_rank: dict[int, int] | None = None) -> dict:
    """Endplatz aus den Ergebnissen (Stufe 4, Schritt 8), nur bei abgeschlossener Regular Season: Seeding „liga“ aus der
    Schlusstabelle (W + 0,5·T, dann PF, Gleichstand nach team_id wie in simulate), Bracket nach play_bracket mit den
    entschiedenen Spielen.

    abweichung = Wochen mit gewertetem Spiel, in denen ESPN anders paart als die Ligaregel (samt Annahme zur
    Trostrunde), oder Wochen, in denen ESPN ein Unentschieden meldet (bracket_warnings), dazu die letzte Playoff-Woche,
    wenn der Endplatz laut ESPN (espn_ranks) von dem nach der Ligaregel abweicht. Eine Runde ohne gewertetes Spiel zählt
    nicht: Ihre Paarungen stammen aus dem einmaligen Abruf der Stand-Woche und können ESPNs Vorgabe vor der Korrektur
    des Commissioners sein; kein echtes Spiel zählt dann in einer falschen Rolle, es bleibt bei der Warnung
    (Gegenprüfung 08.12.2026). fest = team_ids in Endplatz-
    Reihenfolge 1–10, sobald alle Spiele entschieden sind und es keine Abweichung gibt (Befund Gegenprüfung 01.10.2026:
    eine Reihenfolge, die das Rechenwerk selbst als ungeprüft meldet, ist keine Tatsache), sonst None; draft = Draft-
    Reihenfolge des Folgejahrs (Pick 1 = Endplatz 10, linear, ohne Lotterie, ohne getauschte Picks) oder None;
    espn_bestaetigt = True/False nach dem Abgleich mit espn_rank, None ohne ESPN-Endplatz; warnungen für den Lauf."""
    weeks = playoff_weeks(settings)
    playoff_teams = settings["scheduleSettings"]["playoffTeamCount"]
    ids = sorted(t["team_id"] for t in teams)
    by_id = {t["team_id"]: t for t in teams}
    division = {t: by_id[t]["division"] for t in ids}
    if not bracket_passt(list(division.values()), playoff_teams, len(weeks)):
        return {"fest": None, "draft": None, "abweichung": [], "espn_bestaetigt": None, "warnungen": []}
    order = sorted(ids, key=lambda t: (2 * by_id[t]["w"] + by_id[t]["t"], by_id[t]["pf"]), reverse=True)
    liga, _ = liga_order(order, division, playoff_teams)
    known, places, ties = trace_bracket(liga, decided, weeks, division)
    gespielt = {w for w, _ in decided}
    warnungen = bracket_warnings(known, espn_pairs, ties, gespielt)
    abweichung = ({w for w, rule in known.items() if w in gespielt and w in espn_pairs and espn_pairs[w] != rule}
                  | {w for w, _, _ in ties})
    bestaetigt = None
    if places and espn_rank:
        bestaetigt = all(espn_rank.get(t) == place for place, t in enumerate(places, start=1))
        if not bestaetigt:
            abweichung.add(weeks[-1])
            warnungen.append("Endplatz laut ESPN (rankFinal/rankCalculatedFinal) weicht von der Rechnung nach der "
                             "Ligaregel ab – keine feste Draft-Reihenfolge, Regel und Annahme prüfen, Stephan fragen")
    ok = places is not None and not abweichung
    return {"fest": places if ok else None, "draft": places[::-1] if ok else None, "abweichung": sorted(abweichung),
            "espn_bestaetigt": bestaetigt, "warnungen": warnungen}


def compute_power_ranking(ssn: rawdata.Season, weeks: list[int], team_weeks: list[dict], teams: list[dict],
                          sigma: Decimal, p_by_week: dict[int, dict[int, Decimal]] | None = None,
                          p_dev: dict[int, dict[int, Decimal]] | None = None, runs: int = RUNS,
                          stand: rawdata.Season | None = None) -> dict:
    """Power Ranking nach Woche N = weeks[-1] mit Wochenreihe 1…N, Playoff-Simulation und ESPN-Vergleich.

    teams: compute_teams-Ausgabe (team_id, division, w, l, t, pf, games, pf_per_game); sigma: gepooltes σ nach N.
    p_by_week: P je Woche und Team aus der Kader-Projektion (Woche fehlt → Vorjahres-Prior); p_dev: devᵢ,w =
    Pᵢ,w − P̄ᵢ je Team und offene Woche für die Simulation (fehlt → 0).
    stand: Season der Stand-Woche (Stufe 4: letzte finale Playoff-Woche, sonst ssn) – aus ihrem Spielplan kommen die
    gespielten Playoff-Spiele; Seed der Simulation = Saison·100 + Stand-Woche. Endplatz und Draft-Reihenfolge des
    Folgejahrs: sim.liga (Verteilung) und endplatz (final_places, erst nach der Regular Season). szenarien: exakte
    Szenarien der letzten Woche der Regular Season (sonst None).
    """
    through = weeks[-1]
    if ssn.through != through:
        raise ValueError(f"Season-Stand W{ssn.through} passt nicht zur letzten gerechneten Woche W{through}")
    by_id = {t["team_id"]: t for t in teams}
    ids = sorted(by_id)
    p_by_week = p_by_week or {}

    vorjahr = ssn.season - 1
    pf_prev = prior_season(ssn.history("team_seasons"), vorjahr)
    l_bar_prev = sum(pf_prev.values(), ZERO) / len(pf_prev) if pf_prev else None
    series = [strength_week(team_weeks, w, ids, pf_prev, l_bar_prev, p_by_week.get(w)) for w in weeks]
    now = series[-1]
    before = series[-2] if len(series) > 1 else None
    mu = {t: now["teams"][t]["mu"] for t in ids}
    e = expected_allplay(mu, sigma)

    kernsaetze = read_kernsaetze(kernsatz_path(ssn.season))
    unknown = sorted({slot for _, slot in kernsaetze} - set(ids))
    if unknown:
        raise ValueError(f"{kernsatz_path(ssn.season).name}: unbekannte Slots {', '.join(map(str, unknown))}")

    result_teams = {}
    for t in ids:
        cur = now["teams"][t]
        rang_vorwoche = before["teams"][t]["rang"] if before else None
        result_teams[t] = {
            "mu": cur["mu"], "se": sigma / Decimal(cur["n"] + K).sqrt(), "p": cur["p"], "p_quelle": now["p_quelle"],
            "e": e[t], "rang": cur["rang"], "rang_vorwoche": rang_vorwoche,
            "trend": trend(rang_vorwoche, cur["rang"], before["p_quelle"] if before else None, now["p_quelle"]),
            "kernsatz": kernsaetze.get((through, t)),
            "verlauf": [{"week": s["week"], "mu": s["teams"][t]["mu"], "rang": s["teams"][t]["rang"],
                         "p_quelle": s["p_quelle"], "kernsatz": kernsaetze.get((s["week"], t))} for s in series],
        }

    settings = ssn.settings()
    games = open_games(ssn.schedule(), settings, through)
    playoff_teams = settings["scheduleSettings"]["playoffTeamCount"]
    stand = stand or ssn
    seed = ssn.season * 100 + stand.through
    decided, espn_pairs = playoff_games(stand.schedule(), settings)
    endplatz = final_places(teams, settings, decided, espn_pairs, espn_ranks(ssn.teams())) if not games else None
    # Weicht ESPN in einer gewerteten Runde von der Ligaregel (samt Annahme zur Trostrunde) ab, zählten echte Spiele in
    # falschen Rollen: Endplatz-Verteilung aussetzen, bis Regel oder Annahme geklärt sind (Befund Gegenprüfung 01.10.2026)
    bracket = None if endplatz and endplatz["abweichung"] else {"weeks": playoff_weeks(settings), "entschieden": decided}
    dev = p_dev or {}
    spiele = [{"id": g["id"], "week": g["weeks"][0], "home": g["home"], "away": g["away"],
               "p_home": win_probability(mu[g["home"]] + dec(dev.get(g["home"], {}).get(g["weeks"][0], 0)),
                                         mu[g["away"]] + dec(dev.get(g["away"], {}).get(g["weeks"][0], 0)), sigma)}
              for g in games]
    return {
        "l_bar": now["l_bar"], "l_bar_2025": l_bar_prev, "vorjahr": vorjahr, "sigma": sigma,
        "teams": result_teams,
        "sim": simulate(teams, games, mu, sigma, p_dev, runs, seed, playoff_teams, bracket=bracket),
        "sim_info": {"runs": runs, "seed": seed, "offene_spiele": len(games), "playoff_teams": playoff_teams,
                     "byes": bye_count(playoff_teams), "stand_woche": stand.through,
                     "playoff_entschieden": len(decided)},
        "endplatz": endplatz,
        "spiele": spiele,
        "szenarien": szenarien(teams, games, playoff_teams),
        "espn_sim": espn_simulation(ssn),
    }
