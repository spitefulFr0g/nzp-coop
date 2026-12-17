"""Stand-in for the dedicated server in controller tests (never the real engine)."""
import os
import signal
import sys
import time

mode = sys.argv[1]
print(f"fake game argv={sys.argv[2:]} preload={os.environ.get('LD_PRELOAD', '')}", flush=True)
if mode == "crash":
    time.sleep(0.1)
    sys.exit(3)
if mode == "clean":
    sys.exit(0)
if mode == "stubborn":
    signal.signal(signal.SIGTERM, signal.SIG_IGN)
if mode == "spam":
    for i in range(500):
        print(f"line {i:04d} " + "x" * 200, flush=True)
if mode == "delayed_init":
    signal.signal(signal.SIGTERM, lambda *_: sys.exit(0))
    time.sleep(0.08)
    print("======== Nazi Zombies Portable Initialized ========", flush=True)
if mode == "serve" or mode == "spam":
    signal.signal(signal.SIGTERM, lambda *_: sys.exit(0))
while True:
    time.sleep(0.05)
