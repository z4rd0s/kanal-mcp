#!/usr/bin/env python3
"""test_store_switching — Laufzeit-Store-Wechsel, Store-Roster (meta), Registry, Persistenz.

Laeuft komplett in temporaeren Verzeichnissen (Stores + State-Dir), ruehrt echte
Kanaldaten und die echte ~/.kanal nie an:

    python3 test_store_switching.py

Deckt ab: verbinde() bindet die Pfade zur Laufzeit um; der Store besitzt seinen
Roster (kanal.meta.json) mit Env-Fallback; Identitaet laesst sich beim Verbinden
setzen; der aktive Store wird pro Slot in aktiv.json gemerkt und beim (simulierten)
Neustart wieder aufgenommen; Registry anlegen/listen; das MCP-Werkzeug loest einen
registrierten NAMEN wie einen Pfad auf.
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
from pathlib import Path

if hasattr(sys.stdout, "buffer"):
    sys.stdout = io.TextIOWrapper(sys.stdout.buffer, encoding="utf-8",
                                  errors="replace", line_buffering=True)

BASE = Path(tempfile.mkdtemp(prefix="kanal-store-test-")).resolve()
atexit.register(shutil.rmtree, BASE, True)
STATE = BASE / "state"
HOME = BASE / "home-store"                 # Env-Default-Store (Fallback ohne meta)
os.environ["KANAL_DIR"] = str(HOME)
os.environ["KANAL_STATE_DIR"] = str(STATE)
os.environ["KANAL_WER"] = "chris,opus,kimi"
os.environ["KANAL_ICH"] = "opus"

import kanal_lib   # noqa: E402
import kanal_mcp   # noqa: E402

_ok = 0


def check(name: str, cond, extra: str = "") -> None:
    global _ok
    if not cond:
        print(f"  ✗ {name}  {extra}")
        sys.exit(1)
    _ok += 1
    print(f"  ✓ {name}")


def neustart(slot_ich: str = "opus"):
    """Prozess-Neustart nachbilden: Module mit dem Slot neu laden. Das ruft den
    Auto-Connect beim Import auf (liest aktiv.json fuer diesen Slot)."""
    os.environ["KANAL_ICH"] = slot_ich
    importlib.reload(kanal_lib)
    importlib.reload(kanal_mcp)
    return kanal_lib, kanal_mcp


def tool(mod, name):
    t = getattr(mod, name)
    return getattr(t, "fn", t)


def clear_aktiv():
    """aktiv.json loeschen, damit ein Szenario mit sauberem Env-Baseline startet
    (verbinde merkt pro Slot; ohne das Loeschen wuerde der naechste Neustart den
    gemerkten Store auto-verbinden und den Env-Fallback verdecken)."""
    (STATE / "aktiv.json").unlink(missing_ok=True)


def mk_store(name: str, wer=None, mensch: str = "") -> Path:
    """Store-Verzeichnis anlegen; mit meta, wenn wer angegeben ist."""
    d = BASE / name
    d.mkdir(parents=True, exist_ok=True)
    if wer is not None:
        meta = {"wer": wer}
        if mensch:
            meta["mensch"] = mensch
        (d / "kanal.meta.json").write_text(json.dumps(meta), encoding="utf-8")
    return d


# ---- meta laden ----------------------------------------------------------------
clear_aktiv()
lib, mcp = neustart("opus")
sd = mk_store("store-ad", wer=["chris", "ox", "opus", "kimi"], mensch="chris")
meta = lib.lade_meta(str(sd))
check("lade_meta liest den Roster", meta and set(meta["wer"]) == {"chris", "ox", "opus", "kimi"}, str(meta))
check("lade_meta liest den Menschen", meta.get("mensch") == "chris", str(meta))
check("lade_meta ohne meta-Datei = None", lib.lade_meta(str(HOME)) is None)

# ---- verbinde bindet die Pfade zur Laufzeit um ---------------------------------
lib.verbinde(str(sd))
check("verbinde setzt ROOT", lib.ROOT == sd, f"{lib.ROOT} != {sd}")
check("verbinde setzt LOG in den neuen Store", lib.LOG == sd / "kanal.jsonl", str(lib.LOG))
check("verbinde setzt GELESEN in den neuen Store", lib.GELESEN == sd / "gelesen.json", str(lib.GELESEN))

# ---- Store besitzt seinen Roster (meta gewinnt ueber Env) ----------------------
check("verbinde uebernimmt WER aus meta", set(lib.WER) == {"chris", "ox", "opus", "kimi"}, str(lib.WER))
check("verbinde uebernimmt MENSCH aus meta", lib.MENSCH == "chris", lib.MENSCH)

# ---- Roster-Gate: schreiben nur, wenn ich im Store-Roster stehe -----------------
clear_aktiv()
lib, mcp = neustart("opus")
fremd = mk_store("store-ohne-opus", wer=["chris", "ox", "kimi"])   # opus NICHT drin
lib.verbinde(str(fremd))
r = tool(mcp, "kanal_neu")("opus", "t-gate", "Darf opus hier?", teilnehmer="")
check("Roster-Gate: opus kann in fremdem Store nicht posten", "unbekannt" in r.lower() or "erlaubt" in r.lower(), r)

# ---- Identitaet beim Verbinden setzen ------------------------------------------
clear_aktiv()
lib, mcp = neustart("opus")
sd2 = mk_store("store-ad-2", wer=["chris", "ox", "opus"], mensch="chris")
lib.verbinde(str(sd2), ich="ox")
check("verbinde(ich=...) setzt die Identitaet", lib.ICH == "ox", str(lib.ICH))
r = tool(mcp, "kanal_neu")("ox", "t-ox", "Frage von ox mit Zahl 1?", teilnehmer="ox")
check("als ox posten klappt nach Identitaetswechsel", "abgelegt" in r or "Teilnehmer" in r, r)
check("Nachricht landet im neuen Store", (sd2 / "kanal.jsonl").exists() and "t-ox" in (sd2 / "kanal.jsonl").read_text())
check("alte Stores unberuehrt", not (sd / "kanal.jsonl").exists())

# ---- Meta-loser Store: HOME behaelt Env-Roster, FREMD wird read-only -----------
clear_aktiv()
lib, mcp = neustart("opus")
nometa = mk_store("store-nometa")     # fremd, keine meta
lib.verbinde(str(nometa))
check("meta-loser FREMD-Store -> leerer Roster (read-only)", lib.WER == (), str(lib.WER))
home_dir = Path(HOME)
home_dir.mkdir(parents=True, exist_ok=True)
lib.verbinde(str(home_dir))
check("meta-loser HOME-Store behaelt Env-Roster (Rueckwaertskompat)",
      set(lib.WER) == {"chris", "opus", "kimi"}, str(lib.WER))

# ---- Persistenz pro Slot + Auto-Connect beim Neustart --------------------------
clear_aktiv()
lib, mcp = neustart("opus")
lib.verbinde(str(sd), ich="opus")
aktiv = json.loads((STATE / "aktiv.json").read_text())
schluessel = lib._slot_key()
check("aktiv.json merkt Pfad+Identitaet je (Slot@Home)",
      aktiv.get(schluessel, {}).get("pfad") == str(sd.resolve())
      and aktiv[schluessel].get("ich") == "opus" and "@" in (schluessel or ""),
      f"{schluessel} / {aktiv}")
lib, mcp = neustart("opus")            # Neustart mit demselben Slot
check("Neustart nimmt den gemerkten Store wieder auf",
      Path(lib.ROOT).resolve() == sd.resolve(), f"{lib.ROOT} != {sd}")

# ---- Registry: anlegen + listen ------------------------------------------------
lib, mcp = neustart("opus")
neu = BASE / "frischer-store"
info = lib.store_anlegen(str(neu), name="frisch", wer=["chris", "opus"], mensch="chris")
check("store_anlegen erstellt das Verzeichnis", neu.is_dir())
check("store_anlegen schreibt meta", (neu / "kanal.meta.json").exists())
liste = lib.stores_liste()
check("stores_liste kennt den neuen Store", liste.get("frisch") == str(neu), str(liste))

# ---- MCP-Werkzeug loest einen registrierten Namen auf --------------------------
lib, mcp = neustart("opus")
r = tool(mcp, "kanal_verbinden")("frisch")           # Name statt Pfad
check("kanal_verbinden loest den Namen auf", lib.ROOT == neu, f"{lib.ROOT} != {neu}")

# ===== v2 (Roast-Fixes) ========================================================

# ---- H1: kein Roster-Carryover beim Wechsel auf einen meta-losen Store ----------
clear_aktiv()
lib, mcp = neustart("opus")                        # ENV_WER = chris,opus,kimi
meta_store = mk_store("h1-meta", wer=["chris", "opus-agent", "kimi-agent"], mensch="chris")
lib.verbinde(str(meta_store), merken=False)
check("H1-Zwischenschritt: Roster kommt aus meta",
      set(lib.WER) == {"chris", "opus-agent", "kimi-agent"}, str(lib.WER))
nometa2 = mk_store("h1-nometa")                     # fremd, keine meta
lib.verbinde(str(nometa2), merken=False)
check("H1: meta-loser Fremd-Store -> KEIN Carryover (kein opus-agent, leerer Roster)",
      "opus-agent" not in lib.WER and lib.WER == (), str(lib.WER))
check("H1: MENSCH ist unbekannt (None) im meta-losen Fremd-Store", lib.MENSCH is None, str(lib.MENSCH))

# ---- C1: lib-Import ohne Seiteneffekt; Auto-Connect nur im Server + projekt-scoped
clear_aktiv()
lib, mcp = neustart("opus")
cstore = mk_store("c1-store", wer=["chris", "opus"], mensch="chris")
lib.verbinde(str(cstore))                           # merkt unter slot@home
key = lib._slot_key()
aktiv = json.loads((STATE / "aktiv.json").read_text())
check("C1: aktiv.json ist projekt-scoped (slot@home)", key in aktiv and "@" in key, f"{key} / {aktiv}")
importlib.reload(lib)                               # NUR lib neu laden
check("C1: lib-Import allein verbindet NICHT (kein Seiteneffekt)",
      Path(lib.ROOT).resolve() == Path(HOME).resolve(), str(lib.ROOT))
importlib.reload(mcp)                               # Server-Import fuehrt Auto-Connect aus
check("C1: Server-Import nimmt den gemerkten Store auf",
      Path(lib.ROOT).resolve() == cstore.resolve(), str(lib.ROOT))

# ---- H2: Identitaet muss im Ziel-Roster stehen ---------------------------------
clear_aktiv()
lib, mcp = neustart("opus")
h2 = mk_store("h2-store", wer=["chris", "opus"], mensch="chris")
try:
    lib.verbinde(str(h2), ich="mallory")
    check("H2: ich ausserhalb des Rosters abgelehnt", False, "keine Exception")
except ValueError:
    check("H2: ich ausserhalb des Rosters abgelehnt", True)

# ---- H2: Entscheider-Identitaet nicht per Verbinden uebernehmbar ----------------
clear_aktiv()
lib, mcp = neustart("opus")                         # Start-Slot opus
try:
    lib.verbinde(str(h2), ich="chris")              # chris = Entscheider von h2
    check("H2: Entscheider-Uebernahme durch Fremd-Slot abgelehnt", False, "keine Exception")
except ValueError:
    check("H2: Entscheider-Uebernahme durch Fremd-Slot abgelehnt", True)
clear_aktiv()
lib, mcp = neustart("chris")                         # chris-Session darf chris sein
info = lib.verbinde(str(h2), ich="chris")
check("H2: chris-Session darf als chris verbinden", info["ich"] == "chris", str(info))

# ---- H3: store_anlegen schuetzt existierende Stores + Roster -------------------
clear_aktiv()
lib, mcp = neustart("opus")
live = BASE / "h3-live"
live.mkdir()
(live / "kanal.jsonl").write_text(
    '{"nr":1,"von":"opus","thread":"x","haltung":"frage","text":"a?"}\n', encoding="utf-8")
try:
    lib.store_anlegen(str(live), name="hijack", wer=["opus"], mensch="opus")
    check("H3: Anlegen auf existierendem Store abgelehnt", False, "keine Exception")
except ValueError:
    check("H3: Anlegen auf existierendem Store abgelehnt", True)
try:
    lib.store_anlegen(str(BASE / "h3-badmensch"), name="bad", wer=["opus", "kimi"], mensch="chris")
    check("H3: mensch ausserhalb Roster abgelehnt", False, "keine Exception")
except ValueError:
    check("H3: mensch ausserhalb Roster abgelehnt", True)
info = lib.store_anlegen(str(BASE / "h3-agentonly"), name="agentonly", wer=["opus", "kimi"], mensch="opus")
check("H3: rein-agentischer Store erlaubt (chris nicht Pflicht)", info["mensch"] == "opus", str(info))
try:
    lib.store_anlegen(str(BASE / "h3-dup2"), name="agentonly", wer=["opus"], mensch="opus")
    check("H3: Registry-Namenskollision abgelehnt", False, "keine Exception")
except ValueError:
    check("H3: Registry-Namenskollision abgelehnt", True)

# ---- M1: beitreten/verlassen brauchen ICH im Roster ----------------------------
clear_aktiv()
lib, mcp = neustart("opus")
excl = mk_store("m1-store", wer=["chris", "kimi"])   # opus NICHT drin
lib.verbinde(str(excl))                              # ohne ich -> ICH bleibt opus
r = tool(mcp, "kanal_beitreten")("egal")
check("M1: beitreten ohne Roster-Mitgliedschaft abgelehnt", "Roster" in r, r)

# ---- M2: Spiegel nutzt Code-Verzeichnis, nicht den Store -----------------------
clear_aktiv()
lib, mcp = neustart("opus")
other = mk_store("m2-store", wer=["chris", "opus"], mensch="chris")
lib.verbinde(str(other))
check("M2: CODE_DIR ist das Skriptverzeichnis, nicht ROOT",
      Path(mcp.CODE_DIR).resolve() == Path(mcp.__file__).resolve().parent
      and Path(mcp.CODE_DIR).resolve() != Path(lib.ROOT).resolve(),
      f"{mcp.CODE_DIR} vs {lib.ROOT}")

# ---- L1: Nicht-Store-Verzeichnis und leeres Ziel werden abgelehnt ---------------
clear_aktiv()
lib, mcp = neustart("opus")
plain = BASE / "l1-plain"
plain.mkdir()
r = tool(mcp, "kanal_verbinden")(str(plain))
check("L1: Nicht-Store-Verzeichnis abgelehnt", "FEHLER" in r, r)
r = tool(mcp, "kanal_verbinden")("")
check("L1: leeres Ziel abgelehnt", "FEHLER" in r, r)

# ===== v3 (Re-Roast-Fixes) =====================================================

# ---- v3-1a: _auto_verbinde adoptiert kein Nicht-Store-Verzeichnis --------------
clear_aktiv()
lib, mcp = neustart("opus")
gemerkt = mk_store("v3-gemerkt", wer=["chris", "opus"], mensch="chris")
lib.verbinde(str(gemerkt))                          # merkt gemerkt
(gemerkt / "kanal.meta.json").unlink()              # Store „entkernen" -> nur noch leerer Ordner
check("v3-Vorbedingung: jetzt kein Store mehr", not lib.ist_store(str(gemerkt)))
lib, mcp = neustart("opus")                         # Server-Neustart -> Auto-Connect
check("v3-1a: Neustart adoptiert entkernten Ordner NICHT (bleibt HOME)",
      Path(lib.ROOT).resolve() == Path(HOME).resolve(), str(lib.ROOT))

# ---- v3-1b: store_anlegen re-stempelt einen meta-only-Store nicht ---------------
clear_aktiv()
lib, mcp = neustart("opus")
mo = lib.store_anlegen(str(BASE / "v3-metaonly"), name="metaonly", wer=["chris", "opus"], mensch="chris")
try:
    lib.store_anlegen(str(BASE / "v3-metaonly"), name="metaonly2", wer=["opus"], mensch="opus")
    check("v3-1b: meta-only-Store nicht ohne ueberschreiben re-stempelbar", False, "keine Exception")
except ValueError:
    check("v3-1b: meta-only-Store nicht ohne ueberschreiben re-stempelbar", True)

# ---- v3-2: meta-loser FREMD-Store ist read-only (kein Post) ---------------------
clear_aktiv()
lib, mcp = neustart("opus")
fremd_nometa = mk_store("v3-fremd-nometa")          # fremd, keine meta
lib.verbinde(str(fremd_nometa))
r = tool(mcp, "kanal_neu")("opus", "v3t", "Darf opus hier posten?", teilnehmer="")
check("v3-2: Post in meta-losen Fremd-Store abgelehnt (leerer Roster)",
      "unbekannt" in r.lower() or "erlaubt" in r.lower(), r)

# ---- v3-3: Persistenz ist best-effort (nicht-schreibbares STATE_DIR) -------------
clear_aktiv()
lib, mcp = neustart("opus")
sperr_datei = BASE / "v3-statefile"
sperr_datei.write_text("bin kein Verzeichnis", encoding="utf-8")
alt_state = lib.STATE_DIR
lib.STATE_DIR = sperr_datei                          # mkdir darauf wirft FileExistsError (OSError)
ziel = mk_store("v3-beststore", wer=["chris", "opus"], mensch="chris")
info = lib.verbinde(str(ziel))                       # darf NICHT werfen, muss trotzdem wechseln
check("v3-3: Wechsel gelingt trotz nicht-schreibbarem STATE_DIR",
      Path(lib.ROOT).resolve() == ziel.resolve(), str(lib.ROOT))
lib.STATE_DIR = alt_state

# ---- v3-4: Registry-Kollision legt keinen Waisen-Ordner an ----------------------
clear_aktiv()
lib, mcp = neustart("opus")
lib.store_anlegen(str(BASE / "v3-nameA"), name="kollname", wer=["opus"], mensch="opus")
waise = BASE / "v3-nameB"
try:
    lib.store_anlegen(str(waise), name="kollname", wer=["opus"], mensch="opus")
    check("v3-4: Namenskollision abgelehnt", False, "keine Exception")
except ValueError:
    check("v3-4: Namenskollision abgelehnt", True)
check("v3-4: bei Kollision KEIN Waisen-Ordner angelegt", not waise.exists(), str(waise))

# ---- v3-6: verbinde(ich="") laesst ICH unveraendert -----------------------------
clear_aktiv()
lib, mcp = neustart("opus")
z2 = mk_store("v3-ich", wer=["chris", "opus"], mensch="chris")
lib.verbinde(str(z2), ich="")
check("v3-6: leeres ich laesst Identitaet unveraendert", lib.ICH == "opus", str(lib.ICH))

# ===== v4 (Delta-Roast-Fixes) ==================================================

# ---- v4-H1: meta-loser Fremd-Store ist auch fuer die MENSCH-Session read-only ---
clear_aktiv()
lib, mcp = neustart("chris")                         # ICH==ENV_MENSCH==chris
fremd_ro = mk_store("v4-fremd-ro")                   # fremd, keine meta -> MENSCH=None
lib.verbinde(str(fremd_ro))
check("v4-H1: MENSCH im Fremd-meta-los-Store ist None (kein Entscheider)", lib.MENSCH is None, str(lib.MENSCH))
r = tool(mcp, "kanal_beitreten")("egal")
check("v4-H1: chris kann im Fremd-meta-los-Store nicht beitreten/entscheiden", "Roster" in r, r)

# ---- v4-H2: Entscheider-Uebernahme per klebender (mitgeschleppter) Identitaet ----
clear_aktiv()
lib, mcp = neustart("opus")                          # SLOT=opus
storeC = mk_store("v4-C", wer=["alice", "bob"], mensch="bob")
lib.verbinde(str(storeC), ich="alice")               # legal: alice != bob
check("v4-H2-Vorbedingung: ICH=alice gesetzt", lib.ICH == "alice", str(lib.ICH))
storeD = mk_store("v4-D", wer=["alice", "carol"], mensch="alice")
try:
    lib.verbinde(str(storeD))                        # OHNE ich: alice waere Entscheider von D
    check("v4-H2: Carryover-Entscheider-Uebernahme abgelehnt", False, "keine Exception")
except ValueError:
    check("v4-H2: Carryover-Entscheider-Uebernahme abgelehnt", True)

# ---- v4-M1: read-only-Besuch schreibt keine Marken in den Fremd-Store -----------
clear_aktiv()
lib, mcp = neustart("opus")
ausschluss = mk_store("v4-ausschluss", wer=["chris", "kimi"], mensch="chris")   # opus NICHT drin
(ausschluss / "kanal.jsonl").write_text(
    '{"nr":1,"zeit":"2026-08-24T00:00:00Z","von":"chris","thread":"t","haltung":"frage","text":"hallo?"}\n',
    encoding="utf-8")
lib.verbinde(str(ausschluss))                         # ICH=opus NICHT im Roster
tool(mcp, "kanal_lesen")("")
check("v4-M1: read-only-Besuch legt kein gelesen.json an",
      not (ausschluss / "gelesen.json").exists(), str(list(ausschluss.iterdir())))

# ---- v4-M2: Persistenz-Fehlschlag wird im Tool-Text gemeldet --------------------
clear_aktiv()
lib, mcp = neustart("opus")
sf = BASE / "v4-statefile"
sf.write_text("kein Verzeichnis", encoding="utf-8")
alt = lib.STATE_DIR
lib.STATE_DIR = sf
ziel4 = mk_store("v4-ziel", wer=["chris", "opus"], mensch="chris")
r = tool(mcp, "kanal_verbinden")(str(ziel4))
check("v4-M2: Tool meldet nicht-gemerkte Persistenz", "gemerkt" in r.lower(), r)
lib.STATE_DIR = alt

print(f"\n{_ok} Tests bestanden")
