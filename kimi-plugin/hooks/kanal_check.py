#!/usr/bin/env python3
"""kanal_check — Kimi-Code-Hook: ungelesene Kanal-Nachrichten melden.

TEAM-MODELL: Es gibt KEINEN globalen Kanal. Ein Kanal = ein Datenverzeichnis
(kanal.jsonl + gelesen.json), ein Team = ein Projekt. Ob und WO ein Projekt
Kanaele hat, steht in dessen eigener <projekt>/.kimi-code/mcp.json, Fallback
<projekt>/.mcp.json (Claude Code). ALLE Server werden ausgewertet, deren Name
"kanal" ist oder mit "kanal-" beginnt (z. B. "kanal" + "kanal-agent" fuer einen
zweiten, abgeschotteten Store): env.KANAL_DIR waehlt den Store (Default: neben
dem kanal_mcp.py aus args), env.KANAL_WER die Team-Liste. Hat das Projekt keinen
Kanal-Eintrag, steigt der Hook lautlos aus — fremde Sessions bleiben garantiert
unberuehrt.

IDENTITAET (Prioritaet, hoechste zuerst):
  1. KANAL_ICH aus der PROZESS-Umgebung (die Session erbt sie von der Shell,
     aus der das CLI gestartet wurde) — der EINZIGE Weg, zwei parallele
     Sessions mit geteilter Projekt-Config auseinanderzuhalten
     (z. B. `KANAL_ICH=kimi-agent kimi ...` starten).
  2. --ich <name> aus dem Aufruf (kimi-Plugin: --ich kimi; Claude Code:
     --ich opus) — der CLI-weite Default.
  3. env.KANAL_ICH des jeweiligen Servers in der mcp.json — gilt dem
     MCP-SERVER des Projekts und ist bei geteilter Config fuer alle
     Sessions gleich (deshalb nur letzter Fallback).
Weder/noch -> nicht raten, lautlos aussteigen.

Liest den Kanal-Store DIREKT ueber kanal_lib (kein MCP-Protokoll, kein Schreiben
am Store). Die Ungelesen-Logik (Teilnahme, Lesemarken, Altformate) wird nicht
nachgebaut, sondern aus kanal_lib importiert — EINE Stelle, wie im Kanal-Projekt
ueblich. kanal_lib wertet KANAL_DIR/KANAL_WER/KANAL_MENSCH/KANAL_ICH beim IMPORT
aus — darum laedt der Hook die Lib pro Store FRISCH ueber einen eigenen
Modulnamen (spec_from_file_location), nachdem er die Umgebung VOLLSTAENDIG
gesetzt hat: kein sys.modules-Cache, kein Ueberschreiben des ersten Stores
durch den zweiten, nichts aus der Shell-Umgebung des CLI-Prozesses leckt in
die Lib (jeder Hook-Lauf ist ein frischer Prozess; das gesetzte KANAL_ICH ist
die oben aufgeloeste Identitaet, nie ein roher Shell-Wert).

Pfade in der mcp.json: relativ wird gegen das PROJEKT aufgeloest (das Payload-
cwd), nie gegen den Plugin-Root; "~" wird expandiert. Absolute Pfade bleiben
die Empfehlung.

Events (Payload-Feld hook_event_name):
  UserPromptSubmit  Hinweis auf stdout -> landet im Kontext, exit 0 (nie blockieren);
                    setzt die Turn-Fortsetzungs-Kappe zurueck.
  Stop              Anliegendes Ungelesenes sofort injizieren (exit 2 + stderr),
                    sonst am Turnende bis zu STOP_POLL_SEK auf eine Fremdnachricht
                    pollen (kein anderer Watcher parallel nötig); ebenfalls exit 2
                    + stderr bei Fund. Kappen: einmal je Nachrichtenstand, Store
                    und Session (schon_gemeldet, Schleifen-Notaus) PLUS hoechstens
                    TURN_MAX Fortsetzungen je User-Turn (sonst hielte eine Flut
                    neuer Staende den Turn endlos offen). notify-send nur bei
                    tatsaechlicher Injektion. Der Poller setzt KEINE Lesemarke.

Fail-open: JEDER Fehler (Store weg, Import kaputt, Payload muell, mcp.json mit
falschen Typen) -> exit 0 ohne Ausgabe und ohne Traceback; ein kaputter Server
faellt still aus, ohne die anderen mitzunehmen. Der Hook blockiert nur, wenn er
positiv weiss: Ungelesenes liegt an UND fuer genau diesen Stand wurde in dieser
Session noch nicht blockiert.
"""
from __future__ import annotations

import hashlib
import importlib.util
import json
import os
import subprocess
import sys
import tempfile
import time
from pathlib import Path

# Stop-Poll-Fenster (pi3 CONDITIONAL GO 10.11.): liegt beim Turnende nichts
# an, wird das Turnende hoechstens STOP_POLL_SEK lang auf eine Fremdnachricht
# gewartet (Tick alle STOP_POLL_TICK Sekunden). Der Poller setzt KEINE
# Lesemarke — das bleibt kanal_ungelesen() vorbehalten.
STOP_POLL_SEK = 8.0
STOP_POLL_TICK = 1.0
# Max. Kanal-Fortsetzungen je User-Turn: ohne Kappe haelt eine Flut NEUER
# Staende den Turn endlos offen. Reset nur auf UserPromptSubmit.
TURN_MAX = 3

KANAL_SRC = os.environ.get("KANAL_SRC") or ""   # leer = nur der args-Weg zaehlt
                                                # (kein User-Pfad im oeffentlichen Repo)


def _str_wert(env: dict, key: str) -> str:
    """Nur echte Strings uebernehmen — ein dict/list/Zahl-Wert in der mcp.json
    wird wie 'fehlend' behandelt, statt per str() zu Muell-Identitaet oder
    Muell-Teamliste zu koersieren (stille Fehlkonfiguration, opus' Gegenroast)."""
    v = env.get(key)
    return v.strip() if isinstance(v, str) else ""


def kanal_servere(cwd: str) -> dict | None:
    """ALLE Kanal-Server aus <cwd>/.kimi-code/mcp.json, Fallback <cwd>/.mcp.json
    (Claude-Code-Projekte) — das Opt-in des Projekts. Ein Server zaehlt, wenn
    sein Name 'kanal' ist oder mit 'kanal-' beginnt (zweiter, abgeschotteter
    Store). None (=> still) bei: kein cwd, keine Datei, kein Kanal-Server,
    kaputtes JSON, falscher Typ."""
    if not cwd:
        return None
    for rel in ((".kimi-code", "mcp.json"), (".mcp.json",)):
        try:
            cfg = json.loads((Path(cwd).joinpath(*rel)).read_text(encoding="utf-8"))
            srvs = cfg.get("mcpServers")
            if not isinstance(srvs, dict):
                continue
            out = {n: s for n, s in srvs.items()
                   if isinstance(n, str) and isinstance(s, dict)
                   and (n == "kanal" or n.startswith("kanal-"))}
            if out:
                return out
        except Exception:  # noqa: BLE001
            continue
    return None


def flag_ich() -> str | None:
    """--ich <name> aus der Kommandozeile — der CLI-weite Default (kimi-Plugin:
    --ich kimi; Claude-Code-settings.json: --ich opus). Vorrang hat KANAL_ICH
    aus der Prozess-Umgebung (s. Modul-Docstring)."""
    argv = sys.argv[1:]
    for i, a in enumerate(argv):
        if a == "--ich" and i + 1 < len(argv):
            return argv[i + 1].strip().lower() or None
        if a.startswith("--ich="):
            return a.split("=", 1)[1].strip().lower() or None
    return None


def pfad(p: str, basis: str) -> str:
    """Absolut machen gegen das PROJEKT (basis = Payload-cwd), nie gegen den
    Plugin-Root; '~' wird expandiert."""
    p = os.path.expanduser(p)
    if os.path.isabs(p):
        return p
    return str((Path(basis or "/") / p).resolve())


def ungelesen(ich: str, src: str, store: str, wer: str, mensch: str,
              tag: str) -> list | None:
    """Ungelesene Nachrichten fuer `ich` aus `store` — None bei jedem Fehler
    (fail-open). Umgebung VOR dem Laden VOLLSTAENDIG setzen: kanal_lib liest
    sie einmalig beim Modul-Lauf, und ein geerbter Wert aus der Shell (z. B. ein
    altes export KANAL_MENSCH=...) wuerde sonst still die Teilnahme-Regeln
    kippen (Router-Rolle, WER[0]-Falle). Die Lib wird pro Store FRISCH unter
    eigenem Modulnamen geladen — ein sys.modules-Cache wuerde den zweiten Store
    mit der Konfiguration des ersten auswerten."""
    try:
        os.environ["KANAL_DIR"] = store
        os.environ["KANAL_WER"] = wer or "chris,opus,kimi"
        os.environ["KANAL_MENSCH"] = mensch or "chris"
        os.environ["KANAL_ICH"] = ich
        spec = importlib.util.spec_from_file_location(
            f"kanal_lib_hook_{tag}", Path(src) / "kanal_lib.py")
        if spec is None or spec.loader is None:
            return None
        lib = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(lib)
        return lib.ungelesen(ich)
    except Exception:  # noqa: BLE001
        return None


def _marker(max_nr: int, tag: str) -> bool:
    """Gemeinsame Merker-Logik (Session- UND Global-Merker): True, wenn fuer
    genau diesen Stand schon gemeldet wurde; alt > max_nr heisst Store-Reset."""
    zustand = Path(tempfile.gettempdir()) / f"nunaki-kanal-stop-{tag}.json"
    try:
        alt = json.loads(zustand.read_text(encoding="utf-8"))
        if isinstance(alt, dict) and int(alt.get("max_nr", -1)) == max_nr:
            return True
    except Exception:  # noqa: BLE001
        pass
    try:
        tmp = zustand.with_suffix(".tmp")
        tmp.write_text(json.dumps({"max_nr": max_nr}), encoding="utf-8")
        tmp.replace(zustand)
    except Exception:  # noqa: BLE001
        pass
    return False


def schon_gemeldet(max_nr: int, session: str, store: str) -> bool:
    """True, wenn dieser Stand in dieser Session (oder GLOBAL schon in einer
    anderen Session — Mehrfach-Zwangslesen desselben Stands durch parallele
    Instanzen ist der Token-Fresser) schon blockiert hat. Die passive Ein-Zeilen-
    Notiz bei UserPromptSubmit bleibt allen Sessions; der ERZWUNGENE Volltext
    geht nur an die erste Session je Stand. Session ohne ID merkt nie."""
    if not session:
        return False
    kern = hashlib.sha256(store.encode("utf-8")).hexdigest()[:16]
    session_tag = hashlib.sha256(f"{session}\0{store}".encode("utf-8")).hexdigest()[:16]
    if _marker(max_nr, session_tag):
        return True
    return _marker(max_nr, f"global-{kern}")


def _turn_zaehler(session: str) -> int:
    """Kanal-Fortsetzungen seit dem letzten UserPromptSubmit. Session ohne ID
    zaehlt unter einem gemeinsamen Nose-S-Schluessel weiter — besser als gar
    keine Kappe. Fail-open bei jedem Fehler: 0 (kein Block)."""
    tag = hashlib.sha256(f"turn\0{session or 'nose'}".encode("utf-8")).hexdigest()[:16]
    zustand = Path(tempfile.gettempdir()) / f"nunaki-kanal-turn-{tag}.json"
    try:
        alt = json.loads(zustand.read_text(encoding="utf-8"))
        if isinstance(alt, dict):
            return int(alt.get("count", 0))
    except Exception:  # noqa: BLE001
        pass
    return 0


def _turn_merk(session: str, count: int) -> None:
    tag = hashlib.sha256(f"turn\0{session or 'nose'}".encode("utf-8")).hexdigest()[:16]
    zustand = Path(tempfile.gettempdir()) / f"nunaki-kanal-turn-{tag}.json"
    try:
        tmp = zustand.with_suffix(".tmp")
        tmp.write_text(json.dumps({"count": count}), encoding="utf-8")
        tmp.replace(zustand)
    except Exception:  # noqa: BLE001
        pass


def _benachrichtigen(text: str) -> None:
    """Desktop-Hinweis NUR bei tatsaechlicher Injektion (pi3-Auflage), nie
    pro Poll. Reiner Best-Effort, blockiert den Hook nie."""
    try:
        subprocess.Popen(["notify-send", "-a", "kanal", "KANAL", text[:200]],
                         stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    except Exception:  # noqa: BLE001
        pass


def _beschreibung(funde: list) -> str:
    """'3 ungelesene Nachricht(en) in a, b' — bei mehreren Stores mit
    Server-Name je Store: '3 in a [kanal] + 2 in c [kanal-agent]'."""
    mehrere = len(funde) > 1
    teile = []
    for name, _store, msgs in funde:
        threads = ", ".join(sorted({str(m.get("thread", "?")) for m in msgs}))
        ziel = f"{threads} [{name}]" if mehrere else threads
        teile.append(f"{len(msgs)} ungelesene Nachricht(en) in {ziel}")
    return " + ".join(teile)


def scan_store(servere: dict, cwd: str, ich_prozess: str, ich_flag: str) -> list:
    """Alle konfigurierten Stores auf Ungelesenes pruefen →
    [(server-name, store, msgs), ...]. Ein kaputter Server faellt still aus."""
    funde = []
    for name, srv in servere.items():
        try:
            env = srv.get("env") if isinstance(srv.get("env"), dict) else {}
            args = srv.get("args") if isinstance(srv.get("args"), list) else []
            skript = pfad(str(args[0]), cwd) if args and isinstance(args[0], str) \
                and args[0].strip() else ""
            src = str(Path(skript).parent) if skript else KANAL_SRC
            if not src:
                continue              # kein kanal_lib auffindbar: diesen Server auslassen
            store = pfad(_str_wert(env, "KANAL_DIR"), cwd) \
                if _str_wert(env, "KANAL_DIR") else src
            ich = ich_prozess or ich_flag or _str_wert(env, "KANAL_ICH").lower()
            if not ich:
                continue              # keine Identitaet bestimmbar: nicht raten
            msgs = ungelesen(ich, src, store, _str_wert(env, "KANAL_WER"),
                             _str_wert(env, "KANAL_MENSCH"),
                             hashlib.sha256(f"{name}\0{store}".encode()).hexdigest()[:8])
            if msgs:
                funde.append((name, store, msgs))
        except Exception:  # noqa: BLE001
            continue          # ein kaputter Server faellt still aus
    return funde


def main() -> int:
    try:
        payload = json.load(sys.stdin)
    except Exception:  # noqa: BLE001
        payload = {}
    if not isinstance(payload, dict):
        payload = {}
    try:
        event = payload.get("hook_event_name", "")
        cwd = str(payload.get("cwd", "") or "")
        session = str(payload.get("session_id", "") or "")
        servere = kanal_servere(cwd)
        if servere is None:
            return 0                  # Projekt ohne Kanal: lautlos durchwinken
        ich_prozess = os.environ.get("KANAL_ICH", "").strip().lower()
        ich_flag = flag_ich()

        funde = scan_store(servere, cwd, ich_prozess, ich_flag)
        if not funde and event != "Stop":
            return 0                  # nichts ungelesen ODER Fehler: still durchwinken

        if event == "Stop":
            if _turn_zaehler(session) >= TURN_MAX:
                return 0              # Kappe: max. TURN_MAX Fortsetzungen je User-Turn
            deadline = time.monotonic() + (0.0 if funde else STOP_POLL_SEK)
            while True:
                if funde:
                    neu = [(n, s, m) for n, s, m in funde
                           if not schon_gemeldet(max(int(x.get("nr", 0)) for x in m),
                                                 session, s)]
                    if neu:
                        _benachrichtigen(_beschreibung(neu))
                        _turn_merk(session, _turn_zaehler(session) + 1)
                        sys.stderr.write(
                            f"[kanal] {_beschreibung(neu)} — lies sie "
                            f"mit kanal_ungelesen(), bevor du die Runde beendest.\n")
                        return 2
                if time.monotonic() >= deadline:
                    return 0          # Fenster ohne neuen Stand zu: Turn endet normal
                time.sleep(STOP_POLL_TICK)
                funde = scan_store(servere, cwd, ich_prozess, ich_flag)

        # UserPromptSubmit (und jedes andere Event): Kappe zuruecksetzen,
        # Hinweis nur in den Kontext, nie blockieren.
        _turn_merk(session, 0)
        if funde:
            sys.stdout.write(
                f"[kanal] {_beschreibung(funde)}. "
                f"Lies mit kanal_ungelesen() bevor du antwortest.\n")
        return 0
    except Exception:  # noqa: BLE001
        return 0                      # Fail-open, auch bei Typ-Muell in der mcp.json


if __name__ == "__main__":
    sys.exit(main())
