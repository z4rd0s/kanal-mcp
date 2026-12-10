#!/usr/bin/env python3
"""kanal_lib — gemeinsame Kernlogik des Kanals (Speicher, Teilnahme, Marken, Regeln).

## Warum dieses Modul existiert
Die Teilnahme-Logik (Beteiligte, Lesemarken, Regelpruefung) lag nach der Einfuehrung des
Subscription-Modells in VIER Kopien vor (MCP-Server, CLI, Ping, Folgen) — wortgleich,
mit dem Kommentar "Spiegel der Logik in kanal_mcp.py". Genau das Auseinanderlaufen, das
der Kanal sonst verhindert, drohte dann im eigenen Code. Hier ist die EINE Stelle.

## Sperrkonzept (zwei Ebenen, feste Reihenfolge — wer beides braucht: erst SPERRE)
  * SPERRE (.kanal.lock): serialisiert PRUEFUNG + SCHREIBEN als eine atomare Einheit.
    Ohne sie ist jede Regelpruefung ein TOCTOU-Fenster: zwischen "Thread offen?" und
    dem Append kann der Entscheider den Thread schliessen. Alle Schreibpfade
    (MCP-Server, CLI, Chat) nehmen SPERRE um validate+append.
  * LOG (kanal.jsonl): LOCK_SH beim Lesen, LOCK_EX beim Append — damit auch Schreiber
    ohne SPERRE (alte Skripte) keine Zeilen verlieren.
  * Marken (gelesen.json): read-modify-write unter SPERRE. Ohne Sperre verlieren zwei
    parallele Leser gegenseitig ihre Marken — und schon Gelesenes taucht wieder auf.

## Datenformat
  Nachricht:   {"nr", "zeit", "von", "thread", "haltung", "text"}
  Eröffnung:   + optional "teilnehmer": [...]  (fehlend/leer = öffentlich)
  Meta-Eintrag: {"nr", "zeit", "von", "thread", "art": "beitritt"|"verlassen",
                 "durch"?: <wer geholt hat>, "text": ""}
  nr: monotone Sequenznummer, unter dem Lock vergeben. Altbestand ohne nr: die Datei
  ist append-only, die Position (unter den nicht-leeren Zeilen) IST die Nummer.
"""
from __future__ import annotations

import json
import os
import re
import time
from contextlib import contextmanager
from pathlib import Path

try:
    import fcntl
    LOCK_SH = fcntl.LOCK_SH
    LOCK_EX = fcntl.LOCK_EX

    def _lock(f, flag):
        fcntl.flock(f, flag)

    def _unlock(f):
        fcntl.flock(f, fcntl.LOCK_UN)
except ImportError:  # Windows
    import portalocker
    LOCK_SH = portalocker.LOCK_SH
    LOCK_EX = portalocker.LOCK_EX

    def _lock(f, flag):
        portalocker.lock(f, flag)

    def _unlock(f):
        portalocker.unlock(f)

ROOT = Path(os.environ.get("KANAL_DIR") or Path(__file__).resolve().parent)
LOG = ROOT / "kanal.jsonl"
GELESEN = ROOT / "gelesen.json"
SPERRE = ROOT / ".kanal.lock"

WER = tuple(w.strip().lower() for w in
            (os.environ.get("KANAL_WER") or "chris,opus,kimi").split(",") if w.strip())
MENSCH = (os.environ.get("KANAL_MENSCH") or WER[0]).strip().lower()
HALTUNG = ("zustimmung", "widerspruch", "frage", "befund", "entscheidung")
ICH = (os.environ.get("KANAL_ICH") or "").strip().lower() or None


# ---- Store-Wechsel, Roster, Registry, Persistenz ------------------------------
# Der Store ist zur Laufzeit wechselbar (verbinde). ROOT/LOG/GELESEN/SPERRE und der
# Roster WER/MENSCH werden dabei neu gebunden. Der Roster kommt aus der kanal.meta.json
# DES STORES (der Store besitzt seinen Roster); fehlt sie, gilt der LAUNCH-Env-Roster
# (ENV_WER/ENV_MENSCH), NIE der des zuvor besuchten Stores. Der zuletzt verbundene Store
# wird pro (SLOT@HOME) in aktiv.json gemerkt; den Auto-Connect fuehrt NUR der Server aus
# (kanal_mcp ruft _auto_verbinde), nicht der lib-Import — so bleiben Hook/Watcher/CLI an
# ihrem explizit gesetzten KANAL_DIR (sonst uebersteuerte eine globale Merkdatei die
# Projekt-Konfiguration; genau die Bug-Klasse, die der Watcher-Fix schon einmal schloss).

STATE_DIR = Path(os.environ.get("KANAL_STATE_DIR") or (Path.home() / ".kanal"))
SLOT = (os.environ.get("KANAL_ICH") or "").strip().lower() or None
HOME = str(Path(os.environ.get("KANAL_DIR") or Path(__file__).resolve().parent).resolve())
ENV_WER = WER            # Launch-Roster, unveraenderlich festgehalten (Fallback ohne meta)
ENV_MENSCH = MENSCH


def _slot_key() -> str | None:
    """Persistenz-Schluessel: Identitaet UND Herkunfts-Store (HOME) — damit zwei
    Projekte/Launch-Configs mit derselben Identitaet sich nicht gegenseitig ueberschreiben."""
    return f"{SLOT}@{HOME}" if SLOT else None


def _ist_unter_identitaet(ich) -> bool:
    """Lane-Unteridentitaet des Start-Slots (z. B. Slot 'dsh' -> 'dsh-lane-offensive').
    Solche Identitaeten werden NIE im geteilten Slot gemerkt oder beim Auto-Connect
    uebernommen: mehrere Sessions teilen sich den Slot, sonst wacht jede neue Session
    mit der Identitaet der zuletzt wechselnden Lane auf (09.12.2026). Lane-Identitaeten
    kommen ausschliesslich ueber KANAL_ICH beim Start (Overlay je Session)."""
    i = (ich or "").strip().lower()
    return bool(SLOT and i and i != SLOT and i.startswith(SLOT + "-"))


def lane_basis(ich) -> str | None:
    """Basis einer Agent-Instanz: 'dsh' fuer 'dsh' und fuer 'dsh-lane-<x>'."""
    i = (ich or "").strip().lower()
    if not i:
        return None
    return i.split("-lane-", 1)[0] if "-lane-" in i else i


def darf_als(ich, von) -> bool:
    """Darf ein Client mit Identitaet `ich` als `von` schreiben/lesen?

    Eine Agent-Instanz (z. B. dsh) fuehrt mehrere Lanes PARALLEL in EINEM Prozess und
    damit mit EINEM KANAL_ICH (chris 10.12.2026: eine dsh-Instanz, alle Lanes darin).
    Darum darf sie als jede eigene Lane-Identitaet '<basis>-lane-<x>' auftreten — aber
    nie als ein anderer Agent oder der Mensch. Ohne KANAL_ICH: kein Abgleich (CLI)."""
    if not ich:
        return True
    i, v = ich.strip().lower(), (von or "").strip().lower()
    if v == i:
        return True
    if v == MENSCH:              # nie der Mensch, auch nicht ueber ein '-lane-' im Namen
        return False
    b = lane_basis(i)
    return bool(b and v.startswith(b + "-lane-") and len(v) > len(b) + 6)


def _lese_json(pfad: Path):
    try:
        return json.loads(pfad.read_text(encoding="utf-8"))
    except Exception:  # noqa: BLE001 — eine kaputte Nebendatei darf den Kanal nicht sprengen
        return None


def _schreibe_json_atomar(pfad: Path, daten) -> None:
    pfad.parent.mkdir(parents=True, exist_ok=True)
    tmp = pfad.parent / f"{pfad.name}.{os.getpid()}.tmp"   # pid-eindeutig gegen Parallel-Schreiber
    tmp.write_text(json.dumps(daten, ensure_ascii=False, indent=1), encoding="utf-8")
    tmp.replace(pfad)      # atomar gegenueber Lesern


@contextmanager
def _state_gesperrt():
    """Sperre fuer die State-Dateien (aktiv.json/stores.json). Eigene, ORTSFESTE Sperre:
    die Store-SPERRE ist store-gebunden und wandert beim Wechsel mit — fuer STATE_DIR
    braucht es eine, die nicht mitwandert, sonst ist der RMW ein Lost-Update-Fenster."""
    STATE_DIR.mkdir(parents=True, exist_ok=True)
    with (STATE_DIR / ".state.lock").open("a") as f:
        _lock(f, LOCK_EX)
        try:
            yield
        finally:
            _unlock(f)


def lade_meta(pfad) -> dict | None:
    """Store-Roster aus <pfad>/kanal.meta.json: {"wer": [...], "mensch": "..."}.
    None, wenn keine (gueltige) meta-Datei da ist — dann gilt der Env-Roster."""
    d = _lese_json(Path(pfad) / "kanal.meta.json")
    if not isinstance(d, dict) or not isinstance(d.get("wer"), list):
        return None
    wer = [str(w).strip().lower() for w in d["wer"] if str(w).strip()]
    if not wer:
        return None
    return {"wer": wer, "mensch": (str(d.get("mensch") or "").strip().lower() or None)}


def ist_store(pfad) -> bool:
    """Ein Verzeichnis ist ein Store, wenn es existiert und einen Kanal-Log ODER eine
    meta traegt — verhindert, dass ein beliebiger Ordner (z. B. /home) still adoptiert
    und beim naechsten Post mit kanal.jsonl bestueckt wird."""
    p = Path(pfad)
    return p.is_dir() and ((p / "kanal.jsonl").exists() or (p / "kanal.meta.json").exists())


def stores_liste() -> dict:
    """Registrierte Stores als {name: pfad}. Leer, wenn es keine Registry gibt."""
    d = _lese_json(STATE_DIR / "stores.json")
    return {str(k): str(v) for k, v in d.items()} if isinstance(d, dict) else {}


def _registry_eintragen(name: str, pfad, ueberschreiben: bool = False) -> None:
    with _state_gesperrt():
        reg = stores_liste()
        if name in reg and not ueberschreiben and reg[name] != str(pfad):
            raise ValueError(
                f"Registry-Name '{name}' ist schon vergeben ({reg[name]}). "
                f"Anderen Namen waehlen oder ueberschreiben=True.")
        reg[name] = str(pfad)
        _schreibe_json_atomar(STATE_DIR / "stores.json", reg)


def aufloesen_ziel(ziel: str) -> str:
    """Ein Verbindungsziel ist ein registrierter Name ODER ein Pfad."""
    reg = stores_liste()
    quelle = reg[ziel] if ziel in reg else ziel
    return str(Path(quelle).expanduser())


def _aktiv_lade() -> dict:
    d = _lese_json(STATE_DIR / "aktiv.json")
    return d if isinstance(d, dict) else {}


def _aktiv_merken(ich, pfad):
    """True = gemerkt · False = STATE_DIR nicht schreibbar (best-effort, kein Halb-Commit) ·
    None = kein Slot (nichts zu merken)."""
    schluessel = _slot_key()
    if not schluessel:
        return None
    try:
        with _state_gesperrt():
            d = _aktiv_lade()
            d[schluessel] = {"ich": ich, "pfad": str(pfad)}
            _schreibe_json_atomar(STATE_DIR / "aktiv.json", d)
        return True
    except OSError:
        return False       # Persistenz ist Komfort — der Wechsel scheitert daran nicht,
                           # aber der Aufrufer kann es melden (sonst nach Neustart alter Store).


def _pfade_setzen(pfad: Path) -> None:
    global ROOT, LOG, GELESEN, SPERRE
    ROOT = pfad
    LOG = ROOT / "kanal.jsonl"
    GELESEN = ROOT / "gelesen.json"
    SPERRE = ROOT / ".kanal.lock"


def verbinde(pfad, ich: str | None = None, merken: bool = True) -> dict:
    """Zur Laufzeit den aktiven Store wechseln. Bindet ROOT/LOG/GELESEN/SPERRE neu,
    uebernimmt den Roster aus der meta des Stores — oder faellt auf den LAUNCH-Env-Roster
    zurueck, wenn keine meta da ist (NIE Carryover des vorigen Stores). Optional `ich`:
    muss im Roster des Ziel-Stores stehen; die Entscheider-Identitaet eines Stores kann
    NICHT per Verbinden uebernommen werden, ausser die Start-Identitaet ist bereits dieser
    Mensch. Wirft ValueError bei ungueltiger Identitaet — dann bleibt der alte Stand."""
    global WER, MENSCH, ICH
    p = Path(pfad).expanduser().resolve()
    meta = lade_meta(str(p))
    if meta:
        ziel_wer = tuple(meta["wer"])
        ziel_mensch = meta["mensch"] or (ziel_wer[0] if ziel_wer else ENV_MENSCH)
    elif str(p) == HOME:
        ziel_wer, ziel_mensch = ENV_WER, ENV_MENSCH     # eigener Launch-Store: Env-Roster
    else:
        # Meta-loser FREMD-Store: Roster UND Entscheider unbekannt (der Env-Roster gehoert
        # dem verbindenden Client, nicht dem Ziel). Leerer Roster = read-only; MENSCH=None,
        # damit auch die ICH==MENSCH-Ausnahmen (kanal_zu/beitreten/verlassen) die verbindende
        # Mensch-Session nicht doch durchlassen — sonst waere read-only nur halb dicht.
        ziel_wer, ziel_mensch = (), None
    i = (ich or "").strip().lower() or None
    eff = i if i is not None else ICH       # die Identitaet, die im neuen Store aktiv wird
    if i is not None and i not in ziel_wer:
        raise ValueError(
            f"Identitaet '{i}' steht nicht im Roster dieses Stores "
            f"({', '.join(ziel_wer) or '— (meta-los, read-only)'}). "
            f"Ohne `ich` verbinden, um nur zu lesen.")
    # Entscheider-Uebernahme gilt fuer die EFFEKTIVE Identitaet — auch die mitgeschleppte,
    # nicht nur ein uebergebenes `ich` (sonst Zwei-Sprung-Umgehung ueber Carryover).
    if eff is not None and eff == ziel_mensch and SLOT != ziel_mensch:
        raise ValueError(
            f"'{eff}' ist der Entscheider dieses Stores — diese Rolle kann nicht per "
            f"Verbinden uebernommen werden (Start-Identitaet: '{SLOT or '—'}').")
    _pfade_setzen(p)                       # erst hier committen — die Validierung ist durch
    WER, MENSCH = ziel_wer, ziel_mensch
    if i is not None:                      # ich="" (or None) laesst die Identitaet unveraendert
        ICH = i
    persistiert = _aktiv_merken(ICH, p) if (merken and not _ist_unter_identitaet(ICH)) else None
    return {"pfad": str(p), "ich": ICH, "wer": list(WER), "mensch": MENSCH,
            "roster_quelle": "meta" if meta else ("env" if str(p) == HOME else "leer"),
            "persistiert": persistiert}


def store_anlegen(pfad, name: str, wer: list, mensch: str = "",
                  registrieren: bool = True, ueberschreiben: bool = False) -> dict:
    """Einen neuen Store-Ordner mit kanal.meta.json anlegen und (per Vorgabe) in die
    Registry eintragen. Verweigert das Ueberschreiben eines LEBENDEN Stores (kanal.jsonl
    vorhanden) ohne ueberschreiben=True. `mensch` muss im Roster stehen (Vorgabe: erster
    Teilnehmer). Wechselt NICHT den aktiven Store — das macht verbinde."""
    p = Path(pfad).expanduser().resolve()
    wl = [str(w).strip().lower() for w in wer if str(w).strip()]
    if not wl:
        raise ValueError("`wer` darf nicht leer sein.")
    m = (mensch or "").strip().lower() or wl[0]
    if m not in wl:
        raise ValueError(f"mensch '{m}' muss im Roster stehen ({', '.join(wl)}).")
    # „Lebt hier schon ein Store" == ist_store (kanal.jsonl ODER meta) — sonst liesse sich
    # ein frisch angelegter, noch unbeposteter Store (nur meta) still neu stempeln.
    if not ueberschreiben and ist_store(p):
        raise ValueError(
            f"In '{p}' lebt bereits ein Store — der Roster wird NICHT automatisch ersetzt. "
            f"Nur zum bewussten Neu-Setzen des Rosters eines bestehenden Stores: ueberschreiben=True.")
    # Namenskollision VOR mkdir/meta pruefen, sonst bleibt bei Kollision ein Waisen-Ordner.
    if registrieren and not ueberschreiben:
        reg = stores_liste()
        if name in reg and reg[name] != str(p):
            raise ValueError(
                f"Registry-Name '{name}' ist schon vergeben ({reg[name]}). Anderen Namen waehlen.")
    p.mkdir(parents=True, exist_ok=True)
    _schreibe_json_atomar(p / "kanal.meta.json", {"wer": wl, "mensch": m})
    if registrieren:
        _registry_eintragen(name, p, ueberschreiben=ueberschreiben)
    return {"pfad": str(p), "name": name, "wer": wl, "mensch": m}


def _auto_verbinde() -> None:
    """Den zuletzt fuer (SLOT@HOME) gemerkten Store wieder aufnehmen. Wird NUR vom Server
    aufgerufen (kanal_mcp), nicht beim lib-Import — Hook/Watcher/CLI bleiben so an ihrem
    explizit gesetzten KANAL_DIR."""
    schluessel = _slot_key()
    if not schluessel:
        return
    eintrag = _aktiv_lade().get(schluessel)
    if not isinstance(eintrag, dict):
        return
    pfad = eintrag.get("pfad")
    if pfad and ist_store(pfad):       # nicht bloss exists(): ein entkernter Ordner/eine Datei
        try:                           # darf nicht still adoptiert werden (ist_store-Guard)
            gemerkt = eintrag.get("ich")
            verbinde(pfad, ich=None if _ist_unter_identitaet(gemerkt) else gemerkt, merken=False)
        except ValueError:
            pass       # gemerkte Identitaet passt nicht mehr zum Roster -> Env-Stand behalten


def jetzt() -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())


# ---- Speicher ------------------------------------------------------------------

def lade() -> list:
    """Alle Eintraege, Sequenznummer garantiert. Eine kaputte Zeile darf den Kanal
    nicht blockieren: sie wird uebersprungen, zaehlt aber bei der Positionsnummer mit,
    damit nr stabil bleibt."""
    if not LOG.exists():
        return []
    with LOG.open(encoding="utf-8") as f:
        _lock(f, LOCK_SH)
        try:
            zeilen = f.readlines()
        finally:
            _unlock(f)
    msgs = []
    nr = 0
    for z in zeilen:
        if not z.strip():
            continue
        nr += 1
        try:
            m = json.loads(z)
        except Exception:  # noqa: BLE001
            continue
        m.setdefault("nr", nr)
        msgs.append(m)
    return msgs


def anhaengen(rec: dict) -> dict:
    """Einen Eintrag schreiben (nr unter dem Lock). Reines Append — Benachrichtigung
    und Spiegel sind Sache des Aufrufers, damit die Sperre kurz bleibt."""
    LOG.parent.mkdir(parents=True, exist_ok=True)
    with LOG.open("a+", encoding="utf-8") as f:
        _lock(f, LOCK_EX)
        try:
            f.seek(0)
            rec["nr"] = sum(1 for z in f if z.strip()) + 1
            f.write(json.dumps(rec, ensure_ascii=False) + "\n")  # "a": immer ans Ende
            f.flush()
            os.fsync(f.fileno())
        finally:
            _unlock(f)
    return rec


@contextmanager
def gesperrt():
    """Exklusive Kanal-Sperre fuer pruefen-und-schreiben als EINE Einheit (TOCTOU).

    Reihenfolge beachten: wer SPERRE haelt, darf noch LOG sperren — nie umgekehrt,
    sonst droht mit einem Alt-Schreiber (nur LOG) ein Deadlock ... nicht ganz: ein
    LOG-only-Schreiber haelt LOG nur fuer das Append und will SPERRE nie. Kritisch
    waere nur die Umkehrung; die kommt in diesem Code nicht vor.
    """
    SPERRE.parent.mkdir(parents=True, exist_ok=True)
    with SPERRE.open("a") as f:
        _lock(f, LOCK_EX)
        try:
            yield
        finally:
            _unlock(f)


# ---- Teilnahme -----------------------------------------------------------------

def beteiligte(msgs: list) -> tuple[dict, dict]:
    """thread -> basis (None = oeffentlich, sonst Teilnehmer-Menge) und
    thread -> Menge derer, die einen oeffentlichen Thread verlassen haben."""
    basis: dict = {}
    raus: dict = {}
    for m in msgs:
        th = m.get("thread")
        if not th:
            continue
        art = m.get("art")
        if art == "beitritt":
            if m["von"] in raus.get(th, ()):
                raus[th].discard(m["von"])       # Rueckkehr nach Abmeldung
            elif basis.get(th):                  # eingeschraenkter Thread: dazukommen
                basis[th].add(m["von"])
        elif art == "verlassen":
            if basis.get(th) and m["von"] in basis[th]:
                basis[th].discard(m["von"])
            else:                                # oeffentlich oder Nicht-Mitglied
                raus.setdefault(th, set()).add(m["von"])  # (z. B. MENSCH stumm schalten)
        elif th not in basis:
            tl = m.get("teilnehmer")       # nur die Eroeffnungsnachricht traegt das Feld
            basis[th] = set(tl) if tl else None
    return basis, raus


def dabei(basis: dict, raus: dict, thread: str, wer: str) -> bool:
    if wer in raus.get(thread, ()):
        return False
    b = basis.get(thread)
    return True if b is None else wer in b


def teilnehmer_von(basis: dict, raus: dict, thread: str) -> set:
    """Aufgeloeste Teilnehmermenge (oeffentlich = WER), Abgemeldete abgezogen."""
    b = basis.get(thread)
    s = set(WER) if b is None else set(b)
    return s - raus.get(thread, set())


def geschlossen(msgs: list, thread: str) -> bool:
    return any(m["thread"] == thread and m.get("haltung") == "entscheidung" for m in msgs)


# ---- Lesemarken ----------------------------------------------------------------
# Pro Teilnehmer UND Thread, als Sequenznummer: {"kimi": {"thema-a": 42, "*": 30}}.
# "*" ist die Basis fuer Threads ohne eigene Marke. Altformate werden beim Lesen
# umgerechnet: eine ISO-Zeitmarke pro Teilnehmer — und fuer den MENSCH zusaetzlich der
# alte CLI-Schluessel "bis".

def marken_roh() -> dict:
    if not GELESEN.exists():
        return {}
    try:
        return json.loads(GELESEN.read_text(encoding="utf-8"))
    except Exception:  # noqa: BLE001 — eine kaputte Marke darf den Kanal nicht blockieren
        return {}


def marken(msgs: list, wer: str) -> dict:
    roh = marken_roh()
    v = roh.get(wer)
    if isinstance(v, dict):
        m = {str(k): int(x) for k, x in v.items()
             if isinstance(x, int) or (isinstance(x, str) and x.isdigit())}
    elif isinstance(v, str):             # Altformat: ISO-Zeit -> letzte nr davor
        m = {"*": max((x["nr"] for x in msgs if x.get("zeit", "") <= v), default=0)}
    else:
        m = {}
    if wer == MENSCH and isinstance(roh.get("bis"), str):
        # CLI-Altbestand: gilt zusaetzlich zur eigenen Marke als Basis — beide
        # Formate koennen nach der Umstellung eine Weile nebeneinander existieren.
        alt = max((x["nr"] for x in msgs if x.get("zeit", "") <= roh["bis"]), default=0)
        if alt > m.get("*", 0):
            m["*"] = alt
    return m


def marke_setzen(wer: str, paare: dict, msgs: list) -> None:
    """Marken mehrerer Threads auf einmal vorruecken (nie zurueck) — unter SPERRE:
    read-modify-write ohne Lock verliert bei zwei parallelen Lesern eine der Marken."""
    if not wer or not paare:
        return
    with gesperrt():
        roh = marken_roh()
        m = marken(msgs, wer)
        for th, nr in paare.items():
            if nr > m.get(th, 0):
                m[th] = nr
        roh[wer] = m
        tmp = GELESEN.with_suffix(".tmp")
        tmp.write_text(json.dumps(roh, ensure_ascii=False, indent=1), encoding="utf-8")
        tmp.replace(GELESEN)      # atomar: ein paralleler Leser sieht nie halbe Daten


# ---- Ungelesen -----------------------------------------------------------------

def ungelesen(wer: str, msgs: list | None = None) -> list:
    """Nachrichten hinter der Lesemarke, eigene ausgenommen — nur aus Threads, an
    denen `wer` teilnimmt. Der MENSCH sieht alles (Router), aber ein VERLASSENER
    Thread bleibt auch fuer ihn stumm: lesen kann er weiterhin alles, nur die
    Zustellung stoppt."""
    if not wer:
        return []
    msgs = lade() if msgs is None else msgs
    basis, raus = beteiligte(msgs)
    mk = marken(msgs, wer)
    out = []
    for m in msgs:
        if m["von"] == wer:
            continue
        if m["nr"] <= max(mk.get(m["thread"], 0), mk.get("*", 0)):
            continue
        if dabei(basis, raus, m["thread"], wer) \
                or (wer == MENSCH and wer not in raus.get(m["thread"], ())):
            out.append(m)
    return out


# ---- Darstellung ---------------------------------------------------------------

def fmt(m: dict) -> str:
    if m.get("art") == "beitritt":
        durch = f" — geholt von {m['durch']}" if m.get("durch") else ""
        return f"[{m['zeit'][5:16]}] → {m['von']} ist dem Thread beigetreten{durch}"
    if m.get("art") == "verlassen":
        return f"[{m['zeit'][5:16]}] ← {m['von']} hat den Thread verlassen"
    return f"[{m['zeit'][5:16]}] {m['von']} · {m['haltung']}\n{m['text']}"


# ---- Regeln --------------------------------------------------------------------

def validiere(msgs: list, von: str, thread: str, haltung: str, text: str,
              ich: str | None = None) -> str | None:
    """Regeln 1–5 + Teilnahme fuer eine Nachricht. Begruendete Ablehnung oder None.
    `ich` ist die Client-Identitaet (KANAL_ICH) — None bei Werkzeugen ohne eigene
    Identitaet (CLI/Chat des Menschen), dann entfaellt der Identitaetsabgleich."""
    if von not in WER:
        return f"FEHLER: '{von}' unbekannt. Erlaubt: {', '.join(WER)}"
    if ich and not darf_als(ich, von):
        return (f"FEHLER: Identitaet — dieser Client ist '{ich}', nicht '{von}'. "
                f"`von` muss zu KANAL_ICH passen (oder eine eigene Lane "
                f"'{lane_basis(ich)}-lane-…' sein).")
    if haltung not in HALTUNG:
        return f"FEHLER: haltung muss eine von {list(HALTUNG)} sein."
    if not any(m["thread"] == thread for m in msgs):
        return f"FEHLER: Thread '{thread}' gibt es nicht. Nutze kanal_neu."
    if geschlossen(msgs, thread):
        return f"FEHLER Regel 5: '{thread}' ist geschlossen."
    if haltung == "entscheidung" and von != MENSCH:
        return f"FEHLER Regel 4: nur {MENSCH} entscheidet. Nutze widerspruch oder befund."
    basis, raus = beteiligte(msgs)
    if von != MENSCH and not dabei(basis, raus, thread, von):
        return (f"FEHLER: du bist nicht Teilnehmer von '{thread}'. "
                f"Mit kanal_beitreten(thread=\"{thread}\") dazukommen.")
    if haltung == "zustimmung" and len(text.split()) < 8:
        return ("FEHLER Regel 2: Zustimmung braucht einen Grund, nicht nur ein Ja. "
                "Warum stimmst du zu, und was folgt daraus?")
    if haltung == "befund" and not any(c.isdigit() for c in text) \
            and "http" not in text and "ungeprüft" not in text.lower():
        return ("FEHLER Regel 3: ein Befund braucht eine Zahl oder Quelle. "
                "Ohne Belegwert als 'frage' posten oder 'ungeprüft' kennzeichnen.")
    return None


def validiere_neu(msgs: list, von: str, thread: str, frage: str,
                  teilnehmer: list, ich: str | None = None) -> str | None:
    """Regeln fuer das Eroeffnen eines Threads. Ablehnung oder None."""
    if von not in WER:
        return f"FEHLER: '{von}' unbekannt. Erlaubt: {', '.join(WER)}"
    if ich and not darf_als(ich, von):
        return (f"FEHLER: Identitaet — dieser Client ist '{ich}', nicht '{von}'. "
                f"`von` muss zu KANAL_ICH passen (oder eine eigene Lane "
                f"'{lane_basis(ich)}-lane-…' sein).")
    # Thread-Namen sind Adressen: sie tauchen in kanal_lesen/ping/URLs auf. Leer,
    # Leerzeichen oder Grossschreibung machten sie mehrdeutig ("Thema-A" vs "thema-a"
    # waeren zwei Threads) — deshalb eine feste Form statt Freitext.
    if not re.fullmatch(r"[a-z0-9][a-z0-9_-]{0,63}", thread or ""):
        vorschlag = re.sub(r"[^a-z0-9_-]+", "-", (thread or "").lower()).strip("-")
        return (f"FEHLER: Thread-Name '{thread}' ungueltig. Erlaubt: Kleinbuchstaben, "
                f"Ziffern, '-' und '_', beginnend mit Buchstabe/Ziffer."
                + (f" Vorschlag: '{vorschlag}'" if vorschlag else ""))
    if not frage.strip():
        return "FEHLER Regel 1: kein Thread ohne Frage. Was soll geklaert werden?"
    if any(m["thread"] == thread for m in msgs):
        return f"FEHLER: Thread '{thread}' existiert schon. Nutze kanal_sagen."
    fremd = [t for t in teilnehmer if t not in WER]
    if fremd:
        return f"FEHLER: unbekannte Teilnehmer: {', '.join(fremd)}. Erlaubt: {', '.join(WER)}"
    return None
