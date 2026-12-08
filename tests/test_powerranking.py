"""Tests Power Ranking (Stärke μ) und Playoff-Simulation (scripts/powerranking.py).

Echte Daten bis W2 mit Vorjahres-Prior. Kader-Projektion (P je Woche), Wochenabweichungen und die ESPN-Simulation
werden mit konstruierten Daten geprüft, solange ros.json und mStandings fehlen (kommen mit dem Wochenabruf W3);
der Test auf die echte w03/mStandings.json wird bis dahin übersprungen.
Aufruf: python -m pytest -q tests/test_powerranking.py
"""

import itertools
import json
import math
from decimal import Decimal

import pytest

import compute
import espn_fetch as ef
import powerranking as pr
import rawdata
from zahlen import rounded

TOL = Decimal("0.005")
EPS = Decimal("1E-6")
# Sollwerte nach W2 mit Vorjahres-Prior und k = 6: team_id → (μ, E, Rang, Trend W1 → W2). Unabhängig aus den
# Rohdateien nachgerechnet (eigenes Skript ohne powerranking/compute, Φ über statistics.NormalDist); dasselbe Skript
# gibt mit k = 4 die früheren, von der Modulprüfung bestätigten Werte exakt wieder.
SOLL_W2 = {1: (Decimal("230.440"), Decimal("0.7140"), 1, 0),     # Asse's Cowboys
           2: (Decimal("216.965"), Decimal("0.6078"), 3, 0),
           3: (Decimal("195.779"), Decimal("0.4294"), 7, -1),
           4: (Decimal("199.592"), Decimal("0.4615"), 6, 1),
           5: (Decimal("181.190"), Decimal("0.3112"), 10, 0),    # TeamTy
           6: (Decimal("222.211"), Decimal("0.6503"), 2, 0),
           7: (Decimal("194.733"), Decimal("0.4206"), 8, 0),
           8: (Decimal("204.427"), Decimal("0.5025"), 4, 1),
           9: (Decimal("204.054"), Decimal("0.4993"), 5, -1),
           10: (Decimal("192.673"), Decimal("0.4035"), 9, 0)}
L_BAR_W2, L_BAR_2025 = Decimal("204.21"), Decimal("201.54")
OFFENE_SPIELE_W2 = 60                                   # Perioden 3–14 mit je 5 Paarungen


@pytest.fixture(scope="module")
def season():
    return compute.compute_season(2026, through=2)


@pytest.fixture(scope="module")
def ssn():
    return rawdata.Season(2026, 2)


@pytest.fixture(scope="module")
def weeks():
    return compute.completed_weeks(2026, 2)


@pytest.fixture(scope="module")
def result(season, ssn, weeks):
    return pr.compute_power_ranking(ssn, weeks, season["team_weeks"], season["teams"], season["sigma"], runs=2000)


def run(season, ssn, weeks, **kwargs):
    """Power Ranking mit wenigen Simulationsläufen (für Tests, die die Simulation nicht prüfen)."""
    kwargs.setdefault("runs", 20)
    return pr.compute_power_ranking(ssn, weeks, season["team_weeks"], season["teams"], season["sigma"], **kwargs)


def ids_of(season) -> list[int]:
    return sorted(t["team_id"] for t in season["teams"])


# ---------------------------------------------------------------- Stärke μ, Prior, E

def test_k_fest_fuer_die_saison():
    """k = 6 (Kalibrierung 29.09.2026), fest für die ganze Saison; nur zwischen zwei Saisons prüfen."""
    assert pr.K == 6


def test_ligaschnitte(result):
    assert abs(result["l_bar"] - L_BAR_W2) <= TOL
    assert abs(result["l_bar_2025"] - L_BAR_2025) <= TOL
    assert result["vorjahr"] == 2025


def test_mu_und_e_nach_w2_mit_prior(result):
    assert sorted(result["teams"]) == sorted(SOLL_W2)
    for team_id, (mu, e, rang, trend) in SOLL_W2.items():
        team = result["teams"][team_id]
        assert abs(team["mu"] - mu) <= TOL, team_id
        assert abs(team["e"] - e) <= Decimal("0.0005"), team_id
        assert (team["rang"], team["trend"]) == (rang, trend), team_id
    assert {t["p_quelle"] for t in result["teams"].values()} == {pr.QUELLE_VORJAHR}


def test_strength_week_ohne_spiel():
    """Randfall n = 0 (konstruiert): μ = P; bei gleichem μ zählt PF/Spiel dann als 0."""
    team_weeks = [{"team_id": t, "week": 1, "pf": Decimal(pf)} for t, pf in ((1, 210), (2, 190), (4, 200))]
    res = pr.strength_week(team_weeks, 1, [1, 2, 3, 4], {}, None)
    assert res["l_bar"] == 200 and res["p_quelle"] == pr.QUELLE_VORJAHR
    t1, t2, t3, t4 = (res["teams"][t] for t in (1, 2, 3, 4))
    assert (t3["n"], t3["pf_mean"], t3["p"], t3["mu"]) == (0, None, 200, 200)   # ohne Vorjahr: P = L̄
    assert (t1["mu"], t2["mu"], t4["mu"]) == tuple((Decimal(v) + pr.K * 200) / (1 + pr.K) for v in (210, 190, 200))
    assert [t1["rang"], t4["rang"], t3["rang"], t2["rang"]] == [1, 2, 3, 4]    # 4 vor 3: PF/Spiel 200 > 0
    assert pr.strength(0, None, Decimal(180)) == 180


def test_prior_formel(result, ssn):
    """P = L̄ + 0,6·(PF/Spiel 2025 − L̄ 2025), PF/Spiel 2025 = pf/(w + l) aus team_seasons."""
    rows = {int(r["slot"]): r for r in ssn.history("team_seasons") if r["season"] == "2025"}
    for team_id, team in result["teams"].items():
        r = rows[team_id]
        pf_2025 = Decimal(r["pf"]) / (int(r["w"]) + int(r["l"]))
        assert team["p"] == result["l_bar"] + Decimal("0.6") * (pf_2025 - result["l_bar_2025"])


def test_mu_zwischen_pf_und_p(result, season):
    for t in season["teams"]:
        team = result["teams"][t["team_id"]]
        low, high = sorted((t["pf_per_game"], team["p"]))
        assert low <= team["mu"] <= high
        assert team["mu"] == (t["games"] * t["pf_per_game"] + pr.K * team["p"]) / (t["games"] + pr.K)


def test_unsicherheit(result, season):
    for t in season["teams"]:
        assert result["teams"][t["team_id"]]["se"] == season["sigma"] / Decimal(t["games"] + pr.K).sqrt()


def test_summe_e_und_monotonie(result):
    teams = result["teams"]
    assert abs(sum(t["e"] for t in teams.values()) - 5) <= EPS
    by_mu = sorted(teams.values(), key=lambda t: t["mu"])
    assert all(a["e"] < b["e"] for a, b in zip(by_mu, by_mu[1:]))
    assert all(0 < t["e"] < 1 for t in teams.values())


def test_e_bei_gleicher_staerke():
    mu = {t: Decimal(200) for t in range(1, 11)}
    assert all(e == Decimal("0.5") for e in pr.expected_allplay(mu, Decimal(35)).values())


def test_rang_nach_mu(result):
    teams = result["teams"]
    assert sorted(t["rang"] for t in teams.values()) == list(range(1, 11))
    by_rang = sorted(teams.values(), key=lambda t: t["rang"])
    assert all(a["mu"] >= b["mu"] for a, b in zip(by_rang, by_rang[1:]))


def test_rang_gleichstand_nach_pf_pro_spiel():
    mu = {1: Decimal(200), 2: Decimal(200), 3: Decimal(210)}
    assert pr.rank_teams(mu, {1: Decimal(190), 2: Decimal(195), 3: Decimal(180)}) == {3: 1, 2: 2, 1: 3}


def test_verlauf_neu_gerechnet(result, season):
    """Die Reihe W1…N wird je Woche nur aus den Daten bis dahin gerechnet – gleich einem Lauf mit --through 1."""
    season_1 = compute.compute_season(2026, through=1)
    result_1 = pr.compute_power_ranking(rawdata.Season(2026, 1), [1], season_1["team_weeks"], season_1["teams"],
                                        season_1["sigma"], runs=10)
    for team_id, team in result["teams"].items():
        assert [v["week"] for v in team["verlauf"]] == [1, 2]
        w1, w2 = team["verlauf"]
        assert (w2["mu"], w2["rang"], w2["p_quelle"]) == (team["mu"], team["rang"], team["p_quelle"])
        assert (w1["mu"], w1["rang"]) == (result_1["teams"][team_id]["mu"], result_1["teams"][team_id]["rang"])
        assert team["rang_vorwoche"] == w1["rang"]
        assert team["trend"] == w1["rang"] - w2["rang"]   # beide Wochen mit Vorjahres-Prior
        assert result_1["teams"][team_id]["rang_vorwoche"] is None and result_1["teams"][team_id]["trend"] is None


# ---------------------------------------------------------------- P aus der Kader-Projektion, Trend

def test_trend_regel():
    assert pr.trend(5, 3, pr.QUELLE_VORJAHR, pr.QUELLE_VORJAHR) == 2
    assert pr.trend(1, 4, pr.QUELLE_PROJEKTION, pr.QUELLE_PROJEKTION) == -3
    assert pr.trend(5, 3, pr.QUELLE_VORJAHR, pr.QUELLE_PROJEKTION) is None
    assert pr.trend(None, 3, None, pr.QUELLE_VORJAHR) is None


def test_trend_none_bei_quellwechsel(season, ssn, weeks):
    """P aus der Projektion nur in W2 (konstruiert, P = 200 für alle): W1 Vorjahr, W2 Projektion → Trend „neu“."""
    p = {t: Decimal(200) for t in ids_of(season)}
    res = run(season, ssn, weeks, p_by_week={2: p})
    for t in season["teams"]:
        team = res["teams"][t["team_id"]]
        assert [v["p_quelle"] for v in team["verlauf"]] == [pr.QUELLE_VORJAHR, pr.QUELLE_PROJEKTION]
        assert team["p_quelle"] == pr.QUELLE_PROJEKTION and team["p"] == 200
        assert team["mu"] == (2 * t["pf_per_game"] + pr.K * 200) / (2 + pr.K)
        assert team["rang_vorwoche"] is not None and team["trend"] is None


def test_trend_bei_gleicher_quelle(season, ssn, weeks):
    ids = ids_of(season)
    res = run(season, ssn, weeks, p_by_week={1: {t: Decimal(190 + t) for t in ids}, 2: {t: Decimal(200) for t in ids}})
    for team in res["teams"].values():
        assert team["trend"] == team["rang_vorwoche"] - team["rang"]


def test_p_by_week_unvollstaendig(season, ssn, weeks):
    with pytest.raises(ValueError, match="ohne P"):
        run(season, ssn, weeks, p_by_week={2: {1: Decimal(200)}})


def test_season_stand_passt(season, weeks):
    with pytest.raises(ValueError, match="passt nicht"):
        run(season, rawdata.Season(2026, 1), weeks)


# ---------------------------------------------------------------- Kernsätze

def test_kernsaetze_lesen(tmp_path):
    assert pr.read_kernsaetze(tmp_path / "fehlt.csv") == {}
    path = tmp_path / "power_ranking_2026.csv"
    # Die Texte sind erfunden (Testdaten), keine freigegebenen Kernsätze.
    path.write_text("﻿woche,slot,kernsatz\n3,1,Erfundener Testsatz eins\n3,2,\n4,1,\"Erfunden, mit Komma\"\n",
                    encoding="utf-8")
    assert pr.read_kernsaetze(path) == {(3, 1): "Erfundener Testsatz eins", (4, 1): "Erfunden, mit Komma"}
    path.write_text("woche,slot,kernsatz\n3,1,Erfunden A\n3,1,Erfunden B\n", encoding="utf-8")
    with pytest.raises(ValueError, match="doppelt"):
        pr.read_kernsaetze(path)
    path.write_text("woche,kernsatz\n3,Erfunden\n", encoding="utf-8")
    with pytest.raises(ValueError, match="slot"):
        pr.read_kernsaetze(path)
    path.write_text("woche,slot,kernsatz\ndrei,1,Erfunden\n", encoding="utf-8")
    with pytest.raises(ValueError, match="ganze Zahlen"):
        pr.read_kernsaetze(path)


def test_kernsaetze_angehaengt(season, ssn, weeks, tmp_path, monkeypatch):
    monkeypatch.setattr(pr, "REDAKTION_DIR", tmp_path)
    # Die Texte sind erfunden (Testdaten), keine freigegebenen Kernsätze.
    (tmp_path / "power_ranking_2026.csv").write_text(
        "woche,slot,kernsatz\n2,1,Erfundener Satz W2\n1,5,Erfundener Satz W1\n", encoding="utf-8")
    res = run(season, ssn, weeks)
    assert res["teams"][1]["kernsatz"] == "Erfundener Satz W2"
    assert res["teams"][5]["kernsatz"] is None
    assert [v["kernsatz"] for v in res["teams"][5]["verlauf"]] == ["Erfundener Satz W1", None]
    (tmp_path / "power_ranking_2026.csv").write_text("woche,slot,kernsatz\n2,11,Erfunden\n", encoding="utf-8")
    with pytest.raises(ValueError, match="unbekannte Slots"):
        run(season, ssn, weeks)


# ---------------------------------------------------------------- Playoff-Simulation

def test_offene_spiele(ssn):
    games = pr.open_games(ssn.schedule(), ssn.settings(), 2)
    assert len(games) == OFFENE_SPIELE_W2
    assert sorted({g["period"] for g in games}) == list(range(3, 15))
    for period in range(3, 15):
        teams = [t for g in games if g["period"] == period for t in (g["home"], g["away"])]
        assert sorted(teams) == list(range(1, 11))
    assert all(g["weeks"] == [g["period"]] for g in games)


def test_simulation_summen(result):
    """Σ Playoff = 6, Σ Division = 2, Σ Bye = 2, Σ Restsiege = offene Spiele (jedes verteilt genau einen Sieg)."""
    assert result["sim_info"] == {"runs": 2000, "seed": 202602, "offene_spiele": OFFENE_SPIELE_W2,
                                  "playoff_teams": 6, "byes": 2, "stand_woche": 2, "playoff_entschieden": 0}
    for name in pr.SEEDINGS:
        sim = result["sim"][name]
        assert sorted(sim) == list(range(1, 11))
        assert sum(t["playoff"] for t in sim.values()) == 6
        assert sum(t["division"] for t in sim.values()) == 2
        assert sum(t["bye"] for t in sim.values()) == 2
        assert sum(t["restsiege"] for t in sim.values()) == OFFENE_SPIELE_W2
        for pos in range(6):
            assert sum(t["seeds"][pos] for t in sim.values()) == 1
    # Endplatz (Stufe 4): nur „liga“; je Platz und je Team Σ = 1, Pick = 11 − Endplatz, vor W14 keine feste Reihenfolge
    liga = result["sim"]["liga"]
    assert all("endplatz" not in t for t in result["sim"]["espn"].values()) and result["endplatz"] is None
    assert all(sum(t["endplatz"]) == 1 for t in liga.values())
    assert all(sum(t["endplatz"][p] for t in liga.values()) == 1 for p in range(10))
    assert sum(t["pick"] for t in liga.values()) == 55 and sum(t["pick1"] for t in liga.values()) == 1
    assert sum(t["pick_top3"] for t in liga.values()) == 3
    assert all(t["playoff"] == sum(t["endplatz"][:6]) for t in liga.values())   # Plätze 1–6 = Playoff-Feld


def test_simulation_stimmig(result):
    espn, div = result["sim"]["espn"], result["sim"]["liga"]
    for team_id in espn:
        for sim in (espn[team_id], div[team_id]):
            assert sim["playoff"] == sum(sim["seeds"])
            assert sim["bye"] == sum(sim["seeds"][:2])
            assert all(0 <= v <= 1 for v in (sim["playoff"], sim["division"], sim["bye"], *sim["seeds"]))
            assert 0 <= sim["restsiege"] <= 12
        # dieselben Läufe: Division und Restsiege hängen nicht vom Seeding ab; bei „liga“ haben genau die
        # Divisionssieger ein Freilos
        assert espn[team_id]["division"] == div[team_id]["division"]
        assert espn[team_id]["restsiege"] == div[team_id]["restsiege"]
        assert div[team_id]["bye"] == div[team_id]["division"]


def test_simulation_staerke_zaehlt(result):
    """Das stärkste Team (Rang 1 nach μ, 2-0) kommt häufiger in die Playoffs als das schwächste (0-2)."""
    by_rang = {t["rang"]: team_id for team_id, t in result["teams"].items()}
    espn = result["sim"]["espn"]
    assert espn[by_rang[1]]["playoff"] > espn[by_rang[10]]["playoff"]
    assert espn[by_rang[1]]["restsiege"] > espn[by_rang[10]]["restsiege"]


# Unabhängige Referenz-Simulation nach W2 mit k = 6 (eigener Code ohne powerranking, 20 000 Läufe, anderer
# Zufallsweg): team_id → (Playoff, Division, Bye) im Seeding „espn“. simulate() mit 2 000 Läufen muss innerhalb von
# 0,04 liegen (≈ 3,5 Standardfehler).
REFERENZ_SIM_W2 = {1: (0.9853, 0.8499, 0.7484), 2: (0.9456, 0.4537, 0.4870), 3: (0.4374, 0.0393, 0.0369),
                   4: (0.6869, 0.1035, 0.1175), 5: (0.1138, 0.0028, 0.0027), 6: (0.9235, 0.3573, 0.3898),
                   7: (0.3701, 0.0192, 0.0206), 8: (0.6208, 0.0745, 0.0887), 9: (0.6794, 0.0887, 0.0968),
                   10: (0.2371, 0.0112, 0.0115)}


def test_simulation_gegen_referenz(result):
    espn = result["sim"]["espn"]
    for team_id, soll in REFERENZ_SIM_W2.items():
        ist = (espn[team_id]["playoff"], espn[team_id]["division"], espn[team_id]["bye"])
        assert all(abs(float(i) - s) <= 0.04 for i, s in zip(ist, soll)), team_id


def test_simulation_deterministisch(season, ssn, result):
    games = pr.open_games(ssn.schedule(), ssn.settings(), 2)
    mu = {t: v["mu"] for t, v in result["teams"].items()}
    a = pr.simulate(season["teams"], games, mu, season["sigma"], runs=300, seed=7)
    b = pr.simulate(season["teams"], games, mu, season["sigma"], runs=300, seed=7)
    c = pr.simulate(season["teams"], games, mu, season["sigma"], runs=300, seed=8)
    assert a == b
    assert a != c


def konstruiert(wins: dict[int, int], division: dict[int, int]) -> list[dict]:
    """Erfundener Tabellenstand (Testdaten): 10 Teams, 2 Spiele, W laut wins, PF absteigend nach team_id."""
    return [{"team_id": t, "division": division[t], "games": 2, "w": w, "l": 2 - w, "t": 0,
             "pf": Decimal(500 - t)} for t, w in wins.items()]


def test_simulation_liga_drei_je_division(result):
    """Regel 2026: in jedem Lauf genau 3 Teams je Division, also Σ Playoff je Division = 3."""
    division = {t["id"]: t["divisionId"] for t in ef.load_json(ef.week_dir(2026, 2) / "mTeam.json")["teams"]}
    liga = result["sim"]["liga"]
    for d in (1, 2):
        assert sum(v["playoff"] for t, v in liga.items() if division[t] == d) == 3


def test_seeding_liga_top3_je_division():
    """Konstruiert: Division 1 (ungerade IDs) gewinnt alles, der Beste von Division 2 steht nach W erst auf Platz 6.

    „liga“ (Regelwerk 2026 v3.7 §8): Divisionssieger 1 und 10 auf Seed 1–2, die Zweiten 3 und 2 auf Seed 3–4, die
    Dritten 5 und 4 auf Seed 5–6 (je Platz nach Bilanz, dann PF); 7 und 9 sind trotz 2-0 draußen. „espn“: die besten
    sechs nach W, dann PF."""
    division = {t: 1 if t % 2 else 2 for t in range(1, 11)}
    wins = {t: 2 if t % 2 else 0 for t in range(1, 11)}
    wins[10] = 1   # Divisionssieger 2 trotz schlechterer PF als Team 2
    teams = konstruiert(wins, division)
    mu = {t: Decimal(200) for t in range(1, 11)}
    res = pr.simulate(teams, [], mu, Decimal(35), runs=5, seed=1)   # keine offenen Spiele: Stand ist endgültig
    espn, liga = res["espn"], res["liga"]
    assert [next(t for t in espn if espn[t]["seeds"][pos] == 1) for pos in range(6)] == [1, 3, 5, 7, 9, 10]
    assert [next(t for t in liga if liga[t]["seeds"][pos] == 1) for pos in range(6)] == [1, 10, 3, 2, 5, 4]
    assert espn[10]["bye"] == 0 and liga[10]["bye"] == 1 and liga[3]["bye"] == 0 and espn[3]["bye"] == 1
    assert liga[7]["playoff"] == 0 and liga[9]["playoff"] == 0 and liga[2]["playoff"] == 1
    assert {t for t in liga if liga[t]["division"] == 1} == {1, 10}
    assert espn[2]["playoff"] == 0 and all(v["restsiege"] == 0 for v in espn.values())


def test_seeding_gleichstand_nach_pf_und_unentschieden():
    """W + 0,5·T vor PF: 1-0-1 (1,5) liegt vor 1-1 (1,0) trotz weniger PF."""
    teams = [{"team_id": 1, "division": 1, "games": 2, "w": 1, "l": 1, "t": 0, "pf": Decimal(400)},
             {"team_id": 2, "division": 1, "games": 2, "w": 1, "l": 0, "t": 1, "pf": Decimal(300)},
             {"team_id": 3, "division": 2, "games": 2, "w": 1, "l": 1, "t": 0, "pf": Decimal(350)},
             {"team_id": 4, "division": 2, "games": 2, "w": 0, "l": 2, "t": 0, "pf": Decimal(500)}]
    mu = {t: Decimal(200) for t in range(1, 5)}
    res = pr.simulate(teams, [], mu, Decimal(35), runs=1, seed=1, playoff_teams=2)
    assert res["espn"][2]["seeds"] == [1, 0] and res["espn"][1]["seeds"] == [0, 1]
    assert res["liga"][2]["seeds"] == [1, 0] and res["liga"][3]["seeds"] == [0, 1]


def test_seeding_pf_und_unentschieden_halb():
    """Konstruiert: Unentschieden zählt 0,5 (nicht 1), bei gleichem W + 0,5·T entscheidet PF, nicht die team_id."""
    teams = [{"team_id": 1, "division": 1, "games": 2, "w": 1, "l": 1, "t": 0, "pf": Decimal(300)},
             {"team_id": 2, "division": 1, "games": 2, "w": 1, "l": 1, "t": 0, "pf": Decimal(400)},
             {"team_id": 3, "division": 2, "games": 2, "w": 1, "l": 0, "t": 1, "pf": Decimal(500)},
             {"team_id": 4, "division": 2, "games": 2, "w": 2, "l": 0, "t": 0, "pf": Decimal(250)}]
    mu = {t: Decimal(200) for t in range(1, 5)}
    res = pr.simulate(teams, [], mu, Decimal(35), runs=1, seed=1, playoff_teams=4)
    seeds = {name: [next(t for t, v in res[name].items() if v["seeds"][pos] == 1) for pos in range(4)]
             for name in pr.SEEDINGS}
    assert seeds == {"espn": [4, 3, 2, 1], "liga": [4, 2, 3, 1]}   # 2,0 > 1,5 > 1,0 (400 PF) > 1,0 (300 PF)
    assert {t for t, v in res["espn"].items() if v["division"] == 1} == {2, 4}


def test_restsiege_analytisch():
    """Konstruiert, zwei Teams, 12 Duelle: E[Restsiege] = Σ_w Φ((μ₁ + dev₁,w − μ₂ − dev₂,w)/(σ·√(2 + 1/(n₁+k) + 1/(n₂+k)))).

    Prüft die Streuung beider Stufen der Simulation (μ̃ je Lauf und PF je Woche) und dev beim Auswärtsteam. Mit
    20 000 Läufen streut der Mittelwert um ≈ 0,012; ohne μ̃-Streuung oder mit σ²/(n + k)² läge er um 0,15–0,19 höher.
    """
    sigma, n = Decimal(35), 2
    teams = [{"team_id": t, "division": t, "games": n, "w": 1, "l": 1, "t": 0, "pf": Decimal(400)} for t in (1, 2)]
    games = [{"id": w, "period": w, "weeks": [w], "home": 1 if w % 2 else 2, "away": 2 if w % 2 else 1}
             for w in range(3, 15)]
    mu = {1: Decimal("252.5"), 2: Decimal(200)}              # Abstand 1,5·σ
    p_dev = {2: {3: Decimal("52.5"), 4: Decimal("52.5")}}    # W3 und W4 (einmal heim, einmal auswärts): gleich stark
    res = pr.simulate(teams, games, mu, sigma, p_dev=p_dev, runs=20000, seed=11, playoff_teams=1)["espn"]
    sd = float(sigma) * math.sqrt(2 + 2 / (n + pr.K))
    soll = sum(pr.phi((52.5 - float(p_dev[2].get(w, 0))) / sd) for w in range(3, 15))
    assert abs(float(res[1]["restsiege"]) - soll) <= 0.05
    assert res[1]["restsiege"] + res[2]["restsiege"] == 12


def test_restsiege_echt_analytisch(result, season):
    """Echte Daten nach W2: simulierte Restsiege (2 000 Läufe) ≈ Σ der Siegchancen mit μ-Unsicherheit je Spiel."""
    n = {t["team_id"]: t["games"] for t in season["teams"]}
    sigma = float(season["sigma"])
    soll = {t: 0.0 for t in n}
    for g in result["spiele"]:
        h, a = g["home"], g["away"]
        sd = sigma * math.sqrt(2 + 1 / (n[h] + pr.K) + 1 / (n[a] + pr.K))
        p = pr.phi(float(result["teams"][h]["mu"] - result["teams"][a]["mu"]) / sd)
        soll[h] += p
        soll[a] += 1 - p
    for t, v in result["sim"]["espn"].items():
        assert abs(float(v["restsiege"]) - soll[t]) <= 0.15, t


def test_wochenabweichung_p_dev(ssn):
    """Konstruiert: gleiche μ, Team 4 mit devᵢ,w = +100 in allen offenen Wochen gewinnt fast jedes Restspiel."""
    division = {t: 1 if t % 2 else 2 for t in range(1, 11)}
    teams = konstruiert({t: 1 for t in range(1, 11)}, division)
    games = pr.open_games(ssn.schedule(), ssn.settings(), 2)
    mu = {t: Decimal(200) for t in range(1, 11)}
    p_dev = {4: {w: Decimal(100) for w in range(3, 15)}}
    res = pr.simulate(teams, games, mu, Decimal(35), p_dev=p_dev, runs=400, seed=3)["espn"]
    assert res[4]["restsiege"] > 11 and res[4]["playoff"] == 1
    assert sum(v["restsiege"] for v in res.values()) == OFFENE_SPIELE_W2


def test_bye_count():
    assert [pr.bye_count(n) for n in (2, 4, 5, 6, 8, 12)] == [0, 0, 3, 2, 0, 4]


def test_siegchance(result):
    a, b, sigma = Decimal(220), Decimal(200), result["sigma"]
    assert pr.win_probability(a, a, sigma) == Decimal("0.5")
    assert abs(pr.win_probability(a, b, sigma) + pr.win_probability(b, a, sigma) - 1) <= EPS
    assert len(result["spiele"]) == OFFENE_SPIELE_W2
    for g in result["spiele"]:
        mu_home, mu_away = result["teams"][g["home"]]["mu"], result["teams"][g["away"]]["mu"]
        assert (g["p_home"] > Decimal("0.5")) == (mu_home > mu_away)


# ---------------------------------------------------------------- ESPN-Vergleich (mStandings)

class StubSeason:
    """Erfundene mStandings-Antwort (Testdaten) mit der vermuteten Struktur teams[].currentSimulationResults."""

    def __init__(self, sims: dict[int, dict] | None):
        self.sims = sims

    def standings(self):
        if self.sims is None:
            return None
        return {"teams": [{"id": t, "currentSimulationResults": s} for t, s in self.sims.items()]}

    def settings(self):
        return {"scheduleSettings": {"playoffTeamCount": 6, "divisions": [{"id": 1}, {"id": 2}]}}


def anteile(scale: float) -> dict[int, dict]:
    playoff = [1, 1, 1, 0.9, 0.8, 0.5, 0.4, 0.2, 0.1, 0.1]
    division = [0.6, 0.4, 0.3, 0.3, 0.2, 0.1, 0.05, 0.05, 0, 0]
    return {t: {"playoffPct": round(playoff[t - 1] * scale, 6), "divisionWinPct": round(division[t - 1] * scale, 6)}
            for t in range(1, 11)}


def test_espn_simulation_fehlt(ssn):
    if (ef.week_dir(2026, 2) / ef.STANDINGS_FILE).exists():
        pytest.skip("w02/mStandings.json liegt vor")
    assert pr.espn_simulation(ssn) is None
    assert pr.espn_simulation(StubSeason(None)) is None


@pytest.mark.parametrize("scale", [1, 100])
def test_espn_simulation_anteil_oder_prozent(scale):
    res = pr.espn_simulation(StubSeason(anteile(scale)))
    assert sorted(res) == list(range(1, 11))
    assert abs(sum(t["playoff"] for t in res.values()) - 6) <= EPS
    assert abs(sum(t["division"] for t in res.values()) - 2) <= EPS
    assert res[4] == {"playoff": Decimal("0.9"), "division": Decimal("0.3")}


def test_espn_simulation_unbekannte_struktur():
    assert pr.espn_simulation(StubSeason({t: {"rank": t} for t in range(1, 11)})) is None
    assert pr.espn_simulation(StubSeason({t: {"playoffPct": 0.3} for t in range(1, 11)})) is None  # Σ = 3 ≠ 6
    sims = anteile(1)
    for s in sims.values():
        del s["divisionWinPct"]
    assert all(t["division"] is None for t in pr.espn_simulation(StubSeason(sims)).values())


def test_espn_simulation_w03_echt():
    """Echte ESPN-Simulation nach W3 – Feldnamen und Skala am JSON prüfen (Teil B4)."""
    if not (ef.week_dir(2026, 3) / ef.STANDINGS_FILE).exists():
        pytest.skip("w03/mStandings.json fehlt noch (Wochenabruf W3)")
    res = pr.espn_simulation(rawdata.Season(2026, 3))
    assert res is not None, "Struktur von currentSimulationResults unbekannt – ESPN_SIM_FIELDS anpassen"
    assert sorted(res) == list(range(1, 11))
    assert abs(sum(t["playoff"] for t in res.values()) - 6) <= Decimal("0.12")


# ---------------------------------------------------------------- Ausgabeform

def test_ausgabe_decimal_und_json(result):
    """Keine float-Werte in der Ausgabe (gerundet wird erst beim Export) und JSON-fähig nach zahlen.rounded."""
    def walk(value):
        if isinstance(value, dict):
            for v in value.values():
                yield from walk(v)
        elif isinstance(value, list):
            for v in value:
                yield from walk(v)
        else:
            yield value
    assert not any(isinstance(v, float) for v in walk(result))
    team = result["teams"][1]
    assert set(team) == {"mu", "se", "p", "p_quelle", "e", "rang", "rang_vorwoche", "trend", "kernsatz", "verlauf"}
    assert set(result) >= {"l_bar", "l_bar_2025", "sigma", "teams", "sim", "espn_sim"}
    json.dumps(rounded(result), ensure_ascii=False)


# ---------------------------------------------------------------- Endplatz: Bracket W15–17 (Stufe 4, konstruiert)

SEEDS = list(range(1, 11))   # erfundene team_ids = Seed, damit die Erwartung lesbar bleibt
WEEKS = [15, 16, 17]
# erfundene Divisionen zu SEEDS: A = Seeds 3 und 5 in derselben Division (Runde 1: 3–6, 4–5), B = Seeds 3 und 6 in
# derselben Division (Runde 1: 3–5, 4–6) – Runde 1 über Kreuz, Zweiter gegen den Dritten der anderen Division
DIV_A = {t: 1 if t % 2 else 2 for t in SEEDS}
DIV_B = DIV_A | {5: 2, 6: 1}


def higher(r, a, b):
    return min(a, b)          # der höhere Seed gewinnt immer


def lower(r, a, b):
    return max(a, b)          # der niedrigere Seed gewinnt immer


def rounds_of(seeds, division, game) -> dict:
    """Paarungen je Runde 0–2 eines Bracket-Verlaufs."""
    calls = []
    pr.play_bracket(seeds, lambda r, a, b: calls.append((r, frozenset((a, b)))) or game(r, a, b), division)
    assert [r for r, _ in calls] == sorted(r for r, _ in calls)          # Runde für Runde
    return {r: {p for q, p in calls if q == r} for r in range(3)}


def paare(*ps) -> set:
    return {frozenset(p) for p in ps}


def test_bracket_hoeherer_seed_gewinnt():
    """Ohne Überraschung: Plätze 1–6 nach Seed; die Leiter wechselt jede Runde (Sieger 9–10 rückt auf Platz 8,
    Verlierer 7–8 ab auf 9) und endet nach drei Runden mit 7, 9, 8, 10."""
    assert pr.play_bracket(SEEDS, higher, DIV_A) == [1, 2, 3, 4, 5, 6, 7, 9, 8, 10]
    assert pr.play_bracket(SEEDS, higher, DIV_B) == [1, 2, 3, 4, 5, 6, 7, 9, 8, 10]


def test_bracket_niedrigerer_seed_gewinnt():
    """Immer die Überraschung: W15 6 schlägt 3, 5 schlägt 4; W16 neu gesetzt 6 (schlechtester verbliebener Seed) schlägt
    1, 5 schlägt 2, Platz 5: 4 schlägt 3; W17 Finale 6 schlägt 5, Platz 3: 2 schlägt 1. Leiter: [8, 10, 7, 9] →
    [10, 9, 8, 7] → [10, 8, 9, 7]."""
    assert pr.play_bracket(SEEDS, lower, DIV_A) == [6, 5, 2, 1, 4, 3, 10, 8, 9, 7]
    assert rounds_of(SEEDS, DIV_A, lower)[1] == paare((1, 6), (2, 5), (3, 4), (8, 10), (7, 9))


def test_bracket_runden_und_paarungen():
    by_round = rounds_of(SEEDS, DIV_A, higher)
    assert by_round[0] == paare((3, 6), (4, 5), (7, 8), (9, 10))       # Seeds 1–2 Freilos
    assert by_round[1] == paare((1, 4), (2, 3), (5, 6), (7, 9), (8, 10))
    assert by_round[2] == paare((1, 2), (3, 4), (7, 8), (9, 10))


def test_bracket_runde1_ueber_kreuz():
    """Divisionen B: Seed 3 (Zweiter D1) gegen Seed 5 (Dritter D2), Seed 4 (Zweiter D2) gegen Seed 6 (Dritter D1)."""
    by_round = rounds_of(SEEDS, DIV_B, higher)
    assert by_round[0] == paare((3, 5), (4, 6), (7, 8), (9, 10))
    assert by_round[1] == paare((1, 4), (2, 3), (5, 6), (7, 9), (8, 10))
    # die Überraschungen: 5 schlägt 3, 6 schlägt 4 – Seed 1 bekommt den schlechtesten verbliebenen Seed 6
    upsets = rounds_of(SEEDS, DIV_B, lower)
    assert upsets[1] == paare((1, 6), (2, 5), (3, 4), (8, 10), (7, 9))
    assert pr.play_bracket(SEEDS, lower, DIV_B) == [6, 5, 2, 1, 4, 3, 10, 8, 9, 7]


def test_bracket_runde2_neu_gesetzt():
    """Gemischte Runde 1 (Divisionen A): 6 schlägt 3, 4 schlägt 5 – neu gesetzt spielt Seed 1 gegen 6 (ohne Neusetzen
    wäre es der Sieger 4–5) und Seed 2 gegen 4; um Platz 5 spielen 3 und 5."""
    def game(r, a, b):
        return 6 if {a, b} == {3, 6} else min(a, b)
    by_round = rounds_of(SEEDS, DIV_A, game)
    assert by_round[1] == paare((1, 6), (2, 4), (3, 5), (7, 9), (8, 10))
    assert pr.play_bracket(SEEDS, game, DIV_A)[:6] == [1, 2, 4, 6, 3, 5]


def entschieden(seeds, game, division=DIV_A) -> dict:
    """Alle Spiele eines Bracket-Verlaufs als „entschieden laut ESPN“ (decided wie pr.playoff_games)."""
    out = {}

    def rec(r, a, b):
        w = game(r, a, b)
        out[(WEEKS[r], frozenset((a, b)))] = w
        return w
    pr.play_bracket(seeds, rec, division)
    return out


def test_trace_bracket_offen_fest_und_unentschieden():
    alle = entschieden(SEEDS, lower)
    w15 = {k: v for k, v in alle.items() if k[0] == 15}
    known, places, ties = pr.trace_bracket(SEEDS, w15, WEEKS, DIV_A)
    # nach W15: Paarungen W15 und W16 stehen fest, W17 noch nicht; kein fester Endplatz
    assert set(known) == {15, 16} and places is None and ties == []
    assert known[16] == paare((1, 6), (2, 5), (3, 4), (8, 10), (7, 9))
    known, places, ties = pr.trace_bracket(SEEDS, alle, WEEKS, DIV_A)
    assert set(known) == {15, 16, 17} and places == [6, 5, 2, 1, 4, 3, 10, 8, 9, 7]
    # ESPN meldet ein Unentschieden im Finale: kein fester Endplatz, Warnung statt geratenem Platz (Beschluss 8)
    _, places, ties = pr.trace_bracket(SEEDS, alle | {(17, frozenset((5, 6))): pr.TIE}, WEEKS, DIV_A)
    assert places is None and ties == [(17, 5, 6)]
    warn = pr.bracket_warnings({}, {}, ties)
    assert len(warn) == 1 and "Unentschieden" in warn[0] and "Stephan fragen" in warn[0]
    # nur ein Spiel der Runde 1 entschieden: Runde 2 ist neu gesetzt und steht deshalb noch nicht fest
    eins = {k: v for k, v in w15.items() if k[1] == frozenset((3, 6))}
    known, _, _ = pr.trace_bracket(SEEDS, eins, WEEKS, DIV_A)
    assert set(known) == {15}


def test_bracket_warnung_bei_abweichender_paarung():
    known, _, _ = pr.trace_bracket(SEEDS, {}, WEEKS, DIV_A)
    assert set(known) == {15}                                          # ohne Ergebnis steht nur W15 fest
    espn = {15: {frozenset(p) for p in ((3, 6), (4, 5), (7, 8), (9, 10))}}
    assert pr.bracket_warnings(known, espn, []) == []
    espn = {15: {frozenset(p) for p in ((3, 4), (5, 6), (7, 8), (9, 10))}}   # ESPN setzt anders (erfunden)
    warn = pr.bracket_warnings(known, espn, [])
    assert len(warn) == 1 and warn[0].startswith("Playoffs W15") and "3–4" in warn[0] and "3–6" in warn[0]
    assert pr.bracket_warnings(known, {16: set()}, []) == []           # Woche, die nicht feststeht: kein Vergleich
    # Woche ohne gewertetes Spiel: Paarungen aus dem Abruf der Stand-Woche, nur Hinweis (Gegenprüfung 08.12.2026)
    offen = pr.bracket_warnings(known, espn, [], set())
    assert len(offen) == 1 and "noch kein Spiel gewertet" in offen[0] and "Stephan fragen" not in offen[0]
    assert "Stephan fragen" in pr.bracket_warnings(known, espn, [], {15})[0]


def test_playoff_games_aus_dem_spielplan():
    """Erfundener Spielplan: Regular Season zählt nicht, Freilos ohne Gast fehlt, Sieger laut ESPN-Feld winner (auch bei
    weniger Punkten), UNDECIDED nur als Paarung."""
    settings = {"scheduleSettings": {"matchupPeriodCount": 14, "matchupPeriods": {str(p): [p] for p in range(1, 18)}}}
    side = lambda t, pts: {"teamId": t, "totalPoints": pts}  # noqa: E731
    schedule = [{"matchupPeriodId": 14, "home": side(1, 100), "away": side(2, 90), "winner": "HOME"},
                {"matchupPeriodId": 15, "home": side(1, 0), "winner": "UNDECIDED"},                 # Freilos
                {"matchupPeriodId": 15, "home": side(3, 80), "away": side(6, 95), "winner": "HOME"},  # Sieger laut ESPN
                {"matchupPeriodId": 15, "home": side(4, 99), "away": side(5, 99), "winner": "TIE"},
                {"matchupPeriodId": 16, "home": side(1, 0), "away": side(6, 0), "winner": "UNDECIDED"}]
    decided, pairs = pr.playoff_games(schedule, settings)
    assert decided == {(15, frozenset((3, 6))): 3, (15, frozenset((4, 5))): pr.TIE}
    assert pairs == {15: {frozenset((3, 6)), frozenset((4, 5))}, 16: {frozenset((1, 6))}}
    assert pr.playoff_weeks(settings) == WEEKS


LIGA_DIV = {t: 1 if t % 2 else 2 for t in range(1, 11)}


def liga_teams():
    """Wie test_seeding_liga_top3_je_division: Seeding „liga“ 1, 10, 3, 2, 5, 4, Trostrunde 7, 9, 6, 8."""
    wins = {t: 2 if t % 2 else 0 for t in range(1, 11)}
    wins[10] = 1
    return konstruiert(wins, LIGA_DIV)


LIGA_SEEDS = [1, 10, 3, 2, 5, 4, 7, 9, 6, 8]
SETTINGS_PO = {"scheduleSettings": {"matchupPeriodCount": 14, "playoffTeamCount": 6,
                                    "matchupPeriods": {str(p): [p] for p in range(1, 18)}}}


def test_endplatz_alle_spiele_entschieden():
    """Sind alle Playoff-Spiele entschieden, ist die Verteilung in jedem Lauf dieselbe: Endplatz wie im Bracket,
    Pick = 11 − Endplatz; final_places liefert dieselbe Reihenfolge und die Draft-Reihenfolge umgekehrt."""
    rank = {t: i for i, t in enumerate(LIGA_SEEDS)}
    decided = entschieden(LIGA_SEEDS, lambda r, a, b: a if rank[a] > rank[b] else b, LIGA_DIV)   # immer der niedrigere
    expected = pr.trace_bracket(LIGA_SEEDS, decided, WEEKS, LIGA_DIV)[1]
    assert expected[0] == 4                                             # Seed 6 (Team 4) wird Meister
    # Runde 1 über Kreuz: Zweiter D1 (3) gegen Dritter D2 (4), Zweiter D2 (2) gegen Dritter D1 (5)
    assert {p for w, p in decided if w == 15} == paare((3, 4), (2, 5), (7, 9), (6, 8))
    mu = {t: Decimal(200) for t in range(1, 11)}
    liga = pr.simulate(liga_teams(), [], mu, Decimal(35), runs=50, seed=3,
                       bracket={"weeks": WEEKS, "entschieden": decided})["liga"]
    for place, t in enumerate(expected):
        assert liga[t]["endplatz"][place] == 1 and liga[t]["pick"] == 10 - place
    assert liga[expected[-1]]["pick1"] == 1 and {t for t in liga if liga[t]["pick_top3"] == 1} == set(expected[-3:])
    pairs = {}
    for w, p in decided:
        pairs.setdefault(w, set()).add(p)
    assert pr.final_places(liga_teams(), SETTINGS_PO, decided, pairs) == {
        "fest": expected, "draft": expected[::-1], "abweichung": [], "espn_bestaetigt": None, "warnungen": []}
    # ESPN bestätigt die Endplätze (rankCalculatedFinal) bzw. weicht ab: dann keine feste Reihenfolge, Warnung
    ranks = {t: place for place, t in enumerate(expected, start=1)}
    assert pr.final_places(liga_teams(), SETTINGS_PO, decided, pairs, ranks)["espn_bestaetigt"] is True
    swapped = ranks | {expected[6]: 8, expected[7]: 7}
    off = pr.final_places(liga_teams(), SETTINGS_PO, decided, pairs, swapped)
    assert (off["fest"], off["draft"], off["abweichung"], off["espn_bestaetigt"]) == (None, None, [17], False)
    assert any("rankFinal" in w for w in off["warnungen"])
    # ESPN führt in W17 ein weiteres Spiel der beiden W15-Verlierer (Spiel um Platz 5 erst in W17?): Abweichung von der
    # Liga-Regel (Platz 5 in W16 nach Stephans Angabe) – keine feste Reihenfolge, obwohl jedes erwartete Spiel
    # entschieden ist (Befund Gegenprüfung 01.10.2026)
    losers = next(p for (w, p), win in decided.items() if w == 16 and not ({LIGA_SEEDS[0], LIGA_SEEDS[1]} & p))
    extra = pairs | {17: pairs[17] | {losers}}
    dev = pr.final_places(liga_teams(), SETTINGS_PO, decided, extra)
    assert (dev["fest"], dev["draft"], dev["abweichung"]) == (None, None, [17]) and len(dev["warnungen"]) == 1


def test_endplatz_abweichung_erst_mit_gewertetem_spiel():
    """Die Paarungen einer Runde ohne gewertetes Spiel stammen aus dem einmaligen Abruf der Stand-Woche und können ESPNs
    Vorgabe vor der Korrektur des Commissioners sein: nur Warnung, keine Abweichung – die Endplatz-Verteilung bleibt
    (Gegenprüfung 08.12.2026). Erst mit gewertetem Spiel zählt die Runde. ESPN-Vorgabe erfunden (Top 6 gesamt)."""
    vorgabe = {15: paare((3, 5), (2, 4), (7, 9), (6, 8))}             # Ligaregel: 3–4, 2–5, 7–9, 6–8
    offen = pr.final_places(liga_teams(), SETTINGS_PO, {}, vorgabe)
    assert (offen["fest"], offen["abweichung"]) == (None, [])
    assert len(offen["warnungen"]) == 1 and "noch kein Spiel gewertet" in offen["warnungen"][0]
    gewertet = {(15, p): min(p) for p in vorgabe[15]}
    dev = pr.final_places(liga_teams(), SETTINGS_PO, gewertet, vorgabe)
    assert (dev["fest"], dev["abweichung"]) == (None, [15])
    assert len(dev["warnungen"]) == 1 and "Stephan fragen" in dev["warnungen"][0]


def test_endplatz_simuliert_staerker_gewinnt():
    """Nichts entschieden, sehr große Stärkeunterschiede und kleine Streuung: Es gewinnt das stärkere Team. Stärke
    absteigend nach Seed → Plätze wie „höherer Seed gewinnt“. Die Läufe der Regular Season bleiben dieselben."""
    mu = {t: Decimal(1000 - 50 * i) for i, t in enumerate(LIGA_SEEDS)}
    res = pr.simulate(liga_teams(), [], mu, Decimal("0.01"), runs=40, seed=5,
                      bracket={"weeks": WEEKS, "entschieden": {}})["liga"]
    expected = pr.play_bracket(LIGA_SEEDS, lambda r, a, b: a if LIGA_SEEDS.index(a) < LIGA_SEEDS.index(b) else b,
                               LIGA_DIV)
    assert [next(t for t in res if res[t]["endplatz"][p] == 1) for p in range(10)] == expected
    plain = pr.simulate(liga_teams(), [], mu, Decimal("0.01"), runs=40, seed=5)["liga"]
    assert all(res[t]["seeds"] == plain[t]["seeds"] and "endplatz" not in plain[t] for t in plain)


def test_endplatz_nur_bei_passendem_bracket():
    """Nur 10 Teams in zwei Divisionen mit je mindestens drei Teams, 6 Playoff-Teams und drei Playoff-Wochen; sonst
    keine Endplatz-Verteilung und kein final_places."""
    mu = {t: Decimal(200) for t in range(1, 11)}
    bracket = {"weeks": WEEKS, "entschieden": {}}
    four = pr.simulate(liga_teams(), [], mu, Decimal(35), runs=5, seed=1, playoff_teams=4, bracket=bracket)["liga"]
    two = pr.simulate(liga_teams(), [], mu, Decimal(35), runs=5, seed=1, bracket={"weeks": [15, 16], "entschieden": {}})
    assert all("endplatz" not in v for v in four.values()) and all("endplatz" not in v for v in two["liga"].values())
    leer = {"fest": None, "draft": None, "abweichung": [], "espn_bestaetigt": None, "warnungen": []}
    four_settings = {"scheduleSettings": dict(SETTINGS_PO["scheduleSettings"], playoffTeamCount=4)}
    assert pr.final_places(liga_teams(), four_settings, {}, {}) == leer
    for division in ({t: 1 for t in range(1, 11)}, {t: 1 + t % 3 for t in range(1, 11)},   # eine bzw. drei Divisionen
                     {t: 1 if t <= 8 else 2 for t in range(1, 11)}):                        # Division mit zwei Teams
        teams = [dict(t, division=division[t["team_id"]]) for t in liga_teams()]
        sim = pr.simulate(teams, [], mu, Decimal(35), runs=5, seed=1, bracket=bracket)["liga"]
        assert all("endplatz" not in v for v in sim.values())
        assert pr.final_places(teams, SETTINGS_PO, {}, {}) == leer
    assert pr.bracket_passt(list(LIGA_DIV.values()), 6, 3)


def test_espn_endplatz_nur_wenn_vollstaendig():
    teams = [{"id": t, "rankCalculatedFinal": 11 - t, "rankFinal": 0} for t in range(1, 11)]
    assert pr.espn_ranks(teams) == {t: 11 - t for t in range(1, 11)}
    assert pr.espn_ranks([dict(t, rankFinal=t["id"]) for t in teams]) == {t: t for t in range(1, 11)}   # Handkorrektur
    assert pr.espn_ranks([dict(t, rankCalculatedFinal=0) for t in teams]) is None                       # vor Saisonende
    assert pr.espn_ranks([]) is None


# ---------------------------------------------------------------- Szenarien der letzten Woche (konstruiert)

def test_loesung_strikt_und_nicht_strikt():
    """Kanten (u, v, w, strikt): x_v − x_u < w bzw. ≤ w. Ein Kreis mit Σ w = 0 geht nur ohne strikte Kante."""
    assert pr._loesung(2, [(0, 1, Decimal(0), 1)]) is not None                              # x1 < x0
    assert pr._loesung(2, [(0, 1, Decimal(0), 1), (1, 0, Decimal(0), 1)]) is None           # x1 < x0 < x1
    assert pr._loesung(2, [(0, 1, Decimal(5), 1), (1, 0, Decimal(-5), 0)]) is None          # x1 − x0 < 5 und ≥ 5
    assert pr._loesung(2, [(0, 1, Decimal(5), 0), (1, 0, Decimal(-5), 0)]) is not None      # x1 − x0 = 5
    assert pr._loesung(1, [(0, 0, Decimal("-0.01"), 1)]) is None                            # Schleife < 0
    # Kreis mit Σ w = 2 − 1 + 0 = 1 > 0: lösbar; die Lösung (d, e) mit kleinem ε erfüllt jede Kante
    edges = [(0, 1, Decimal(2), 1), (1, 2, Decimal(-1), 1), (2, 0, Decimal(0), 1)]
    dist = pr._loesung(3, edges)
    eps = Decimal("0.001")
    x = [d + e * eps for d, e in dist]
    assert all(x[v] - x[u] < w if strict else x[v] - x[u] <= w for u, v, w, strict in edges)
    assert pr._loesung(3, edges[:2] + [(2, 0, Decimal(-1), 1)]) is None                      # Σ w = 0, strikt


def test_dnf_kuerzeste_bedingungen():
    """Bedingungen über Spiele als Bit-Tupel (1 = Heimsieg, None = egal); allowed erlaubt egal-Belegungen."""
    alle = {(0,), (1,)}
    assert pr._dnf(alle, alle, 1) == [(None,)]                                              # in jedem Fall
    assert pr._dnf(set(), alle, 1) == []
    assert pr._dnf({(1, 0), (1, 1)}, {(1, 0), (1, 1)}, 2) == [(1, None)]
    assert pr._dnf({(1, 1)}, {(1, 1)}, 2) == [(1, 1)]
    assert pr._dnf({(1, 1)}, {(1, 1), (0, 1)}, 2) == [(None, 1)]                          # egal-Belegung hilft
    assert pr._dnf({(0, 0), (1, 1)}, {(0, 0), (1, 1)}, 2) == [(0, 0), (1, 1)]
    drei = {a for a in itertools.product((0, 1), repeat=3) if sum(a) >= 2}                 # zwei von drei
    assert pr._dnf(drei, drei, 3) == [(1, 1, None), (1, None, 1), (None, 1, 1)]   # frühere Spiele zuerst


def tabelle(rows) -> list[dict]:
    """Erfundener Tabellenstand (Testdaten): (team_id, division, W, L, PF)."""
    return [{"team_id": t, "division": d, "games": w + l, "w": w, "l": l, "t": 0, "pf": Decimal(pf)}
            for t, d, w, l, pf in rows]


def spielplan(paarungen, period=14) -> list[dict]:
    return [{"id": 100 * period + j, "period": period, "weeks": [period], "home": h, "away": a}
            for j, (h, a) in enumerate(paarungen)]


def test_szenarien_vier_teams_punkte_und_spiel_gekoppelt():
    """Erfunden, 2 Divisionen à 2, ein Playoff-Platz je Division (playoff_teams 2). Division 1: A=1 (1-0, 130 PF),
    B=2 (0-1, 100 PF) – gewinnt A, ist A durch; gewinnt B, entscheiden die Punkte (B braucht 30 mehr als A). Division 2:
    C=3 (1-0, 100), D=4 (0-1, 100) – gewinnt D bei gleichen PF, liegt D sicher vorn (der Sieger hat mehr Punkte); und
    läge der Verlierer schon vorher hinten, wäre er sicher draußen (Spiel und Punkte zusammen geprüft)."""
    teams = tabelle([(1, 1, 1, 0, 130), (2, 1, 0, 1, 100), (3, 2, 1, 0, 100), (4, 2, 0, 1, 100)])
    sz = pr.szenarien(teams, spielplan([(1, 2), (3, 4)]), 2)
    t = {e["team_id"]: e for e in sz["teams"]}
    assert sz["woche"] == 14 and [g["home"] for g in sz["spiele"]] == [1, 3]
    assert t[1]["sieg"]["division"]["status"] == "ja"
    assert t[1]["niederlage"]["division"] == {"status": "offen", "wege": [], "punkte": [[]],
                                              "gegen": [{"team_id": 2, "abstand": Decimal(30)}]}
    assert t[2]["sieg"]["division"] == {"status": "offen", "wege": [], "punkte": [[]],
                                        "gegen": [{"team_id": 1, "abstand": Decimal(-30)}]}
    assert t[2]["niederlage"]["division"]["status"] == "nein"
    assert t[3]["sieg"]["division"]["status"] == t[4]["sieg"]["division"]["status"] == "ja"
    assert t[3]["niederlage"]["division"]["status"] == t[4]["niederlage"]["division"]["status"] == "nein"
    assert t[1]["ziele"] == {"playoff": "offen", "division": "offen", "seed1": "offen"}
    assert t[1]["seeds"] == [0, 1, 2] and t[1]["sieg"]["seeds"] == [1, 2] and t[1]["niederlage"]["seeds"] == [0, 1, 2]
    # B vorher hinten und verliert auch noch das direkte Duell: sicher draußen, nicht „offen“
    hinten = tabelle([(1, 1, 0, 1, 130), (2, 1, 1, 0, 100), (3, 2, 1, 0, 100), (4, 2, 0, 1, 100)])
    t = {e["team_id"]: e for e in pr.szenarien(hinten, spielplan([(1, 2), (3, 4)]), 2)["teams"]}
    assert t[2]["niederlage"]["division"]["status"] == "nein" and t[1]["sieg"]["division"]["status"] == "ja"


# erfundene Liga für die letzte Woche (Testdaten, keine echten Stände): 10 Teams, D1 ungerade, D2 gerade IDs
LETZTE_WOCHE = tabelle([(1, 1, 11, 2, 3000), (3, 1, 7, 6, 2560), (5, 1, 6, 7, 2550), (7, 1, 6, 7, 2570),
                        (9, 1, 5, 8, 2520), (2, 2, 8, 5, 2770), (4, 2, 6, 7, 2640), (6, 2, 6, 7, 2760),
                        (8, 2, 6, 7, 2600), (10, 2, 5, 8, 2530)])
LETZTE_SPIELE = spielplan([(1, 8), (2, 3), (4, 9), (6, 5), (10, 7)])


def test_szenarien_letzte_woche_konstruiert():
    """Erfunden: Team 1 (11-2) ist Seed 1, Team 2 (8-5) Divisionssieger D2. Team 3 (7-6, D1) mit Sieg Seed 3; mit
    Niederlage sicher drin, wenn Team 5 oder Team 7 verliert, sonst entscheiden die Punkte gegen beide (drei Teams 7-7
    um zwei Plätze). Team 6 (6-7, D2) mit Sieg sicher, wenn Team 4 oder Team 8 verliert, sonst die Punkte gegen beide.
    Team 9 (5-8) nur mit Sieg und Niederlagen der Teams 5 und 7, dann über die Punkte."""
    sz = pr.szenarien(LETZTE_WOCHE, LETZTE_SPIELE, 6)
    t = {e["team_id"]: e for e in sz["teams"]}
    assert t[1]["ziele"] == {"playoff": "ja", "division": "ja", "seed1": "ja"} and t[1]["seeds"] == [1]
    assert t[2]["ziele"] == {"playoff": "ja", "division": "ja", "seed1": "nein"} and t[2]["seeds"] == [2]
    assert t[3]["sieg"]["playoff"] == {"status": "ja"} and t[3]["sieg"]["seeds"] == [3]
    lost3 = t[3]["niederlage"]["playoff"]
    assert sorted(lost3["wege"]) == [[[6, 5]], [[10, 7]]] and lost3["punkte"] == [[]]
    assert lost3["gegen"] == [{"team_id": 7, "abstand": Decimal(-10)}, {"team_id": 5, "abstand": Decimal(10)}]
    win6 = t[6]["sieg"]["playoff"]
    assert win6["status"] == "offen" and sorted(win6["wege"]) == [[[1, 8]], [[9, 4]]] and win6["punkte"] == [[]]
    assert win6["gegen"] == [{"team_id": 4, "abstand": Decimal(120)}, {"team_id": 8, "abstand": Decimal(160)}]
    assert t[9]["niederlage"]["playoff"] == {"status": "nein"}
    win9 = t[9]["sieg"]["playoff"]
    assert win9["status"] == "offen" and win9["wege"] == [] and win9["punkte"] == [[[6, 5], [10, 7]]]


def test_szenarien_gegen_nur_entscheidende_teams():
    """„gegen“ nennt nur Teams, an deren PF-Vergleich das Ziel hängt (Befund Gegenprüfung 08.12.2026). Erfunden, Division 1
    ungerade, Division 2 gerade IDs. A: Team 1 (7-6) verliert, Team 5 schlägt Team 3 – 1, 3 und 5 stehen 7-7 um den
    dritten Platz; Team 3 (weniger PF als Team 5, verliert das Duell) zieht nur zusammen mit Team 5 vorbei und zählt nicht.
    B: Team 3 (7-6) verliert, Team 9 schlägt Team 7 – 3, 7 und 9 stehen 7-7 um zwei Plätze; Team 9 liegt dann sicher vor
    Team 7, Team 3 bleibt auch hinter Team 9 drin, es zählt nur der Abstand zu Team 7."""
    a = tabelle([(1, 1, 7, 6, 2300), (3, 1, 7, 6, 1800), (5, 1, 6, 7, 1850), (7, 1, 11, 2, 2400), (9, 1, 8, 5, 2200),
                 (2, 2, 9, 4, 2250), (4, 2, 7, 6, 2000), (6, 2, 6, 7, 1900), (8, 2, 5, 8, 1800), (10, 2, 4, 9, 1700)])
    t = {e["team_id"]: e for e in pr.szenarien(a, spielplan([(1, 2), (5, 3), (7, 4), (9, 6), (8, 10)]), 6)["teams"]}
    assert t[1]["niederlage"]["playoff"] == {"status": "offen", "wege": [], "punkte": [[[5, 3]]],
                                             "gegen": [{"team_id": 5, "abstand": Decimal(450)}]}
    # mit Sieg und Sieg von Team 9: 1 gegen 3 um Platz drei; verliert Team 9, stehen 1, 3 und 9 um zwei Plätze – beide zählen
    assert t[1]["sieg"]["playoff"]["gegen"] == [{"team_id": 9, "abstand": Decimal(100)},
                                                {"team_id": 3, "abstand": Decimal(500)}]
    b = tabelle([(1, 1, 11, 2, 3000), (3, 1, 7, 6, 2550), (5, 1, 4, 9, 2300), (7, 1, 7, 6, 2500), (9, 1, 6, 7, 2600),
                 (2, 2, 9, 4, 2800), (4, 2, 7, 6, 2600), (6, 2, 6, 7, 2500), (8, 2, 5, 8, 2400), (10, 2, 3, 10, 2200)])
    t = {e["team_id"]: e for e in pr.szenarien(b, spielplan([(1, 2), (3, 4), (5, 6), (9, 7), (8, 10)]), 6)["teams"]}
    assert t[3]["niederlage"]["playoff"] == {"status": "offen", "wege": [[[7, 9]]], "punkte": [[]],
                                             "gegen": [{"team_id": 7, "abstand": Decimal(50)}]}


def test_szenarien_gegen_zufallspunkte():
    """Jeder Ausgang mit gezogenen Wochenpunkten (normal, breit, extrem) passt zu den Szenarien: Seed unter den
    möglichen, ja/nein stimmen, eine erfüllte Bedingung aus wege heißt drin, keine aus wege und punkte heißt draußen;
    und jeder aufgezählte Seed kommt in der Probe vor (Vollständigkeit)."""
    import random
    sz = pr.szenarien(LETZTE_WOCHE, LETZTE_SPIELE, 6)
    by_team = {e["team_id"]: e for e in sz["teams"]}
    base = {t["team_id"]: t for t in LETZTE_WOCHE}
    division = {t: base[t]["division"] for t in base}
    rng = random.Random(11)
    seen = {(t, res): set() for t in base for res in ("sieg", "niederlage")}
    for n in range(6000):
        draw = (lambda: rng.gauss(150, 35), lambda: rng.uniform(0, 600),
                lambda: rng.choice([rng.uniform(0, 20), rng.uniform(380, 400)]))[n % 3]
        s = {t: Decimal(str(round(draw(), 2))) for t in base}
        winners = set()
        for g in LETZTE_SPIELE:
            if s[g["home"]] == s[g["away"]]:
                s[g["home"]] += Decimal("0.01")
            winners.add(g["home"] if s[g["home"]] > s[g["away"]] else g["away"])
        hw = {t: 2 * base[t]["w"] + 2 * (t in winners) for t in base}
        order = sorted(sorted(base), key=lambda t: (hw[t], base[t]["pf"] + s[t]), reverse=True)
        seeds = pr.liga_order(order, division, 6)[0][:6]
        for t, e in by_team.items():
            res = "sieg" if t in winners else "niederlage"
            seed = seeds.index(t) + 1 if t in seeds else 0
            seen[(t, res)].add(seed)
            assert seed in e[res]["seeds"], (t, res, seed)
            got = {"playoff": t in seeds, "division": t in seeds[:2], "seed1": seeds[0] == t}
            for ziel in pr.SZENARIO_ZIELE:
                item = e[res][ziel]
                assert item["status"] != "ja" or got[ziel], (t, res, ziel)
                assert item["status"] != "nein" or not got[ziel], (t, res, ziel)
                if item["status"] == "offen":
                    weg = any(all(w in winners for w, _ in conj) for conj in item["wege"])
                    pkt = any(all(w in winners for w, _ in conj) for conj in item["punkte"])
                    assert not weg or got[ziel], (t, res, ziel, "wege")
                    assert weg or pkt or not got[ziel], (t, res, ziel, "sonst draußen")
    assert all(seen[key] == set(by_team[key[0]][key[1]]["seeds"]) for key in seen)


def test_szenarien_nur_in_der_letzten_woche():
    zwei = spielplan([(1, 8), (2, 3), (4, 9), (6, 5), (10, 7)], 13) + LETZTE_SPIELE
    assert pr.szenarien(LETZTE_WOCHE, zwei, 6) is None                              # zwei Wochen offen
    assert pr.szenarien(LETZTE_WOCHE, [], 6) is None                                # Regular Season zu Ende
    assert pr.szenarien(LETZTE_WOCHE, LETZTE_SPIELE[:4], 6) is None                 # zwei Teams ohne Spiel
    assert pr.szenarien(LETZTE_WOCHE, LETZTE_SPIELE, 5) is None                     # 5 nicht durch 2 teilbar
    eine = [dict(t, division=1 if t["team_id"] <= 8 else 2) for t in LETZTE_WOCHE]
    assert pr.szenarien(eine, LETZTE_SPIELE, 6) is None                             # Division mit zwei Teams


def test_naechstes_spiel_passt_zu_den_szenarien():
    """Simulation und exakte Szenarien in der letzten Woche: Ist ein Ziel mit dem eigenen Ergebnis sicher, hat es unter
    den Läufen mit diesem Ergebnis den Anteil 1, ist es unmöglich, den Anteil 0. Dazu die Zerlegung der Gesamtchance."""
    mu = {t["team_id"]: Decimal(150) for t in LETZTE_WOCHE}
    liga = pr.simulate(LETZTE_WOCHE, LETZTE_SPIELE, mu, Decimal(35), runs=3000, seed=5)["liga"]
    sz = {e["team_id"]: e for e in pr.szenarien(LETZTE_WOCHE, LETZTE_SPIELE, 6)["teams"]}
    for t, v in liga.items():
        nx = v["naechstes"]
        assert nx["woche"] == 14 and nx["gegner"] == sz[t]["gegner"] and 0 < nx["p_sieg"] < 1
        for res in ("sieg", "niederlage"):
            for ziel in pr.SZENARIO_ZIELE:
                status = sz[t][res][ziel]["status"]
                if status == "ja":
                    assert nx[res][ziel] == 1, (t, res, ziel)
                elif status == "nein":
                    assert nx[res][ziel] == 0, (t, res, ziel)
        whole = nx["p_sieg"] * nx["sieg"]["playoff"] + (1 - nx["p_sieg"]) * nx["niederlage"]["playoff"]
        assert abs(whole - v["playoff"]) <= EPS
    assert all("naechstes" not in v for v in pr.simulate(LETZTE_WOCHE, [], mu, Decimal(35), runs=5)["liga"].values())


def test_naechstes_echt_nach_w2(result, ssn):
    """Echte Daten nach W2: zwölf Wochen offen, also keine Szenarien; das nächste Spiel je Team ist das der W3."""
    assert result["szenarien"] is None
    w3 = {t: g for g in pr.open_games(ssn.schedule(), ssn.settings(), 2) if g["period"] == 3
          for t in (g["home"], g["away"])}
    for t, v in result["sim"]["liga"].items():
        nx, g = v["naechstes"], w3[t]
        assert (nx["woche"], nx["gegner"]) == (3, g["away"] if g["home"] == t else g["home"])
        assert all(0 <= x <= 1 for res in ("sieg", "niederlage") for x in nx[res].values())
        assert nx["sieg"]["playoff"] >= nx["niederlage"]["playoff"]            # ein Sieg schadet nie
    assert all("naechstes" not in v for v in result["sim"]["espn"].values())
