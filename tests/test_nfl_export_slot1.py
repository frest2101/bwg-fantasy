"""Tests Import der zweiten nfl.com-Auskunft (scripts/nfl_export_slot1.py) an erfundenen Daten.

Die echte Auskunft liegt nicht im Repo (Datenschutz); alle Punktwerte, Teamnamen und Daten hier sind erfunden und nur so
gewählt, dass sie eine Regel des Imports auslösen (echt sind nur team_id 9, Slot 1 und die Saisons, an denen eine
Regel hängt). Die abgeleiteten Dateien prüft tests/test_history_wochen.py.
Aufruf: python -m pytest
"""

import csv
import io
import zipfile
from decimal import Decimal

import pytest

import nfl_export_slot1 as sx

WOCHEN_KOPF = ["game_id", "league_id", "team_id", "week", "pts", "adjusted_pts", "bench_pts", "matchup_result", "rank",
               "total_wins", "total_losses", "total_ties", "total_pts", "total_pts_against", "streak", "week_over",
               "breakdown_wins", "breakdown_losses", "breakdown_ties", "coach_pts", "updated_ts"]
TEAM_KOPF = ["leagueid", "teamid", "teamowner", "teamownerfantasyuserid", "lastactivity", "teamrank", "leaguesize",
             "oppteamname", "oppteamrank", "winnerflag", "signupdate"]


def csv_text(kopf: list[str], rows: list[dict]) -> str:
    out = io.StringIO()
    writer = csv.DictWriter(out, fieldnames=kopf)
    writer.writeheader()
    for r in rows:
        writer.writerow({k: r.get(k, "") for k in kopf})
    return out.getvalue()


def woche(week, pts, bench="10.00", result="", w="", l="", total="", pa="", ap=("", "", ""), over="1",
          ts="2099-12-01T10:00:00", season=2099):
    return {"game_id": str(100000 + season), "team_id": "9", "week": str(week), "pts": pts, "bench_pts": bench,
            "matchup_result": result, "total_wins": w, "total_losses": l, "total_pts": total,
            "total_pts_against": pa, "breakdown_wins": ap[0], "breakdown_losses": ap[1], "breakdown_ties": ap[2],
            "week_over": over, "updated_ts": ts}


def saison():
    """Erfundene Saison mit zwei Spielen der Regular Season und drei Playoff-Wochen."""
    return [woche(1, "100.00", result="win", w="1", l="0", total="100.00", pa="90.00", ap=("6", "3", "0")),
            woche(2, "80.00", result="loss", w="1", l="1", total="180.00", pa="200.00", ap=("2", "7", "0")),
            woche(3, "70.00"), woche(4, "60.00"), woche(5, "50.00")]


def versionen(rows):
    result = {}
    for r in rows:
        result.setdefault(int(r["week"]), []).append(r)
    return result


# ---------------------------------------------------------------- Lesen

def test_liest_nur_die_zwei_dateien_aus_den_zip(tmp_path):
    """Erfundene ZIP mit Nachbardateien ähnlichen Namens: gelesen wird je Präfix nur <prefix><Datum>.csv."""
    a, b = tmp_path / "teil1.zip", tmp_path / "teil2.zip"
    with zipfile.ZipFile(a, "w") as z:
        z.writestr("nfl_fantasy_league_team_week_stats_20990101.csv", "﻿game_id\n1\n")
        z.writestr("nfl_fantasy_league_team_20990101.csv", "falsch\n")
        z.writestr("nfl_fantasy_league_trade_20990101.csv", "falsch\n")
    with zipfile.ZipFile(b, "w") as z:
        z.writestr("nfl_fantasy_int_team_20990101.csv", "teamid\n9\n")
        z.writestr("nfl_fantasy_int_league_20990101.csv", "falsch\n")
        z.writestr("nfl_fantasy_user_games_20990101.csv", "falsch\n")
    assert sx.quelltext([a, b], "nfl_fantasy_league_team_week_stats_") == "game_id\n1\n"
    assert sx.quelltext([a, b], "nfl_fantasy_int_team_") == "teamid\n9\n"


def test_kein_oder_doppelter_treffer_bricht_ab(tmp_path):
    a = tmp_path / "a.zip"
    with zipfile.ZipFile(a, "w") as z:
        z.writestr("nfl_fantasy_int_team_20990101.csv", "x\n")
        z.writestr("tief/x/nfl_fantasy_league_team_week_stats_20990101.csv", "x\n")    # zu tief
    with pytest.raises(sx.ImportFehler, match="0 Treffer"):
        sx.quelltext([a], "nfl_fantasy_league_team_week_stats_")
    with pytest.raises(sx.ImportFehler, match="2 Treffer"):
        sx.quelltext([a, a], "nfl_fantasy_int_team_")
    with pytest.raises(sx.ImportFehler, match="weder ZIP noch Ordner"):
        sx.quelltext([tmp_path / "fehlt.zip"], "nfl_fantasy_int_team_")


def test_entpackter_ordner(tmp_path):
    (tmp_path / "export").mkdir()
    (tmp_path / "export" / "nfl_fantasy_int_team_20990101.csv").write_bytes(b"teamid\n")
    assert sx.quelltext([tmp_path], "nfl_fantasy_int_team_") == "teamid\n"


def test_nur_spalten_der_positivliste():
    """Konto-Spalten (teamowner, teamownerfantasyuserid), league_id, coach_pts und Co. werden nicht übernommen."""
    rows = sx.zeilen(csv_text(TEAM_KOPF, [{"leagueid": "1", "teamid": "9", "teamowner": "erfunden",
                                           "teamownerfantasyuserid": "123", "oppteamname": "Team Zwei",
                                           "winnerflag": "1", "signupdate": "2099-05-01"}]), "gegner")
    assert rows == [{"teamid": "9", "oppteamname": "Team Zwei", "winnerflag": "1", "signupdate": "2099-05-01"}]
    rows = sx.zeilen(csv_text(WOCHEN_KOPF, saison()[:1]), "wochen")
    assert list(rows[0]) == list(sx.DATEIEN["wochen"][1])
    with pytest.raises(sx.ImportFehler, match="Spalten fehlen: winnerflag"):
        sx.zeilen("teamid,oppteamname,signupdate\n", "gegner")


# ---------------------------------------------------------------- Wochen

def test_regular_season_und_playoffs():
    got = sx.saison_wochen(2099, versionen(saison()), 2)
    assert [(w["week"], w["phase"], w["pts"], w["pts_against"], w["allplay_w"], w["result"]) for w in got] == [
        (1, "RS", Decimal("100.00"), Decimal("90.00"), 6, "W"), (2, "RS", Decimal("80.00"), Decimal("110.00"), 2, "L"),
        (3, "PO", Decimal("70.00"), None, None, None), (4, "PO", Decimal("60.00"), None, None, None),
        (5, "PO", Decimal("50.00"), None, None, None)]
    assert all(w["slot"] == 1 for w in got)


def test_letzter_stand_gilt():
    """Erfundene Stände: ein Live-Stand und ein Endstand nach einer Korrektur – es gilt der jüngste."""
    rows = saison()
    rows.insert(0, woche(1, "95.00", over="0", ts="2099-11-30T10:00:00"))
    rows.append(dict(rows[1], pts="100.50", total_pts="100.50", updated_ts="2099-12-03T10:00:00"))
    rows[2] = dict(rows[2], total_pts="180.50")                           # W2 kumuliert mit der Korrektur in W1
    got = sx.saison_wochen(2099, versionen(rows), 2)
    assert got[0]["pts"] == Decimal("100.50")


def test_dichte_staende_mit_anderen_werten_brechen_ab():
    rows = saison()
    rows.append(dict(rows[0], pts="101.00", updated_ts="2099-12-01T12:00:00"))    # 2 h nach dem anderen Stand
    with pytest.raises(sx.ImportFehler, match="zu dicht"):
        sx.saison_wochen(2099, versionen(rows), 2)


def test_luecke_faellt_weg_und_bricht_mit_werten_ab(monkeypatch):
    monkeypatch.setattr(sx, "LUECKEN", {(2099, 4)})
    rows = saison()
    rows[3] = woche(4, "", bench="", over="0", ts="2099-05-01T10:00:00")
    assert [w["week"] for w in sx.saison_wochen(2099, versionen(rows), 2)] == [1, 2, 3, 5]
    with pytest.raises(sx.ImportFehler, match="LUECKEN"):
        sx.saison_wochen(2099, versionen(saison()), 2)                     # Woche 4 trägt Werte
    monkeypatch.setattr(sx, "LUECKEN", {(2099, 2)})
    with pytest.raises(sx.ImportFehler, match="LUECKEN"):                 # Lücke in der Regular Season
        sx.saison_wochen(2099, versionen(saison()), 2)


def test_ohne_finalen_stand_bricht_ab():
    rows = saison()
    rows[2] = dict(rows[2], week_over="0")
    with pytest.raises(sx.ImportFehler, match="kein finaler Stand"):
        sx.saison_wochen(2099, versionen(rows), 2)


@pytest.mark.parametrize("change, match", [
    ({"matchup_result": "loss"}, "matchup_result passt nicht"),         # Ergebnis widerspricht der Bilanz
    ({"total_wins": "2"}, "genau ein Spiel"),                            # Bilanz springt um zwei Spiele
    ({"total_pts": "101.00"}, "kumulierte Punkte"),                      # Summe wächst nicht um die Wochenpunkte
    ({"total_pts_against": "120.00"}, "nicht zu den Punkten"),           # Sieg mit weniger Punkten als der Gegner
    ({"total_pts_against": "-1.00"}, "PA fällt"),
    ({"breakdown_losses": "2"}, "All-Play"),                             # nur 8 Vergleiche
    ({"pts": "100.001"}, "zwei Stellen"),
])
def test_widersprueche_brechen_ab(change, match):
    rows = saison()
    rows[0] = dict(rows[0], **change)
    with pytest.raises(sx.ImportFehler, match=match):
        sx.saison_wochen(2099, versionen(rows), 2)


@pytest.mark.parametrize("change", [{"matchup_result": "win"}, {"total_wins": "2"}, {"breakdown_wins": "4"}])
def test_playoff_woche_mit_ergebnis_bilanz_oder_allplay_bricht_ab(change):
    rows = saison()
    rows[2] = dict(rows[2], **change)
    with pytest.raises(sx.ImportFehler, match="Playoff-Woche"):
        sx.saison_wochen(2099, versionen(rows), 2)


def test_fehlende_oder_ueberzaehlige_woche_bricht_ab():
    with pytest.raises(sx.ImportFehler, match="Wochen fehlen"):
        sx.saison_wochen(2099, versionen(saison()[:4]), 2)
    with pytest.raises(sx.ImportFehler, match="nach der letzten Playoff-Woche"):
        sx.saison_wochen(2099, versionen(saison() + [woche(6, "1.00")]), 2)


def test_fremdes_team_oder_andere_saisons_brechen_ab(monkeypatch):
    monkeypatch.setattr(sx, "SAISONS", range(2099, 2100))
    sx.alle_wochen(saison(), {2099: 2})
    with pytest.raises(sx.ImportFehler, match="team_id"):
        sx.alle_wochen(saison() + [dict(saison()[0], team_id="3")], {2099: 2})
    with pytest.raises(sx.ImportFehler, match="Saisons"):
        sx.alle_wochen(saison() + [woche(1, "1.00", season=2098)], {2099: 2, 2098: 2})


# ---------------------------------------------------------------- Prüfungen

def rs(season, week, pts, pa, result, ap=(5, 4, 0), phase="RS"):
    return {"season": season, "week": week, "phase": phase, "slot": 1, "pts": Decimal(pts),
            "bench_pts": Decimal("1.00"), "pts_against": Decimal(pa) if pa else None,
            "allplay_w": ap[0] if phase == "RS" else None, "allplay_l": ap[1] if phase == "RS" else None,
            "allplay_t": ap[2] if phase == "RS" else None, "opponent_slot": None, "result": result}


def test_vergleich_mit_team_weeks_und_games(monkeypatch):
    monkeypatch.setattr(sx, "VERGLEICH", (2099,))
    weeks = {2099: [rs(2099, 1, "100.00", "90.00", "W"), rs(2099, 2, "70.00", None, None, phase="PO")]}
    tw = [{"season": "2099", "week": "1", "slot": "1", "phase": "RS", "pts": "100.00", "bench_pts": "1.00",
           "allplay_w": "5", "allplay_l": "4", "allplay_t": "0", "result": "W"},
          {"season": "2099", "week": "2", "slot": "1", "phase": "PO", "pts": "70.00", "bench_pts": "1.00",
           "allplay_w": "", "allplay_l": "", "allplay_t": "", "result": ""},
          {"season": "2099", "week": "1", "slot": "5", "phase": "RS", "pts": "90.00", "bench_pts": "0.00",
           "allplay_w": "4", "allplay_l": "5", "allplay_t": "0", "result": "L"}]
    games = [{"season": "2099", "week": "1", "round": "Regular Season", "slot_a": "1", "slot_b": "5",
              "pts_a": "100.00", "pts_b": "90.00"}]
    assert sx.check_vergleich(weeks, tw, games) == 2
    with pytest.raises(sx.ImportFehler, match="team_weeks"):
        sx.check_vergleich(weeks, [dict(tw[0], allplay_w="6", allplay_l="3"), *tw[1:]], games)
    with pytest.raises(sx.ImportFehler, match="games"):
        sx.check_vergleich(weeks, tw, [dict(games[0], pts_b="91.00")])
    with pytest.raises(sx.ImportFehler, match="andere Wochen"):
        sx.check_vergleich(weeks, tw[:1], games)


def test_saison_wie_team_seasons(monkeypatch):
    monkeypatch.setattr(sx, "NEU", range(2099, 2100))
    weeks = {2099: [rs(2099, 1, "100.00", "90.00", "W"), rs(2099, 2, "80.00", "110.00", "L"),
                    rs(2099, 3, "500.00", None, None, phase="PO")]}
    ts = [{"season": "2099", "slot": "1", "w": "1", "l": "1", "pf": "180.00", "pa": "200.00"}]
    sx.check_saisons(weeks, ts)                                          # Playoff-Punkte zählen nicht zu PF
    for change in ({"pf": "180.01"}, {"pa": "199.99"}, {"w": "2", "l": "0"}):
        with pytest.raises(sx.ImportFehler, match="team_seasons"):
            sx.check_saisons(weeks, [dict(ts[0], **change)])


def hj_row(season, week, pts, pa, phase="RS"):
    return {"season": str(season), "week": str(week), "phase": phase, "pts": pts, "pts_against": pa}


def test_duelle_beide_richtungen_und_nur_dort(monkeypatch):
    """Erfundene Werte: Woche 1 ist das Duell (beide Richtungen), Woche 2 ein anderes Spiel."""
    monkeypatch.setattr(sx, "NEU", range(2099, 2100))
    monkeypatch.setattr(sx, "DUELLE", {(2099, 1)})
    weeks = {2099: [rs(2099, 1, "100.00", "90.00", "W"), rs(2099, 2, "80.00", "110.00", "L")]}
    hj = [hj_row(2099, 1, "90.00", "100.00"), hj_row(2099, 2, "120.00", "95.00")]
    got = sx.duelle(weeks, hj)
    assert [(g["slot_a"], g["slot_b"], g["pts_a"], g["pts_b"], g["winner_slot"], g["status"]) for g in got] == [
        (1, 2, Decimal("100.00"), Decimal("90.00"), 1, "final")]
    assert [w["opponent_slot"] for w in weeks[2099]] == [2, None]          # Gegner nur in der Woche des Duells
    with pytest.raises(sx.ImportFehler, match="Duelle"):                 # nur eine Richtung passt
        sx.duelle(weeks, [hj_row(2099, 1, "90.01", "100.00"), hj[1]])
    with pytest.raises(sx.ImportFehler, match="Duelle"):                 # Zufallstreffer in einer anderen Woche
        sx.duelle(weeks, [hj[0], hj_row(2099, 2, "120.00", "80.00")])


TS = [{"season": "2099", "slot": str(s), "team_name": name, "final_rank": str(rank)}
      for s, name, rank in ((1, "Team Eins", 3), (4, "Team Vier", 4), (6, "Team Sechs", 2), (7, "Team Sieben", 7),
                            (8, "Team Acht", 8))]


def letzte(season_rows, monkeypatch, opp="Team Vier", flag="1", rank_mine=3):
    monkeypatch.setattr(sx, "NEU", range(2099, 2100))
    weeks = {2099: [rs(2099, 1, "100.00", "90.00", "W"), rs(2099, 4, "150.00", None, None, phase="PO")]}
    ts = [dict(t, final_rank=str(rank_mine)) if t["slot"] == "1" else t for t in season_rows]
    rows = [{"teamid": "9", "oppteamname": opp, "winnerflag": flag, "signupdate": "2099-05-01"}]
    return sx.letzte_spiele(rows, weeks, ts, {2099: 1})


def test_letztes_spiel_aus_int_team(monkeypatch):
    [g] = letzte(TS, monkeypatch)
    assert (g["week"], g["round"], g["slot_a"], g["slot_b"], g["pts_a"], g["pts_b"], g["winner_slot"], g["status"],
            g["source"]) == (4, "Spiel um Platz 3", 1, 4, Decimal("150.00"), None, 1, "partial", "DSGVO-Auskunft")
    [g] = letzte(TS, monkeypatch, opp="Team Sieben", flag="0", rank_mine=8)   # Niederlage: der Gegner steht vorn
    assert (g["round"], g["slot_a"], g["slot_b"], g["pts_a"], g["pts_b"], g["winner_slot"]) == \
        ("Spiel um Platz 7", 7, 1, None, Decimal("150.00"), 7)


@pytest.mark.parametrize("kwargs, match", [
    ({"opp": "Unbekannt"}, "nicht eindeutig"),
    ({"opp": "Team Eins"}, "nicht eindeutig"),                           # gegen sich selbst
    ({"opp": "Team Acht"}, "kein Platzierungsspiel"),                    # Endplätze 3 und 8
    ({"opp": "Team Sechs"}, "kein Platzierungsspiel"),                   # Endplätze 2 und 3 (kein Paar 2k−1/2k)
    ({"flag": "0"}, "winnerflag passt nicht"),                           # Dritter verliert gegen Vierten
    ({"flag": "x"}, "winnerflag"),
])
def test_letztes_spiel_widersprueche(kwargs, match, monkeypatch):
    with pytest.raises(sx.ImportFehler, match=match):
        letzte(TS, monkeypatch, **kwargs)


def test_int_team_saisons_und_team(monkeypatch):
    monkeypatch.setattr(sx, "NEU", range(2099, 2100))
    weeks = {2099: [rs(2099, 4, "150.00", None, None, phase="PO")]}
    row = {"teamid": "9", "oppteamname": "Team Vier", "winnerflag": "1", "signupdate": "2099-05-01"}
    for rows, match in (([row, row], "doppelt"), ([dict(row, signupdate="2098-05-01")], "Saisons"),
                        ([dict(row, teamid="3")], "teamid"), ([dict(row, signupdate="05/01/2099")], "Datum")):
        with pytest.raises(sx.ImportFehler, match=match):
            sx.letzte_spiele(rows, weeks, TS, {2099: 1})


def test_matchups_ersetzt_nur_eigene_zeilen():
    """Zeilen anderer Quellen bleiben unverändert und in Reihenfolge; Zeilen dieser Quelle werden ersetzt; ein Spiel,
    das schon mit anderer Quelle dasteht, bricht ab."""
    shot = {"season": "2099", "week": "17", "round": "Final", "slot_a": "2", "slot_b": "6", "pts_a": "1.00",
            "pts_b": "0.50", "winner_slot": "2", "status": "final", "source": "Screenshot"}
    alt = dict(shot, week="3", slot_a="1", slot_b="9", source="DSGVO-Auskunft")
    neu = [sx.game_row(2099, 8, "Regular Season", (1, Decimal("3.00")), (2, Decimal("2.00")), 1, "final"),
           sx.game_row(2099, 17, "Spiel um Platz 7", (7, None), (1, Decimal("4.50")), 7, "partial")]
    text = sx.matchups_text([shot, alt], neu)
    assert text.splitlines() == [
        ",".join(sx.MATCHUPS),
        "2099,8,Regular Season,1,2,3.00,2.00,1,final,DSGVO-Auskunft",
        "2099,17,Final,2,6,1.00,0.50,2,final,Screenshot",
        "2099,17,Spiel um Platz 7,7,1,,4.50,7,partial,DSGVO-Auskunft"]
    with pytest.raises(sx.ImportFehler, match="steht schon"):
        sx.matchups_text([dict(shot, week="8", slot_a="2", slot_b="1")], neu)


# ---------------------------------------------------------------- main

def test_main_schreibt_und_prueft(tmp_path, monkeypatch, capsys):
    """Ablauf von main() mit erfundenem Inhalt (build umgangen): schreiben, --check grün, nach einer Änderung rot."""
    (tmp_path / "data" / "history").mkdir(parents=True)
    monkeypatch.setattr(sx.ef, "REPO_DIR", tmp_path)
    monkeypatch.setattr(sx, "build", lambda quellen: {"x.csv": "# Kopf\na,b\n1,2\n"})
    assert sx.main([str(tmp_path), str(tmp_path)]) == 0
    assert (tmp_path / "data" / "history" / "x.csv").read_bytes() == b"# Kopf\na,b\n1,2\n"
    assert sx.main([str(tmp_path), "--check"]) == 0 and "aktuell" in capsys.readouterr().out
    (tmp_path / "data" / "history" / "x.csv").write_bytes(b"a,b\n1,3\n")
    assert sx.main([str(tmp_path), "--check"]) == 1 and "weicht ab: x.csv" in capsys.readouterr().out


@pytest.mark.parametrize("text, match", [("", "kein Punktwert"), ("abc", "kein Punktwert"), ("1.005", "zwei Stellen")])
def test_punktwert_ohne_stille_rundung(text, match):
    assert sx.points("187.57") == Decimal("187.57") and sx.points("-1.00") == Decimal("-1.00")
    with pytest.raises(sx.ImportFehler, match=match):
        sx.points(text)


@pytest.mark.parametrize("text", ["", "-1", "1.0", "x"])
def test_zahl_nur_ziffern(text):
    assert sx.zahl("12") == 12
    with pytest.raises(sx.ImportFehler, match="keine Zahl"):
        sx.zahl(text)


def test_unbekannter_schalter_schreibt_nicht(tmp_path):
    """Ein vertippter Schalter bricht ab, statt die Dateien zu schreiben."""
    with pytest.raises(SystemExit) as stop:
        sx.main([str(tmp_path), "--chek"])
    assert stop.value.code == 2


def test_abbruch_schreibt_nichts(tmp_path, monkeypatch):
    (tmp_path / "data" / "history").mkdir(parents=True)
    monkeypatch.setattr(sx.ef, "REPO_DIR", tmp_path)
    def fehler(quellen):
        raise sx.ImportFehler("erfunden")
    monkeypatch.setattr(sx, "build", fehler)
    assert sx.main([str(tmp_path)]) == 1
    assert not list((tmp_path / "data" / "history").iterdir())
