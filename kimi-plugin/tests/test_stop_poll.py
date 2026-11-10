#!/usr/bin/env python3
"""test_stop_poll.py — Tests fuer den Stop-Poll-Pfad in kanal_check.py
(pi3 CONDITIONAL GO 10.11.: Tests im Scratch-Store).

Deckt ab: Fremdnachricht waehrend des Pollfensters, eigene Nachricht ignoriert,
Hook setzt KEINE Lesemarke (erst kanal_ungelesen), once-per-Stand-Kappe,
Turn-Kappe (max 3 Fortsetzungen je User-Turn), Reset auf UserPromptSubmit,
genau ein Stop-Hook-Eintrag im Plugin-Manifest.

Nicht hier (Supervisor-/Lease-Seite, durch Lease-Fix + Supervisor-Log gedeckt):
Headless ohne Lease, keine gleichzeitige Headless+Interactive-Verarbeitung.
"""
import json
import os
import subprocess
import sys
import tempfile
import threading
import time
import uuid
from pathlib import Path

PLUGIN = Path("/home/chris/.kimi-code/plugins/managed/nunaki-kanal")
HOOK = PLUGIN / "hooks" / "kanal_check.py"
KANAL_MCP = "/home/chris/workspace/kanal-mcp/kanal_mcp.py"

ergebnisse = []


def pruefe(name: str, ok: bool, detail: str = ""):
    ergebnisse.append((name, ok, detail))
    print(f"{'PASS' if ok else 'FAIL'}  {name}" + (f"  — {detail}" if detail else ""))


def baue_fixture(welt: Path) -> tuple[Path, Path]:
    """Scratch-Projekt + Scratch-Store. Thread t1: kimi eroeffnet (nr=1),
    pi3 antwortet (nr=2). kimi-Marker steht bei 1 → nr=2 ist ungelesen."""
    proj = welt / "proj"
    store = welt / "store"
    (proj / ".kimi-code").mkdir(parents=True)
    store.mkdir(parents=True)
    (proj / ".kimi-code" / "mcp.json").write_text(json.dumps({
        "mcpServers": {"kanal": {
            "command": "python3",
            "args": [KANAL_MCP],
            "env": {"KANAL_DIR": str(store),
                    "KANAL_ICH": "kimi",
                    "KANAL_WER": "chris,opus,kimi,pi3",
                    "KANAL_MENSCH": "chris"}}}}), encoding="utf-8")
    (store / "kanal.meta.json").write_text(json.dumps(
        {"wer": ["chris", "opus", "kimi", "pi3"], "mensch": "chris"}), encoding="utf-8")
    zeile = lambda nr, von, text: json.dumps({
        "zeit": "2026-11-10T09:00:00Z", "von": von, "thread": "t1",
        "haltung": "befund", "text": text, "nr": nr}, ensure_ascii=False)
    (store / "kanal.jsonl").write_text(
        zeile(1, "kimi", "Thread offen?") + "\n" + zeile(2, "pi3", "Fremdnachricht") + "\n",
        encoding="utf-8")
    gelesen = {"kimi": {"t1": 1, "*": 1}, "pi3": {"t1": 2, "*": 2},
               "chris": {}, "opus": {}}
    (store / "gelesen.json").write_text(json.dumps(gelesen), encoding="utf-8")
    return proj, store


def schreib(store: Path, nr: int, von: str = "pi3"):
    with (store / "kanal.jsonl").open("a", encoding="utf-8") as f:
        f.write(json.dumps({"zeit": "2026-11-10T09:05:00Z", "von": von, "thread": "t1",
                            "haltung": "befund", "text": f"Nachricht {nr}", "nr": nr},
                           ensure_ascii=False) + "\n")


def rufe(proj: Path, event: str, session: str) -> subprocess.CompletedProcess:
    env = {k: v for k, v in os.environ.items() if k != "KANAL_ICH"}
    return subprocess.run(
        [sys.executable, str(HOOK), "--ich", "kimi"],
        input=json.dumps({"hook_event_name": event, "cwd": str(proj),
                          "session_id": session, "client_type": "test",
                          "session_title": "t", "turn_id": ""}),
        capture_output=True, text=True, env=env, timeout=60)


def frisch() -> str:
    return f"test-{uuid.uuid4().hex[:12]}"


def main() -> int:
    welt = Path(tempfile.mkdtemp(prefix="nunaki-test-"))

    # T1: anliegende Fremdnachricht → sofortige Injektion (exit 2 + stderr)
    proj, store = baue_fixture(welt / "t1")
    r = rufe(proj, "Stop", frisch())
    pruefe("T1 sofortige Injektion", r.returncode == 2 and "[kanal]" in r.stderr,
           f"rc={r.returncode} stderr={r.stderr.strip()[:120]}")

    # T2: Fremdnachricht DURING des Pollfensters → Injektion
    proj, store = baue_fixture(welt / "t2")
    (store / "gelesen.json").write_text(json.dumps(
        {"kimi": {"t1": 2, "*": 2}, "pi3": {"t1": 2, "*": 2}, "chris": {}, "opus": {}}),
        encoding="utf-8")  # erst sauber → Poller muss warten
    def spaeter():
        time.sleep(2.5)
        schreib(store, 3)
    threading.Thread(target=spaeter, daemon=True).start()
    t0 = time.monotonic()
    r = rufe(proj, "Stop", frisch())
    dauer = time.monotonic() - t0
    pruefe("T2 Injektion im Pollfenster",
           r.returncode == 2 and "[kanal]" in r.stderr and dauer >= 2.0,
           f"rc={r.returncode} dauer={dauer:.1f}s")

    # T3: nur EIGENE Nachricht ungelesen → kein Block, Turn endet (Volldauer)
    proj, store = baue_fixture(welt / "t3")
    (store / "gelesen.json").write_text(json.dumps(
        {"kimi": {"t1": 2, "*": 2}, "pi3": {"t1": 2, "*": 2}, "chris": {}, "opus": {}}),
        encoding="utf-8")  # Fremdstand abmarkiert → nur eigene nr=3 haengt
    schreib(store, 3, von="kimi")
    t0 = time.monotonic()
    r = rufe(proj, "Stop", frisch())
    dauer = time.monotonic() - t0
    pruefe("T3 eigene Nachricht ignoriert",
           r.returncode == 0 and "[kanal]" not in r.stderr and dauer >= 7.0,
           f"rc={r.returncode} dauer={dauer:.1f}s")

    # T4: Hook setzt KEINE Lesemarke (erst kanal_ungelesen darf markieren)
    proj, store = baue_fixture(welt / "t4")
    vor = (store / "gelesen.json").read_bytes()
    rufe(proj, "Stop", frisch())
    nach = (store / "gelesen.json").read_bytes()
    pruefe("T4 keine Lesemarke durch Hook", vor == nach)

    # T5: once-per-Stand — zweiter Stop auf denselben Stand wird durchgewunken
    proj, store = baue_fixture(welt / "t5")
    sess = frisch()
    r1 = rufe(proj, "Stop", sess)
    r2 = rufe(proj, "Stop", sess)
    pruefe("T5 once-per-Stand", r1.returncode == 2 and r2.returncode == 0,
           f"rc1={r1.returncode} rc2={r2.returncode}")

    # T6+T7: Turn-Kappe — 3 Fortsetzungen, 4. geblockt; UserPromptSubmit resettet
    proj, store = baue_fixture(welt / "t6")
    sess = frisch()
    rcs = []
    for i in range(4):  # staende 2,3,4,5
        if i > 0:
            schreib(store, 2 + i)
        rcs.append(rufe(proj, "Stop", sess).returncode)
    kappe_ok = rcs[:3] == [2, 2, 2] and rcs[3] == 0
    schreib(store, 6)
    rufe(proj, "UserPromptSubmit", sess)  # Kappe-Reset
    rcs.append(rufe(proj, "Stop", sess).returncode)
    pruefe("T6 Turn-Kappe (3 je User-Turn)", kappe_ok, f"rcs={rcs[:4]}")
    pruefe("T7 Reset auf UserPromptSubmit", rcs[4] == 2, f"rc_nach_reset={rcs[4]}")

    # T8: genau EIN Stop-Hook-Eintrag fuer kanal_check im Manifest (kein Doppel-Hook)
    manifest = json.loads((PLUGIN / "kimi.plugin.json").read_text(encoding="utf-8"))
    stop_eintraege = [h for h in manifest.get("hooks", [])
                      if h.get("event") == "Stop" and "kanal_check.py" in h.get("command", "")]
    pruefe("T8 genau ein Stop-Hook (kanal_check)", len(stop_eintraege) == 1,
           f"eintrage={len(stop_eintraege)}")

    fails = [n for n, ok, _ in ergebnisse if not ok]
    print(f"\n{len(ergebnisse) - len(fails)}/{len(ergebnisse)} bestanden"
          + (f" — FEHLGESCHLAGEN: {', '.join(fails)}" if fails else ""))
    return 1 if fails else 0


if __name__ == "__main__":
    sys.exit(main())
