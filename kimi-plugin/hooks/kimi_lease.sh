#!/usr/bin/env bash
# kimi_lease.sh — optionaler Lease-Refresh für die kimi-Kanal-Wachstube.
# Berührt kimi-interactive.lease, damit der Supervisor bei einer aktiven
# interaktiven Session keinen headless Doppel-Lauf spawnt.
#
# Härte (pi3): Fehler dürfen Kanal/Session NIE blockieren — reine
# Best-Effort-Berührung, immer exit 0. Guard: nur im sec-tool-Workspace
# wirksam (andere Projekte mit dem Plugin berühren kimis Lease nicht).
# P0③: headless Läufe dürfen die interaktive Lease NICHT berühren (sonst
# sperrt der Lauf sich und alle Folgeläufe aus). Beide Var-Namen akzeptieren
# (KANAL_HEADLESS seitens Supervisor, KANAL_KIMI_HEADLESS aus pi3s Review).
[ -n "${KANAL_KIMI_HEADLESS:-}" ] && exit 0
[ -n "${KANAL_HEADLESS:-}" ] && exit 0
LEASE=/home/chris/workspace/lanbleed/sec-tool/kanal-ctem-ad/kimi-interactive.lease
# cwd kommt aus der Hook-Payload (stdin-JSON), nicht aus $PWD — pi3 10.11.:
# bei relativ zum Plugin ausgeführten Hook-Kommandos ist $PWD die falsche Quelle.
cwd=$(python3 -c 'import json,sys; print(json.load(sys.stdin).get("cwd", ""))' 2>/dev/null)
case "$cwd" in
  /home/chris/workspace/lanbleed/sec-tool*)
    touch "$LEASE" 2>/dev/null || true ;;
esac
exit 0
