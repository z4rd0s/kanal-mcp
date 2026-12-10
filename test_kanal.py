#!/usr/bin/env python3
"""test_kanal — Regressionstests fuer den Kanal (Speicher, Teilnahme, Marken, Regeln).

Laeuft komplett in einem temporaeren KANAL_DIR, ruehrt echte Daten nie an:

    python3 test_kanal.py

Deckt ab: themenbezogene Zustellung, Schreibschutz, Beitritt/Verlassen,
@-Erwaehnung (inkl. Fehlzuendung bei E-Mail), pro-Thread-Lesemarken,
Altformat-Migration (Zeitmarke + CLI-"bis"), Identitaetspruefung, kaputte Zeilen,
monotone Sequenznummern und paralleles Marken-Setzen (Race-Schutz).
"""
from __future__ import annotations

import atexit
import importlib
import io
import json
import os
import shutil
import sys
import tempfile
import threading
from pathlib import Path

# Die Windows-Konsole kodiert cp1252 — das Haken-Zeichen der Testausgabe (U+2713)
# laesst print() dort mit UnicodeEncodeError scheitern, und die Suite bricht ab,
# BEVOR sie einen Fehlschlag melden koennte. Ausgabekanal, nicht Testkern:
# siehe WECKVORRICHTUNG.md, "Ein Instrument scheitert an seinen Raendern".
if hasattr(sys.stdout, "buffer"):
    sys.stdout = io.TextIOWrapper(sys.stdout.buffer, encoding="utf-8",
                                  errors="replace", line_buffering=True)

TMP = Path(tempfile.mkdtemp(prefix="kanal-test-"))
atexit.register(shutil.rmtree, TMP, True)   # auch bei sys.exit() hinter sich aufräumen
os.environ["KANAL_DIR"] = str(TMP)
os.environ["KANAL_WER"] = "chris,opus,kimi"
os.environ.pop("KANAL_ICH", None)

import kanal_lib  # noqa: E402
import kanal_mcp  # noqa: E402

_ok = 0


def check(name: str, cond, extra: str = "") -> None:
    global _ok
    if not cond:
        print(f"  ✗ {name}  {extra}")
        sys.exit(1)
    _ok += 1
    print(f"  ✓ {name}")


def als(wer: str | None) -> dict:
    """Module mit einer anderen Identitaet neu laden (jeder MCP-Client ist ein
    eigener Prozess mit eigenem KANAL_ICH — das bildet das nach)."""
    if wer is None:
        os.environ.pop("KANAL_ICH", None)
    else:
        os.environ["KANAL_ICH"] = wer
    importlib.reload(kanal_lib)
    importlib.reload(kanal_mcp)
    ns = {"lib": kanal_lib}
    for name in ("kanal_neu", "kanal_sagen", "kanal_offen", "kanal_lesen",
                 "kanal_ungelesen", "kanal_beitreten", "kanal_verlassen", "kanal_zu"):
        t = getattr(kanal_mcp, name)
        ns[name] = getattr(t, "fn", t)
    return ns


def log() -> list:
    return [json.loads(z) for z in (TMP / "kanal.jsonl").read_text().splitlines() if z.strip()]


# ---- Aufbau -------------------------------------------------------------------
opus = als("opus")
r = opus["kanal_neu"]("opus", "thema-a", "Welche Architektur?", teilnehmer="opus,kimi")
check("eingeschraenkter Thread angelegt", "Teilnehmer: kimi, opus" in r, r)
opus["kanal_neu"]("opus", "solo", "Interne Frage von opus", teilnehmer="opus")
opus["kanal_neu"]("opus", "offen-frage", "Oeffentliche Frage an alle")
opus["kanal_sagen"]("opus", "solo", "befund", "Erste Zahl 42 aus Job 7")
opus["kanal_sagen"]("opus", "offen-frage", "befund", "Wert 3.14 gemessen")

# ---- Themenbezogene Zustellung -------------------------------------------------
kimi = als("kimi")
lib = kimi["lib"]
threads_kimi = {m["thread"] for m in lib.ungelesen("kimi")}
check("kimi sieht thema-a und offen-frage", {"thema-a", "offen-frage"} <= threads_kimi, str(threads_kimi))
check("kimi sieht solo NICHT", "solo" not in threads_kimi, str(threads_kimi))
chris = als("chris")
check("chris (Router) sieht auch solo",
      "solo" in {m["thread"] for m in chris["lib"].ungelesen("chris")})

# ---- Schreibschutz + Beitritt ---------------------------------------------------
kimi = als("kimi")
r = kimi["kanal_sagen"]("kimi", "solo", "frage", "Darf ich hier schreiben?")
check("Schreiben ohne Teilnahme abgelehnt", "nicht Teilnehmer" in r, r)
check("Beitritt klappt", "beigetreten" in kimi["kanal_beitreten"]("solo"))
r = kimi["kanal_sagen"]("kimi", "solo", "frage", "Jetzt bin ich dabei, ok?")
check("Schreiben nach Beitritt klappt", "abgelegt" in r, r)

# ---- @-Erwaehnung ---------------------------------------------------------------
opus = als("opus")
opus["kanal_neu"]("opus", "thema-c", "Dritte Frage", teilnehmer="opus")
r = opus["kanal_sagen"]("opus", "thema-c", "frage", "@kimi was meinst du dazu?")
check("@-Erwaehnung holt in den Thread", "kimi per @ geholt" in r, r)
r = opus["kanal_sagen"]("opus", "thema-c", "frage", "Schreib an max@kimi.example, nicht ins System.")
check("E-Mail loest KEINE Erwaehnung aus",
      sum(1 for m in log() if m.get("art") == "beitritt" and m["thread"] == "thema-c") == 1)
kimi = als("kimi")
check("kimi sieht thema-c nach @-Erwaehnung",
      any(m["thread"] == "thema-c" and not m.get("art")
          for m in kimi["lib"].ungelesen("kimi")))

# ---- Pro-Thread-Marken -----------------------------------------------------------
kimi = als("kimi")
u = kimi["lib"].ungelesen("kimi")
kimi["kanal_lesen"]("thema-c")
u2 = kimi["lib"].ungelesen("kimi")
check("Lesen in thema-c laesst andere Threads ungelesen",
      {m["thread"] for m in u2} == ({m["thread"] for m in u} - {"thema-c"}),
      f"{[m['thread'] for m in u]} -> {[m['thread'] for m in u2]}")

# ---- Verlassen -------------------------------------------------------------------
check("Verlassen klappt", "verlassen" in kimi["kanal_verlassen"]("offen-frage"))
opus = als("opus")
opus["kanal_sagen"]("opus", "offen-frage", "befund", "Neue Zahl 2.71 nachgereicht")
kimi = als("kimi")
check("nach Verlassen keine Meldung aus offen-frage",
      "offen-frage" not in {m["thread"] for m in kimi["lib"].ungelesen("kimi")})
r = kimi["kanal_beitreten"]("offen-frage")
check("Rueckkehr nach Verlassen klappt", "beigetreten" in r, r)
check("nach Rueckkehr wieder ungelesen",
      "offen-frage" in {m["thread"] for m in kimi["lib"].ungelesen("kimi")})

# ---- MENSCH: verlassen stoppt Zustellung, nicht Sicht -----------------------------
chris = als("chris")
check("chris kann ebenfalls verlassen", "verlassen" in chris["kanal_verlassen"]("solo"))
opus = als("opus")
opus["kanal_sagen"]("opus", "solo", "befund", "Noch eine Zahl: 7")
chris = als("chris")
check("verlassener Thread bleibt fuer chris stumm",
      "solo" not in {m["thread"] for m in chris["lib"].ungelesen("chris")})
r = chris["kanal_lesen"]("solo")
check("lesen kann chris den Thread weiterhin", "Noch eine Zahl" in r, r[:80])

# ---- kanal_offen zeigt die WIRKLICHEN Teilnehmer ----------------------------------
opus = als("opus")
r = opus["kanal_offen"]()
zeile = [z for z in r.splitlines() if z.startswith("── offen-frage")]
check("offen zeigt Teilnehmer nach Rueckkehr korrekt",
      zeile and "kimi" in zeile[0] and "opus" in zeile[0], zeile[0] if zeile else r[:120])

# ---- Identitaet + Schliessen -------------------------------------------------------
opus = als("opus")
r = opus["kanal_sagen"]("chris", "thema-a", "entscheidung", "gefaehrlich")
check("opus kann nicht als chris schreiben", "Identitaet" in r, r)
r = opus["kanal_zu"]("thema-a", "opus will schliessen")
check("opus kann nicht schliessen", "Regel 4" in r, r)
chris = als("chris")
r = chris["kanal_zu"]("thema-a", "So wird es gebaut.")
check("chris schliesst", "geschlossen" in r, r)
r = chris["kanal_sagen"]("chris", "thema-a", "frage", "zu spaet")
check("geschlossener Thread nimmt nichts mehr an", "geschlossen" in r, r)

# ---- Thread-Namen sind Adressen, kein Freitext -----------------------------------
opus = als("opus")
r = opus["kanal_neu"]("opus", "", "Frage ohne Namen?")
check("leerer Thread-Name abgelehnt", "ungueltig" in r or "ungültig" in r, r)
r = opus["kanal_neu"]("opus", "Mein Thema", "Frage mit Leerzeichen?")
check("Leerzeichen abgelehnt, mit Vorschlag", "mein-thema" in r, r)
r = opus["kanal_neu"]("opus", "Thema-A", "Grossschreibung?")
check("Grossschreibung abgelehnt", "ungueltig" in r or "ungültig" in r, r)

# ---- Identitaetswarnung ohne KANAL_ICH ---------------------------------------------
anonym = als(None)
r = anonym["kanal_sagen"]("opus", "offen-frage", "befund", "Wert 6.28 ohne Identitaet")
check("ohne KANAL_ICH: Warnung statt lautlosem Durchwinken",
      "KANAL_ICH ist nicht gesetzt" in r and "abgelegt" in r, r)

# ---- Regeln 2 und 3 (ueber die gemeinsame validiere) --------------------------------
lib = als("opus")["lib"]
msgs = lib.lade()
check("Regel 2: Zustimmung ohne Grund abgelehnt",
      lib.validiere(msgs, "opus", "offen-frage", "zustimmung", "ja klar") is not None)
check("Regel 3: Befund ohne Zahl abgelehnt",
      lib.validiere(msgs, "opus", "offen-frage", "befund", "sieht gut aus") is not None)
check("Regel 3: Befund mit Zahl ok",
      lib.validiere(msgs, "opus", "offen-frage", "befund", "n=5 Messungen") is None)

# ---- Altformate der Marken ----------------------------------------------------------
roh = json.loads((TMP / "gelesen.json").read_text())
roh["kimi"] = "9999-01-01T00:00:00Z"          # altes String-Format
roh["bis"] = "9999-01-01T00:00:00Z"           # alter CLI-Schluessel des Menschen
(TMP / "gelesen.json").write_text(json.dumps(roh))
kimi = als("kimi")
check("Altformat-Zeitmarke wird umgerechnet", kimi["lib"].ungelesen("kimi") == [])
chris = als("chris")
check('CLI-Altbestand "bis" gilt als Marke des Menschen',
      chris["lib"].ungelesen("chris") == [],
      str([m["thread"] for m in chris["lib"].ungelesen("chris")]))

# ---- Robustheit: kaputte Zeile, monotone nr, Race ------------------------------------
with (TMP / "kanal.jsonl").open("a") as f:
    f.write('{"kaputte zeile"\n')              # kein valides JSON
lib = als("opus")["lib"]
msgs = lib.lade()
check("kaputte Zeile blockiert den Kanal nicht", any(m.get("thread") == "solo" for m in msgs))
vorher = max(m["nr"] for m in msgs)
rec = lib.anhaengen({"zeit": lib.jetzt(), "von": "opus", "thread": "offen-frage",
                     "haltung": "befund", "text": "Zahl 4711"})
check("Sequenznummer steigt monoton", rec["nr"] > vorher, f"{vorher} -> {rec['nr']}")
nrs = [m["nr"] for m in lib.lade()]
check("Sequenznummern sind eindeutig", len(nrs) == len(set(nrs)))

# Paralleles Marken-Setzen: ohne Sperre verloren sich zwei Leser gegenseitig die Marken.
lib.marke_setzen("opus", {}, msgs)             # Datei anlegen/normalisieren
fehler = []

def setze(wer, th, n):
    try:
        for i in range(1, n + 1):
            lib.marke_setzen(wer, {th: i}, msgs)
    except Exception as e:  # noqa: BLE001
        fehler.append(e)

t1 = threading.Thread(target=setze, args=("opus", "thema-x", 20))
t2 = threading.Thread(target=setze, args=("kimi", "thema-y", 20))
t1.start(); t2.start(); t1.join(); t2.join()
mk = json.loads((TMP / "gelesen.json").read_text())
check("parallele Marken-Updates verlieren nichts",
      not fehler and mk["opus"]["thema-x"] == 20 and mk["kimi"]["thema-y"] == 20,
      str(mk))

# ---- Lane-Identitaeten einer Instanz (chris 10.12.2026: eine dsh-Instanz, alle Lanes) ----
os.environ["KANAL_WER"] = "chris,opus,kimi,dsh,dsh-lane-a,dsh-lane-b"
opus = als("opus")
opus["kanal_neu"]("opus", "lane-a-thema", "Stand Lane A?", teilnehmer="opus,dsh-lane-a")
opus["kanal_neu"]("opus", "lane-b-thema", "Stand Lane B?", teilnehmer="opus,dsh-lane-b")
inst = als("dsh-lane-a")                     # Overlay-Identitaet einer Lane, Prozess fuehrt aber mehrere
r = inst["kanal_sagen"]("dsh-lane-b", "lane-b-thema", "befund", "Lane B Stand 3 von 4")
check("Instanz darf als eigene Schwester-Lane schreiben", "abgelegt" in r, r)
r = inst["kanal_sagen"]("opus", "lane-b-thema", "befund", "Wert 1 als opus")
check("Instanz darf NICHT als anderer Agent schreiben", "Identitaet" in r, r)
r = inst["kanal_sagen"]("chris", "lane-b-thema", "befund", "Wert 1 als chris")
check("Instanz darf NICHT als Mensch schreiben", "Identitaet" in r, r)
basis = als("dsh")
r = basis["kanal_sagen"]("dsh-lane-a", "lane-a-thema", "befund", "Lane A Stand 2 von 4")
check("Basis-Identitaet darf als eigene Lane schreiben", "abgelegt" in r, r)
r = basis["kanal_sagen"]("dshx-lane-a", "lane-a-thema", "befund", "Wert 2")
check("Praefix-Trick (dshx-) abgelehnt", "unbekannt" in r or "Identitaet" in r, r)
check("darf_als: fremde Basis-Lane abgelehnt", not kanal_lib.darf_als("dsh", "kimi-lane-a"))
check("darf_als: leere Lane abgelehnt", not kanal_lib.darf_als("dsh", "dsh-lane-"))
opus = als("opus")
opus["kanal_sagen"]("opus", "lane-a-thema", "frage", "@dsh-lane-a weiter?")
opus["kanal_sagen"]("opus", "lane-b-thema", "frage", "@dsh-lane-b weiter?")
basis = als("dsh")
r = basis["kanal_ungelesen"](als="dsh-lane-a")
koerper = r.split("neue Nachricht(en) fuer dsh-lane-a", 1)[-1]   # ohne Banner
check("ungelesen als Lane A liefert nur Lane-A-Thread",
      "lane-a-thema" in koerper and "lane-b-thema" not in koerper, r)
r = basis["kanal_ungelesen"](als="dsh-lane-b")
check("Lane B hat eigene Lesemarke (nicht von A verbraucht)", "lane-b-thema" in r, r)
r = basis["kanal_ungelesen"](als="dsh-lane-a")
check("Lane-A-Marke gesetzt", "Nichts Neues fuer dsh-lane-a" in r, r)
r = basis["kanal_ungelesen"](als="opus")
check("ungelesen als fremder Agent abgelehnt", "Identitaet" in r, r)
r = basis["kanal_beitreten"]("lane-b-thema", als="dsh-lane-a")
check("beitreten als eigene Lane", "dsh-lane-a ist 'lane-b-thema' beigetreten" in r, r)
r = basis["kanal_lesen"]("lane-a-thema", als="kimi")
check("lesen als fremder Agent abgelehnt", "Identitaet" in r, r)

r = basis["kanal_neu"]("dsh-lane-b", "lane-b-neu", "Neue Frage von Lane B?")
check("kanal_neu als eigene Lane", "eröffnet" in r, r)
r = basis["kanal_verlassen"]("lane-b-thema", als="dsh-lane-a")
check("verlassen als eigene Lane", "dsh-lane-a hat 'lane-b-thema' verlassen" in r, r)
opus = als("opus")
opus["kanal_sagen"]("opus", "lane-a-thema", "frage", "@dsh-lane-a noch da?")
basis = als("dsh")
r = basis["kanal_offen"]()
check("Banner meldet Ungelesenes der eigenen Lane", "fuer dsh-lane-a" in r and 'als=\"dsh-lane-a\"' in r, r[:300])
r = basis["kanal_lesen"]("lane-a-thema", als="dsh-lane-a")
r = basis["kanal_ungelesen"](als="dsh-lane-a")
koerper = r.split("fuer dsh-lane-a (", 1)[-1] if "fuer dsh-lane-a (" in r else r
check("lesen(als=Lane) rueckt die Lane-Marke vor", "[lane-a-thema]" not in koerper, r)
os.environ["KANAL_WER"] = "chris,opus,kimi,dsh,dsh-lane-a,dsh-lane-b,chris-lane-x"
os.environ["KANAL_MENSCH"] = "chris-lane-x"
importlib.reload(kanal_lib)
check("darf_als: nie der Mensch, auch mit -lane- im Namen", not kanal_lib.darf_als("chris", "chris-lane-x"))
os.environ.pop("KANAL_MENSCH", None)
anonym = als(None)
r = anonym["kanal_ungelesen"](als="dsh-lane-a")
check("als ohne KANAL_ICH abgelehnt", "nicht gesetzt" in r, r)

print(f"\n{_ok} Tests bestanden")
