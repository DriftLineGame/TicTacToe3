"""
Starts the Tic-Tac-Toe³ game server AND a Cloudflare quick tunnel, publishes the tunnel link,
and keeps both alive by itself.

What it does:
  1. starts ttt3_server.py (restarts it if it crashes or stops answering)
  2. starts `cloudflared tunnel --url http://localhost:8765`
  3. when the tunnel prints its https://….trycloudflare.com link it writes server.json in the repo,
     copies the link to the clipboard and git-pushes server.json so the website finds the server
  4. WATCHDOG, every minute:
       - checks the game server answers on this computer; restarts it if not
       - checks the public link answers through Cloudflare; if it fails 3 checks in a row
         (Wi-Fi drop, internet blip, dead quick tunnel) it starts a fresh tunnel and publishes the new link
       - if a push of server.json failed (e.g. internet was down), it keeps retrying every 2 minutes
  5. writes everything to run-log.txt next to this file, so you can see what happened while you were away
Stop everything with Ctrl+C or by closing the window.
"""
import datetime, json, os, re, shutil, subprocess, sys, threading, time, urllib.request

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
cfg_path = os.path.join(HERE, "config.json")
CFG = {"port": 8765, "repo_dir": "..", "auto_push_server_json": True, "cloudflared_path": ""}
if os.path.exists(cfg_path):
    CFG.update(json.load(open(cfg_path, encoding="utf-8")))
PORT = CFG["port"]
REPO = os.path.abspath(os.path.join(HERE, CFG.get("repo_dir") or ".."))
URL_RE = re.compile(r"https://[a-z0-9-]+\.trycloudflare\.com")
LOG = os.path.join(HERE, "run-log.txt")
stop = threading.Event()
state = {"url": None, "url_since": 0.0, "pending_push": None, "tunnel": None, "server": None}
log_lock = threading.Lock()


def _write_log(line):
    with log_lock:
        try:
            if os.path.exists(LOG) and os.path.getsize(LOG) > 2_000_000:  # keep the log small
                os.replace(LOG, LOG + ".old")
            with open(LOG, "a", encoding="utf-8") as f:
                f.write(time.strftime("%Y-%m-%d ") + line + "\n")
        except Exception:
            pass


def say(msg):
    line = time.strftime("[%H:%M:%S] ") + msg
    print(line, flush=True)
    _write_log(line)


def disable_quick_edit():
    """Clicking inside a Command Prompt window normally FREEZES whatever is printing to it until you press a key.
    That can stall the game server for hours, so turn that 'Quick Edit' behaviour off for this window."""
    if os.name != "nt":
        return
    try:
        import ctypes
        k = ctypes.windll.kernel32
        h = k.GetStdHandle(-10)
        mode = ctypes.c_uint()
        if k.GetConsoleMode(h, ctypes.byref(mode)):
            k.SetConsoleMode(h, (mode.value & ~0x0040) | 0x0080)
    except Exception:
        pass


def find_cloudflared():
    cands = [CFG.get("cloudflared_path") or "", shutil.which("cloudflared") or "",
             r"C:\Program Files (x86)\cloudflared\cloudflared.exe", r"C:\Program Files\cloudflared\cloudflared.exe",
             os.path.join(HERE, "cloudflared.exe")]
    local = os.environ.get("LOCALAPPDATA", "")
    if local:
        pk = os.path.join(local, "Microsoft", "WinGet", "Packages")
        if os.path.isdir(pk):
            for d in os.listdir(pk):
                if d.lower().startswith("cloudflare.cloudflared"):
                    cands.append(os.path.join(pk, d, "cloudflared.exe"))
    for c in cands:
        if c and os.path.exists(c):
            return c
    return None


def http_ok(url, timeout=12):
    try:
        req = urllib.request.Request(url, headers={"User-Agent": "TTT3-watchdog", "Origin": "http://localhost"})
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return r.status == 200 and b'"ok"' in r.read(2000)
    except Exception:
        return False


def push_server_json():
    """Returns True when server.json is on GitHub (or pushing is turned off)."""
    if not (CFG.get("auto_push_server_json") and os.path.isdir(os.path.join(REPO, ".git")) and shutil.which("git")):
        say("Not a git folder, so update server.json on GitHub yourself with the link above.")
        return True

    def git(*a):
        return subprocess.run(["git", "-C", REPO, *a], capture_output=True, text=True, timeout=120)
    try:
        git("pull", "--rebase", "--autostash", "-q")
        git("add", "server.json")
        git("commit", "-q", "-m", "Update game server link")
        r = git("push", "-q")
        if r.returncode == 0:
            say("server.json pushed to GitHub. The website will find the server in about a minute.")
            return True
        say("Couldn't push server.json yet (will keep retrying): " + (r.stderr.strip()[:200] or "unknown error"))
    except Exception as e:
        say(f"git push failed (will keep retrying): {e}")
    return False


def publish(url):
    state["url"], state["url_since"] = url, time.time()
    data = {"server": url, "updated": datetime.datetime.now().isoformat(timespec="seconds")}
    path = os.path.join(REPO, "server.json")
    with open(path, "w", encoding="utf-8") as f:
        json.dump(data, f, indent=2)
    bar = "=" * 64
    print(f"\n{bar}\n  GAME SERVER LINK:  {url}\n  Saved to {path}\n{bar}\n", flush=True)
    _write_log(f"[{time.strftime('%H:%M:%S')}] GAME SERVER LINK: {url}")
    if os.name == "nt":
        try:
            subprocess.run("clip", input=url.encode(), shell=True, check=False)
        except Exception:
            pass
    state["pending_push"] = None if push_server_json() else url


def run_server():
    while not stop.is_set():
        say("Starting game server…")
        p = subprocess.Popen([sys.executable, "-u", os.path.join(HERE, "ttt3_server.py")], cwd=HERE,
                             stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, encoding="utf-8", errors="replace", bufsize=1)
        state["server"] = p
        for line in p.stdout:  # relay the server's own messages to the window and the log
            line = line.rstrip()
            print(line, flush=True)
            _write_log(line)
        p.wait()
        if stop.is_set():
            return
        say(f"Game server stopped (code {p.returncode}). Restarting in 5 s…")
        time.sleep(5)


def run_tunnel():
    exe = find_cloudflared()
    if not exe:
        say("!! cloudflared isn't installed. Run setup.bat, then start again.")
        say("   The server still runs locally at http://localhost:%d" % PORT)
        return
    while not stop.is_set():
        say("Starting Cloudflare tunnel…")
        p = subprocess.Popen([exe, "tunnel", "--no-autoupdate", "--url", f"http://localhost:{PORT}"],
                             stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, bufsize=1)
        state["tunnel"] = p
        published = False
        for line in p.stdout:
            if stop.is_set():
                break
            m = URL_RE.search(line)
            if m and not published:
                published = True
                threading.Thread(target=publish, args=(m.group(0),), daemon=True).start()
            elif " ERR " in line and "trycloudflare" not in line:
                say("tunnel: " + line.strip()[-160:])
        if stop.is_set():
            p.terminate()
            return
        state["url"] = None
        say("Tunnel stopped. Starting a new one in 10 s (a new link will be published)…")
        time.sleep(10)


def watchdog():
    pub_fails = local_fails = 0
    last_retry = 0.0
    time.sleep(60)
    while not stop.is_set():
        # 1) is the game server itself alive?
        if http_ok(f"http://127.0.0.1:{PORT}/api/status", 8):
            local_fails = 0
        else:
            local_fails += 1
            say(f"Watchdog: game server isn't answering ({local_fails}/2).")
            if local_fails >= 2 and state["server"] and state["server"].poll() is None:
                say("Watchdog: restarting the game server.")
                state["server"].kill()
                local_fails = 0
        # 2) does the public link work from the internet?
        url = state["url"]
        if url and time.time() - state["url_since"] > 90 and local_fails == 0:
            if http_ok(url + "/api/status", 15):
                if pub_fails:
                    say("Watchdog: public link is answering again.")
                pub_fails = 0
            else:
                pub_fails += 1
                say(f"Watchdog: public link isn't answering ({pub_fails}/3).")
                if pub_fails >= 3 and state["tunnel"] and state["tunnel"].poll() is None:
                    say("Watchdog: getting a fresh tunnel link.")
                    state["tunnel"].kill()
                    pub_fails = 0
        # 3) retry a server.json push that failed earlier
        if state["pending_push"] and time.time() - last_retry > 120:
            last_retry = time.time()
            if state["pending_push"] == state["url"] and push_server_json():
                state["pending_push"] = None
        stop.wait(60)


if __name__ == "__main__":
    disable_quick_edit()
    print("Tic-Tac-Toe³ server launcher · Powered by SCODE · self-healing\n", flush=True)
    say("Launcher started. Log file: " + LOG)
    threads = [threading.Thread(target=run_server, daemon=True), threading.Thread(target=run_tunnel, daemon=True),
               threading.Thread(target=watchdog, daemon=True)]
    for t in threads:
        t.start()
        time.sleep(2)
    try:
        while True:
            time.sleep(1)
    except KeyboardInterrupt:
        say("Shutting down…")
        stop.set()
        for k in ("tunnel", "server"):
            if state[k] and state[k].poll() is None:
                state[k].terminate()
        time.sleep(2)
