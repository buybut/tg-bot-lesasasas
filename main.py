# -*- coding: utf-8 -*-
"""Точка входа для Bothost: запускает Telegram- и MAX-ботов одновременно.
При падении любого из них — перезапускает."""
import signal
import subprocess
import sys
import time
from pathlib import Path

BASE = Path(__file__).resolve().parent
SCRIPTS = ("bot.py", "max_bot.py")
procs = {}


def start(script):
    p = subprocess.Popen([sys.executable, str(BASE / script)], cwd=str(BASE))
    procs[script] = p
    print(f"[main] started {script} pid={p.pid}", flush=True)


def stop_all(*_args):
    print("[main] stopping...", flush=True)
    for p in procs.values():
        try:
            p.terminate()
        except Exception:
            pass
    time.sleep(1)
    for p in procs.values():
        try:
            p.kill()
        except Exception:
            pass
    sys.exit(0)


signal.signal(signal.SIGTERM, stop_all)
signal.signal(signal.SIGINT, stop_all)

for s in SCRIPTS:
    start(s)

while True:
    for s in SCRIPTS:
        p = procs.get(s)
        if p is None or p.poll() is not None:
            code = p.returncode if p else "?"
            print(f"[main] {s} exited ({code}), restarting in 5s", flush=True)
            time.sleep(5)
            start(s)
    time.sleep(3)
