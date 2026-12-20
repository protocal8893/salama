"""Windows only: run a server in this (separate, hidden) console, wait for /ping, then send Ctrl+C
to the console like a user would. Used by test_app.py to check that shutdown hooks run.

python ctrlc_helper.py PORT [--ping PATH] [--when-file FILE] -- server command...
  --ping PATH       URL path that answers once the server is ready (default /ping)
  --when-file FILE  send Ctrl+C only once FILE exists (default: right after the server is ready)
"""
import ctypes
import os
import signal
import urllib.request
import subprocess
import sys
import time

port = int(sys.argv[1])
opts = sys.argv[2:sys.argv.index("--")]
ping = opts[opts.index("--ping") + 1] if "--ping" in opts else "/ping"
when_file = opts[opts.index("--when-file") + 1] if "--when-file" in opts else None
cmd = sys.argv[sys.argv.index("--") + 1:]
ctypes.windll.kernel32.SetConsoleCtrlHandler(None, False)  # re-enable Ctrl+C (inherited as ignored)
signal.signal(signal.SIGINT, lambda *a: None)  # this helper survives its own Ctrl+C
srv = subprocess.Popen(cmd)
# wait until a worker answers (with workers, the master listens before they are ready)
for _ in range(300):
    try:
        if urllib.request.urlopen(f"http://127.0.0.1:{port}{ping}", timeout=1).status == 200:
            break
    except OSError:
        time.sleep(0.1)
time.sleep(1.0)
while when_file and not os.path.exists(when_file):
    time.sleep(0.05)
os.kill(0, signal.CTRL_C_EVENT)
try:
    sys.exit(srv.wait(30))
except subprocess.TimeoutExpired:
    srv.kill()
    sys.exit(99)
