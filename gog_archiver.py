#!/usr/bin/env python3
"""GOG Automatic Downloader - downloads your GOG library and packs each game into a clean 7z.

Naming:  <Title> (<Year>).7z            Windows build
         <Title> (<Year>) Linux.7z      Linux build
         <Title> (<Year>) macOS.7z      macOS build
         <Title> (<Year>) Extras.7z     soundtracks, manuals, etc. (optional)

Standard library only. Needs the 7z command (7zip package) on the PATH.
"""
import errno
import hashlib
import hmac
import html
import json
import os
import re
import secrets
import shutil
import subprocess
import threading
import time
import traceback
import urllib.error
import urllib.parse
import urllib.request
from collections import deque
from datetime import datetime, timezone
from http.cookies import SimpleCookie
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

VERSION = "2026-12-05-mk5"

CONFIG_DIR = os.environ.get("GOGA_CONFIG", "/config")
STAGING_DIR = os.environ.get("GOGA_STAGING", "/staging")
ARCHIVE_DIR = os.environ.get("GOGA_ARCHIVE", "/archive")
PORT = int(os.environ.get("GOGA_PORT", "8765"))
COOKIE_SECURE = os.environ.get("GOGA_COOKIE_SECURE", "0") == "1"
# Any new value (e.g. today's date) resets the web account once; leaving it set is harmless.
RESET_LOGIN = os.environ.get("GOGA_RESET_LOGIN", "").strip()
SESSION_DAYS = 30
COOKIE_NAME = "gad_session"

# Overridable only for testing against a mock server.
EMBED = os.environ.get("GOGA_EMBED_URL", "https://embed.gog.com")
API = os.environ.get("GOGA_API_URL", "https://api.gog.com")
AUTH = os.environ.get("GOGA_AUTH_URL", "https://auth.gog.com")

# Public GOG Galaxy client credentials, used by every open-source GOG downloader.
CLIENT_ID = "46899977096215655"
CLIENT_SECRET = "9d85c43b1482497dbbce61f6e4aa173a433796eeae2ca8c5f6129f2dc4de46d9"
REDIRECT_URI = "https://embed.gog.com/on_login_success?origin=client"
LOGIN_URL = AUTH + "/auth?" + urllib.parse.urlencode({
    "client_id": CLIENT_ID, "redirect_uri": REDIRECT_URI,
    "response_type": "code", "layout": "client2"})

UA = "GOG-Automatic-Downloader/" + VERSION
PLATFORMS = [("windows", "Windows", ""), ("linux", "Linux", " Linux"), ("mac", "macOS", " macOS")]
SUFFIX = {k: s for k, _, s in PLATFORMS}
SUFFIX["extras"] = " Extras"
LABEL = {k: l for k, l, _ in PLATFORMS}
LABEL["extras"] = "Extras"

DEFAULT_SETTINGS = {
    "platforms": {"windows": True, "linux": True, "mac": False},
    "language": "English",
    "include_dlc": True,
    "include_extras": False,
    "keep_previous": False,
    "schedule_enabled": True,
    "schedule_hour": 3,
    "reserve_gb": 20,
    "verify_archives": True,
    "lookup_saves": True,
}

SETTINGS_FILE = os.path.join(CONFIG_DIR, "settings.json")
STATE_FILE = os.path.join(CONFIG_DIR, "state.json")
TOKEN_FILE = os.path.join(CONFIG_DIR, "token.json")
LOG_FILE = os.path.join(CONFIG_DIR, "gog-archiver.log")
AUTH_FILE = os.path.join(CONFIG_DIR, "auth.json")

file_lock = threading.RLock()
sync_lock = threading.Lock()
stop_flag = threading.Event()
log_lines = deque(maxlen=400)
status = {"state": "idle", "game": "", "file": "", "done": 0, "total": 0,
          "progress": 0, "games_done": 0, "games_total": 0}


# ----------------------------------------------------------------- helpers
def now_str():
    return datetime.now().strftime("%Y-%m-%d %I:%M:%S %p")


def log(msg):
    line = "[" + now_str() + "] " + msg
    log_lines.append(line)
    print(line, flush=True)
    try:
        with file_lock:
            if os.path.exists(LOG_FILE) and os.path.getsize(LOG_FILE) > 5 * 1024 * 1024:
                os.replace(LOG_FILE, LOG_FILE + ".1")
            with open(LOG_FILE, "a", encoding="utf-8") as f:
                f.write(line + "\n")
    except OSError:
        pass


def load_json(path, default):
    with file_lock:
        try:
            with open(path, encoding="utf-8") as f:
                return json.load(f)
        except (OSError, ValueError):
            return json.loads(json.dumps(default))


def save_json(path, data):
    with file_lock:
        tmp = path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(data, f, indent=2)
        os.replace(tmp, path)
        try:
            os.chmod(path, 0o600)
        except OSError:
            pass


def get_settings():
    s = load_json(SETTINGS_FILE, DEFAULT_SETTINGS)
    for k, v in DEFAULT_SETTINGS.items():
        s.setdefault(k, v)
    for k, v in DEFAULT_SETTINGS["platforms"].items():
        s["platforms"].setdefault(k, v)
    return s


def get_state():
    s = load_json(STATE_FILE, {"games": {}, "last_sync": "", "last_scheduled": ""})
    s.setdefault("games", {})
    return s


# ----------------------------------------------------------------- web sign-in
# One account for the web page. Passwords are hashed with scrypt; sessions are random
# tokens kept as SHA-256 hashes in auth.json, so a stolen auth.json can't be used to sign in.
login_failures = {}


def _pw_hash(password, salt):
    return hashlib.scrypt(password.encode("utf-8"), salt=salt, n=2 ** 14, r=8, p=1, dklen=32).hex()


def get_auth():
    return load_json(AUTH_FILE, {})


def has_account():
    return bool(get_auth().get("username"))


def set_account(username, password):
    with file_lock:
        a = get_auth()
        salt = os.urandom(16)
        a.update(username=username.strip(), salt=salt.hex(), hash=_pw_hash(password, salt), sessions={})
        if RESET_LOGIN:
            a["reset_used"] = RESET_LOGIN
        save_json(AUTH_FILE, a)


def check_login(username, password):
    a = get_auth()
    if not a.get("username"):
        return False
    good_pw = hmac.compare_digest(_pw_hash(password, bytes.fromhex(a["salt"])), a["hash"])
    good_user = hmac.compare_digest(username.strip().lower(), a["username"].lower())
    return good_pw and good_user


def _tok_hash(token):
    return hashlib.sha256(token.encode()).hexdigest()


def new_session():
    token = secrets.token_urlsafe(32)
    with file_lock:
        a = get_auth()
        now = time.time()
        sessions = {k: v for k, v in (a.get("sessions") or {}).items() if v > now}
        sessions[_tok_hash(token)] = now + SESSION_DAYS * 86400
        a["sessions"] = sessions
        save_json(AUTH_FILE, a)
    return token


def session_valid(token):
    if not token:
        return False
    exp = (get_auth().get("sessions") or {}).get(_tok_hash(token))
    return bool(exp and exp > time.time())


def end_session(token):
    with file_lock:
        a = get_auth()
        (a.get("sessions") or {}).pop(_tok_hash(token or ""), None)
        save_json(AUTH_FILE, a)


def too_many_failures(ip):
    now = time.time()
    recent = [t for t in login_failures.get(ip, []) if now - t < 900]
    login_failures[ip] = recent
    return len(recent) >= 5


def check_new_password(pw, confirm):
    if len(pw) < 8:
        raise ValueError("Use at least 8 characters for the password.")
    if pw != confirm:
        raise ValueError("The two passwords don't match.")


def update_game(gid, **fields):
    with file_lock:
        st = get_state()
        g = st["games"].setdefault(str(gid), {"archives": {}})
        g.update(fields)
        save_json(STATE_FILE, st)
        return g


def clean_title(title):
    t = re.sub("[™®©]", "", title or "Unknown")
    t = re.sub(r"\s*:\s*", " - ", t)
    t = re.sub(r'[<>"/\\|?*\x00-\x1f]', "", t)
    t = re.sub(r"\s+", " ", t).strip().rstrip(".")
    return t or "Unknown"


def archive_name(title, year, key):
    base = clean_title(title)
    if year:
        base += " (" + str(year) + ")"
    return base + SUFFIX[key] + ".7z"


def find_7z():
    for name in ("7z", "7zz", "7za"):
        p = shutil.which(name)
        if p:
            return p
    return None


def human(n):
    n = float(n or 0)
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if n < 1024 or unit == "TB":
            return ("%.0f %s" if unit in ("B", "KB") else "%.1f %s") % (n, unit)
        n /= 1024


# ----------------------------------------------------------------- GOG API
class AuthError(Exception):
    pass


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


opener_noredir = urllib.request.build_opener(NoRedirect)


def http_json(url, token=None, retries=5):
    delay = 5
    for attempt in range(retries):
        req = urllib.request.Request(url, headers={"User-Agent": UA, "Accept": "application/json"})
        if token:
            req.add_header("Authorization", "Bearer " + token)
        try:
            with urllib.request.urlopen(req, timeout=60) as r:
                return json.loads(r.read().decode("utf-8"))
        except urllib.error.HTTPError as e:
            if e.code == 401:
                raise AuthError("GOG rejected the login token (401)")
            if e.code in (429, 500, 502, 503, 504) and attempt < retries - 1:
                wait = 60 if e.code == 429 else delay
                log("GOG returned %d, retrying in %ds" % (e.code, wait))
                time.sleep(wait)
                delay *= 2
                continue
            raise
        except (urllib.error.URLError, TimeoutError, ConnectionError) as e:
            if attempt < retries - 1:
                log("Network error (%s), retrying in %ds" % (e, delay))
                time.sleep(delay)
                delay *= 2
                continue
            raise


def token_request(params):
    params = dict(params, client_id=CLIENT_ID, client_secret=CLIENT_SECRET)
    try:
        data = http_json(AUTH + "/token?" + urllib.parse.urlencode(params), retries=3)
    except urllib.error.HTTPError as e:
        raise AuthError("GOG refused the sign-in (%d). The code may have expired; sign in again." % e.code) from None
    if "access_token" not in data:
        raise AuthError("GOG did not return a token: " + str(data)[:200])
    data["expires_at"] = time.time() + int(data.get("expires_in", 3600))
    save_json(TOKEN_FILE, data)
    return data


def login_with(pasted):
    pasted = pasted.strip()
    code = pasted
    if "code=" in pasted:
        q = urllib.parse.urlparse(pasted).query
        code = urllib.parse.parse_qs(q).get("code", [""])[0]
    if not code:
        raise AuthError("No login code found in what you pasted")
    token_request({"grant_type": "authorization_code", "code": code, "redirect_uri": REDIRECT_URI})
    set_auth("ok")
    log("Signed in to GOG")


def get_token():
    with file_lock:
        t = load_json(TOKEN_FILE, {})
        if not t.get("refresh_token"):
            raise AuthError("Not signed in to GOG yet")
        if t.get("expires_at", 0) - 300 < time.time():
            t = token_request({"grant_type": "refresh_token", "refresh_token": t["refresh_token"]})
        return t["access_token"]


auth_status = {"state": "unknown", "at": 0, "msg": ""}


def set_auth(state, msg=""):
    auth_status.update(state=state, at=time.time(), msg=msg)


def check_gog_auth():
    """Ask GOG whether the saved sign-in still works. States: ok, expired, missing, unreachable."""
    if not signed_in():
        set_auth("missing")
        return "missing"
    try:
        data = http_json(EMBED + "/userData.json", get_token(), retries=2) or {}
        if data.get("isLoggedIn") is False:
            raise AuthError("GOG says you're signed out")
        set_auth("ok")
    except AuthError as e:
        if auth_status.get("state") != "expired":
            log("GOG sign-in expired or was revoked (%s). Sign in again under GOG account." % e)
        set_auth("expired", str(e))
    except Exception as e:
        set_auth("unreachable", str(e))
    return auth_status["state"]


def auth_monitor():
    while True:
        try:
            if not sync_lock.locked():
                check_gog_auth()
        except Exception as e:
            log("Sign-in check error: %s" % e)
        time.sleep(30 * 60)


def set_result(level, summary):
    """level: ok, warn or bad. Shown on the status card until the next run."""
    with file_lock:
        st = get_state()
        st["last_result"] = {"level": level, "summary": summary, "when": now_str()}
        save_json(STATE_FILE, st)


def signed_in():
    return bool(load_json(TOKEN_FILE, {}).get("refresh_token"))


def fetch_library():
    page, products = 1, []
    while True:
        d = http_json(EMBED + "/account/getFilteredProducts?mediaType=1&sortBy=title&page=%d" % page, get_token())
        products.extend(d.get("products", []))
        if page >= int(d.get("totalPages", 1) or 1):
            break
        page += 1
    return products


def resolve_year(gid, details):
    """Store release year from api.gog.com, falling back to gameDetails' releaseTimestamp."""
    try:
        d = http_json(API + "/products/%s" % gid, get_token(), retries=3)
        rd = (d or {}).get("release_date") or ""
        m = re.match(r"(\d{4})", rd)
        if m:
            return m.group(1)
    except AuthError:
        raise
    except Exception as e:
        log("  Could not read store release date (%s), using fallback" % e)
    ts = details.get("releaseTimestamp")
    if ts:
        return str(datetime.fromtimestamp(int(ts), timezone.utc).year)
    return ""


# ----------------------------------------------------------------- file lists
def pick_language(downloads, wanted):
    langs = [e[0] for e in downloads if isinstance(e, list) and len(e) == 2]
    for l in langs:
        if l.lower() == wanted.lower():
            return l
    return langs[0] if langs else None


def installers(item, os_key, wanted_lang, subdir):
    out = []
    downloads = item.get("downloads") or []
    lang = pick_language(downloads, wanted_lang)
    for entry in downloads:
        if entry[0] != lang:
            continue
        for f in (entry[1] or {}).get(os_key) or []:
            out.append({"url": f["manualUrl"], "name": f.get("name", ""), "version": f.get("version") or "",
                        "size": f.get("size", ""), "subdir": subdir, "os": os_key})
    return out


def extras(item, subdir):
    return [{"url": x["manualUrl"], "name": x.get("name", ""), "version": "", "size": x.get("size", ""),
             "subdir": subdir} for x in item.get("extras") or []]


def plan_for(details, key, settings):
    lang = settings["language"]
    files = []
    if key == "extras":
        files += extras(details, "")
        if settings["include_dlc"]:
            for dlc in details.get("dlcs") or []:
                files += extras(dlc, "DLC/" + clean_title(dlc.get("title", "DLC")))
        return files
    files += installers(details, key, lang, "")
    if files and settings["include_dlc"]:
        for dlc in details.get("dlcs") or []:
            files += installers(dlc, key, lang, "DLC/" + clean_title(dlc.get("title", "DLC")))
    return files


def signature(files):
    rows = sorted((f["url"], f["version"], str(f["size"])) for f in files)
    return hashlib.sha1(json.dumps(rows).encode()).hexdigest()


# ----------------------------------------------------------------- download / archive
def gog_host(url):
    host = urllib.parse.urlparse(url).hostname or ""
    own = {urllib.parse.urlparse(EMBED).hostname, urllib.parse.urlparse(API).hostname}
    return host in own


def resolve_download(manual_url):
    """Follow GOG's redirects by hand so the login token is only sent to GOG's API hosts."""
    url = manual_url if manual_url.startswith("http") else EMBED + manual_url
    for _ in range(8):
        req = urllib.request.Request(url, headers={"User-Agent": UA}, method="HEAD")
        if gog_host(url):
            req.add_header("Authorization", "Bearer " + get_token())
        try:
            r = opener_noredir.open(req, timeout=60)
            r.close()
            return url
        except urllib.error.HTTPError as e:
            if e.code in (301, 302, 303, 307, 308) and e.headers.get("Location"):
                url = urllib.parse.urljoin(url, e.headers["Location"])
                if not gog_host(url):
                    return url
                continue
            if e.code in (403, 405):  # some CDNs refuse HEAD; the URL is still good
                return url
            raise
    raise RuntimeError("Too many redirects for " + manual_url)


def download(f, dest_dir):
    last_err = None
    for attempt in range(4):
        if stop_flag.is_set():
            raise InterruptedError("stopped")
        try:
            url = resolve_download(f["url"])
            fname = urllib.parse.unquote(os.path.basename(urllib.parse.urlparse(url).path)) or f["name"]
            fname = re.sub(r'[<>:"/\\|?*\x00-\x1f]', "_", fname)
            os.makedirs(dest_dir, exist_ok=True)
            path = os.path.join(dest_dir, fname)
            part = path + ".part"
            have = os.path.getsize(part) if os.path.exists(part) else 0
            req = urllib.request.Request(url, headers={"User-Agent": UA})
            if gog_host(url):
                req.add_header("Authorization", "Bearer " + get_token())
            if have:
                req.add_header("Range", "bytes=%d-" % have)
            with urllib.request.urlopen(req, timeout=120) as r:
                if have and r.status != 206:
                    have = 0
                total = int(r.headers.get("Content-Length") or 0) + have
                status.update(file=fname, done=have, total=total)
                with open(part, "ab" if have else "wb") as out:
                    while True:
                        if stop_flag.is_set():
                            raise InterruptedError("stopped")
                        chunk = r.read(1024 * 1024)
                        if not chunk:
                            break
                        out.write(chunk)
                        status["done"] += len(chunk)
            got = os.path.getsize(part)
            if total and got != total:
                raise IOError("incomplete download (%d of %d bytes)" % (got, total))
            os.replace(part, path)
            if f.get("os") == "linux" and path.lower().endswith((".sh", ".run")):
                os.chmod(path, 0o755)  # GOG's Linux installers must be executable to run
            return path
        except InterruptedError:
            raise
        except AuthError:
            raise
        except Exception as e:
            if is_disk_full(e):
                raise DiskFullError("disk full while downloading %s" % f["name"])
            last_err = e
            log("  Download problem (%s), attempt %d of 4" % (e, attempt + 1))
            time.sleep(10 * (attempt + 1))
    raise RuntimeError("failed to download %s: %s" % (f["name"], last_err))


def move_to_previous(path):
    """Keep only the newest replaced copy of each archive in _Previous, so old versions can't pile up."""
    prev_dir = os.path.join(ARCHIVE_DIR, "_Previous")
    os.makedirs(prev_dir, exist_ok=True)
    stem = os.path.basename(path)[:-3]
    for old in os.listdir(prev_dir):
        if old.startswith(stem + " [replaced ") and old.endswith(".7z"):
            os.remove(os.path.join(prev_dir, old))
    shutil.move(path, os.path.join(prev_dir, stem + " [replaced " + datetime.now().strftime("%Y-%m-%d") + "].7z"))


def make_archive(src_dir, final_path, keep_previous, verify=True):
    sevenz = find_7z()
    if not sevenz:
        raise RuntimeError("7z is not installed in the container")
    tmp = final_path + ".partial"
    try:
        if os.path.exists(tmp):
            os.remove(tmp)
        # -mx0 = store only: GOG installers are already compressed, so recompressing wastes hours for ~0% gain.
        r = subprocess.run([sevenz, "a", "-t7z", "-mx0", "-y", "-bd", tmp, "."], cwd=src_dir,
                           stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)
        if r.returncode != 0:
            err = r.stderr.decode("utf-8", "replace").strip().splitlines()
            if free_bytes(ARCHIVE_DIR) < 64 * 1024 ** 2 or any("space" in l.lower() for l in err):
                raise DiskFullError("disk full while packing " + os.path.basename(final_path))
            raise RuntimeError("7z failed: " + (err[-1] if err else "exit code %d" % r.returncode))
        if verify:
            status.update(file="Checking " + os.path.basename(final_path))
            t = subprocess.run([sevenz, "t", "-y", "-bd", tmp], stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)
            if t.returncode != 0:
                raise RuntimeError("the new 7z failed its check, so it was deleted; it will be retried next sync")
        if os.path.exists(final_path) and keep_previous:
            move_to_previous(final_path)
        os.replace(tmp, final_path)
    except OSError as e:
        if is_disk_full(e):
            raise DiskFullError("disk full while packing " + os.path.basename(final_path))
        raise
    finally:
        if os.path.exists(tmp):
            os.remove(tmp)


# ----------------------------------------------------------------- safety checks
# Inside Docker, /archive, /config and /staging must be real folders on the NAS.
# Without this check, a typo in the YAML makes the app quietly fill a hidden folder inside the app.
IN_CONTAINER = os.path.exists("/.dockerenv") or os.environ.get("GOGA_REQUIRE_MOUNTS") == "1"
GIB = 1024 ** 3
STAGING_MARGIN = 256 * 1024 ** 2


class SpaceError(Exception):
    """Not enough room for one game; skip it and carry on with the others."""


class DiskFullError(Exception):
    """A disk actually filled up; stop the whole sync."""


def _mount_roots():
    roots = {}
    try:
        with open("/proc/self/mountinfo") as f:
            for line in f:
                parts = line.split(" ")
                roots[parts[4].replace("\\040", " ")] = parts[3]
    except OSError:
        pass
    return roots


def folder_problems():
    """Things that must be fixed before syncing. Empty list = all good."""
    probs = []
    roots = _mount_roots() if IN_CONTAINER else {}
    for label, path in (("Games folder", ARCHIVE_DIR), ("Config folder", CONFIG_DIR), ("Staging folder", STAGING_DIR)):
        if not os.path.isdir(path):
            probs.append("%s (%s) doesn't exist." % (label, path))
            continue
        if IN_CONTAINER:
            if not os.path.ismount(path):
                probs.append("%s isn't connected to a folder on your NAS. In the app's YAML, its volume line "
                             "must be <NAS path>:%s (both halves)." % (label, path))
                continue
            if path == ARCHIVE_DIR and re.search(r"/volumes/[^/]+/_data", roots.get(path, "")):
                probs.append("Games folder is a hidden Docker volume, not a folder on your NAS. In the app's YAML, "
                             "use <NAS path>:%s." % path)
                continue
        test = os.path.join(path, ".gad-write-test")
        try:
            with open(test, "w") as f:
                f.write("ok")
            os.remove(test)
        except OSError as e:
            probs.append("Can't write to the %s (%s): %s. Give the apps user Modify permission on it."
                         % (label.lower(), path, e.strerror or e))
    return probs


def parse_size(text):
    m = re.match(r"\s*([\d.,]+)\s*(B|KB|MB|GB|TB)\b", str(text or ""), re.I)
    if not m:
        return 0
    mult = {"B": 1, "KB": 1024, "MB": 1024 ** 2, "GB": GIB, "TB": 1024 ** 4}[m.group(2).upper()]
    return int(float(m.group(1).replace(",", "")) * mult)


def free_bytes(path):
    try:
        return shutil.disk_usage(path).free
    except OSError:
        return 0


def same_disk(a, b):
    try:
        return os.stat(a).st_dev == os.stat(b).st_dev
    except OSError:
        return False


def check_room(need, settings):
    """Refuse to start a download that wouldn't fit, keeping the chosen reserve free on the games folder."""
    if not need:
        return
    reserve = int(settings.get("reserve_gb", 0)) * GIB
    need_archive = int(need * 1.02) + reserve
    need_staging = int(need * 1.02) + STAGING_MARGIN
    if same_disk(STAGING_DIR, ARCHIVE_DIR):
        avail = free_bytes(ARCHIVE_DIR)
        if avail < need_archive + need_staging:
            raise SpaceError("Not enough space: needs %s (download + 7z) plus your %d GB reserve, %s free. Skipped."
                             % (human(need * 2), settings.get("reserve_gb", 0), human(avail)))
    else:
        if free_bytes(STAGING_DIR) < need_staging:
            raise SpaceError("Not enough space in staging: needs %s, %s free. Skipped."
                             % (human(need), human(free_bytes(STAGING_DIR))))
        if free_bytes(ARCHIVE_DIR) < need_archive:
            raise SpaceError("Not enough space in the games folder: needs %s plus your %d GB reserve, %s free. Skipped."
                             % (human(need), settings.get("reserve_gb", 0), human(free_bytes(ARCHIVE_DIR))))


def is_disk_full(e):
    return isinstance(e, OSError) and e.errno in (errno.ENOSPC, errno.EDQUOT)


def clean_leftovers():
    """Remove anything a crash or stop could leave behind."""
    removed = 0
    if os.path.isdir(STAGING_DIR):
        for name in os.listdir(STAGING_DIR):
            p = os.path.join(STAGING_DIR, name)
            shutil.rmtree(p, ignore_errors=True) if os.path.isdir(p) else os.remove(p)
            removed += 1
    if os.path.isdir(ARCHIVE_DIR):
        for root, _, files in os.walk(ARCHIVE_DIR):
            for name in files:
                if name.endswith(".7z.partial") or name == ".gad-write-test":
                    try:
                        os.remove(os.path.join(root, name))
                        removed += 1
                    except OSError:
                        pass
    if removed:
        log("Cleaned up %d leftover item(s) from an interrupted run" % removed)


# ----------------------------------------------------------------- install notes + save locations
NOTES_NAME = "README - Install and saves.txt"
NOTES_VERSION = 1
PCGW = os.environ.get("GOGA_PCGW_URL", "https://www.pcgamingwiki.com")

# PCGamingWiki writes paths with {{p|...}} placeholders; turn them into something a person can follow.
PCGW_PLACEHOLDERS = {
    "game": "<game install folder>", "uid": "<user ID>", "username": "<your user name>", "steam": "<Steam folder>",
    "hkcu": "HKEY_CURRENT_USER", "hklm": "HKEY_LOCAL_MACHINE", "wow64": "WOW6432Node",
    "userprofile": "%USERPROFILE%", "userprofile\\documents": "%USERPROFILE%\\Documents",
    "userprofile\\appdata\\locallow": "%USERPROFILE%\\AppData\\LocalLow", "appdata": "%APPDATA%",
    "localappdata": "%LOCALAPPDATA%", "programdata": "%PROGRAMDATA%", "public": "%PUBLIC%",
    "windir": "%WINDIR%", "programfiles": "%PROGRAMFILES%",
    "linuxhome": "~", "xdgdatahome": "~/.local/share", "xdgconfighome": "~/.config",
    "osxhome": "~", "home": "~",
}
SAVE_PLATFORMS = {"windows": "Windows", "linux": "Linux", "os x": "macOS", "macos": "macOS", "mac os": "macOS"}


def _split_template(body):
    """Split template arguments on top-level | (ignores | inside nested {{ }} and [[ ]])."""
    parts, depth, cur, i = [], 0, "", 0
    while i < len(body):
        two = body[i:i + 2]
        if two in ("{{", "[["):
            depth += 1
            cur += two
            i += 2
            continue
        if two in ("}}", "]]"):
            depth -= 1
            cur += two
            i += 2
            continue
        if body[i] == "|" and depth == 0:
            parts.append(cur)
            cur = ""
        else:
            cur += body[i]
        i += 1
    parts.append(cur)
    return parts


def _clean_path(text):
    text = re.sub(r"<ref[^>]*?/>|<ref[^>]*>.*?</ref>", "", text, flags=re.S)
    text = re.sub(r"\{\{\s*p\s*\|\s*([^}]+?)\s*\}\}", lambda m: PCGW_PLACEHOLDERS.get(m.group(1).lower(), "<" + m.group(1) + ">"), text)
    text = re.sub(r"\[\[(?:[^|\]]*\|)?([^\]]*)\]\]", r"\1", text)
    text = re.sub(r"\{\{[^{}]*\}\}", "", text)
    text = re.sub(r"<[^>]+>", "", text)
    return re.sub(r"\s+", " ", text).strip()


def parse_save_locations(wikitext):
    """Pull {{Game data/saves|Platform|path|path...}} entries out of a PCGamingWiki article."""
    found = {}
    for m in re.finditer(r"\{\{\s*Game data/saves\s*\|", wikitext or ""):
        start, depth, i = m.end(), 1, m.end()
        while i < len(wikitext) and depth:
            if wikitext.startswith("{{", i):
                depth += 1
                i += 2
            elif wikitext.startswith("}}", i):
                depth -= 1
                i += 2
            else:
                i += 1
        args = _split_template(wikitext[start:i - 2])
        plat = SAVE_PLATFORMS.get(args[0].strip().lower()) if args else None
        if not plat:
            continue
        paths = [p for p in (_clean_path(a) for a in args[1:]) if p]
        for p in paths:
            if p not in found.setdefault(plat, []):
                found[plat].append(p)
    return found


def pcgw_link(gid):
    return PCGW + "/api/gog.php?page=" + str(gid)


def lookup_saves(gid):
    """Best effort: find the game's PCGamingWiki article by GOG ID and read its save locations."""
    base = PCGW + "/w/api.php?"
    q = urllib.parse.urlencode({"action": "cargoquery", "format": "json", "tables": "Infobox_game",
                                "fields": "Infobox_game._pageID=PageID,Infobox_game._pageName=Page",
                                "where": 'Infobox_game.GOGcom_ID HOLDS "%s"' % gid})
    rows = (http_json(base + q, retries=2) or {}).get("cargoquery") or []
    if not rows:
        return {"page": "", "paths": {}}
    info = rows[0].get("title") or {}
    q = urllib.parse.urlencode({"action": "parse", "format": "json", "pageid": info.get("PageID", ""), "prop": "wikitext"})
    data = http_json(base + q, retries=2) or {}
    text = ((data.get("parse") or {}).get("wikitext") or {}).get("*", "")
    page = info.get("Page", "")
    return {"page": PCGW + "/wiki/" + urllib.parse.quote(page.replace(" ", "_")) if page else "",
            "paths": parse_save_locations(text)}


def get_saves(gid, settings):
    """Cached per game; looked up again after 30 days, or right away if the last try failed."""
    if not settings.get("lookup_saves", True):
        return None
    g = get_state()["games"].get(str(gid), {})
    cached = g.get("saves")
    if cached and cached.get("ok") and time.time() - cached.get("at", 0) < 30 * 86400:
        return cached
    try:
        res = lookup_saves(gid)
        res.update(ok=True, at=time.time())
    except Exception as e:
        log("  Couldn't reach PCGamingWiki for save locations (%s); the notes will link to it instead" % e)
        res = {"ok": False, "at": time.time(), "page": "", "paths": {}}
    update_game(gid, saves=res)
    return res


def _pretty_list(items):
    return "\n".join("    " + i for i in items) if items else "    (none)"


def notes_text(title, year, key, gid, relpaths, versions, saves):
    rel = sorted(relpaths, key=lambda p: (p.count("/"), p.lower()))
    top = [p for p in rel if "/" not in p and p != NOTES_NAME]
    dlc_dirs = sorted({p.split("/")[1] for p in rel if p.startswith("DLC/") and p.count("/") >= 2})
    name = clean_title(title) + (" (" + str(year) + ")" if year else "")
    line = "=" * 64
    out = [name + " - " + LABEL.get(key, key), line,
           "Downloaded from GOG on " + datetime.now().strftime("%Y-%m-%d") + " by GOG Automatic Downloader."]
    if versions:
        out.append("Installer version: " + ", ".join(sorted(set(v for v in versions if v))))
    out += ["", "FILES IN THIS ARCHIVE", _pretty_list([p for p in rel if p != NOTES_NAME]), ""]

    out += ["HOW TO INSTALL", "-" * 14]
    if key == "windows":
        exes = [p for p in top if p.lower().endswith(".exe")]
        out += ["1. Extract this 7z into a folder.",
                "2. Run " + (exes[0] if exes else "the setup_....exe file") + ".",
                "   Keep any .bin files in the same folder: the installer reads them automatically.",
                "3. Follow the installer. GOG Galaxy is not needed."]
        if dlc_dirs:
            out.append("4. DLC: after the game is installed, run the setup file in each DLC folder\n"
                       "   (" + ", ".join(dlc_dirs) + ") and install it into the same game folder.")
        out += ["", "On Linux instead? Run the .exe with Wine, Proton (Steam > Add a Non-Steam Game),",
                "Lutris or Heroic. Or extract the files with: innoextract --gog \"" + (exes[0] if exes else "setup.exe") + "\""]
    elif key == "linux":
        sh = [p for p in top if p.lower().endswith(".sh")]
        f = sh[0] if sh else "<installer>.sh"
        out += ["1. Extract this 7z into a folder, then open a terminal in that folder.",
                "2. Make the installer runnable (extracting usually removes this permission):",
                "       chmod +x \"" + f + "\"",
                "3. Run it:",
                "       ./\"" + f + "\"",
                "   It installs to ~/GOG Games/ by default and adds a menu shortcut.",
                "   Start the game from the menu, or with start.sh inside the install folder.",
                "",
                "If the installer won't open or fails:",
                "   - Run it with bash instead:  bash \"" + f + "\"",
                "   - Or skip the installer and unpack the game directly (works for most GOG games):",
                "       unzip \"" + f + "\" \"data/noarch/*\" -d \"" + clean_title(title) + "\"",
                "     then run:  \"" + clean_title(title) + "/data/noarch/start.sh\"",
                "   - Missing libraries? Older games may need 32-bit libraries",
                "     (on Arch: enable [multilib] and install lib32-* packages; check PCGamingWiki below)."]
        if dlc_dirs:
            out.append("DLC: install the game first, then run each DLC's .sh (in " + ", ".join(dlc_dirs)
                       + ") the same way and point it at the same game folder.")
    elif key == "mac":
        out += ["1. Extract this 7z.",
                "2. Open the .pkg file (or the .dmg, then drag the app to Applications).",
                "3. If macOS blocks it, right-click the installer and choose Open."]
        if dlc_dirs:
            out.append("4. DLC: install the game first, then open each DLC's .pkg.")
    else:
        out += ["Bonus content (soundtracks, manuals, artwork, etc.). Nothing to install:",
                "extract the 7z and open the files. Zipped extras can be extracted the same way."]

    out += ["", "SAVE FILES", "-" * 10]
    paths = (saves or {}).get("paths") or {}
    want = {"windows": "Windows", "linux": "Linux", "mac": "macOS"}.get(key)
    order = ([want] if want in paths else []) + [p for p in ("Windows", "Linux", "macOS") if p in paths and p != want]
    if order:
        for plat in order:
            out.append(plat + ":")
            out += ["    " + p for p in paths[plat]]
        out += ["", "%USERPROFILE%, %APPDATA% etc. can be pasted into the Windows File Explorer address bar.",
                "On Linux, ~ is your home folder; folders starting with . are hidden (Ctrl+H shows them).",
                "Source: PCGamingWiki, which can be incomplete. Always back up saves before reinstalling."]
    else:
        out += ["Not found automatically. Most games save in one of these:",
                "    Windows: %USERPROFILE%\\Documents, %APPDATA%, %LOCALAPPDATA%,",
                "             %USERPROFILE%\\AppData\\LocalLow, or the game's install folder",
                "    Linux:   ~/.local/share, ~/.config, or the game's install folder"]
    out += ["More details: " + ((saves or {}).get("page") or pcgw_link(gid)), ""]
    return "\r\n".join("\n".join(out).split("\n"))


def write_notes(folder, title, year, key, gid, versions, settings):
    rel = []
    for root, _, files in os.walk(folder):
        for f in files:
            rel.append(os.path.relpath(os.path.join(root, f), folder).replace(os.sep, "/"))
    text = notes_text(title, year, key, gid, rel, versions, get_saves(gid, settings))
    with open(os.path.join(folder, NOTES_NAME), "w", encoding="utf-8") as f:
        f.write(text)


def archive_listing(path):
    sevenz = find_7z()
    r = subprocess.run([sevenz, "l", "-slt", "-ba", path], stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
    if r.returncode != 0:
        raise RuntimeError("couldn't read " + os.path.basename(path))
    names = []
    for line in r.stdout.decode("utf-8", "replace").splitlines():
        if line.startswith("Path = "):
            names.append(line[7:].replace("\\", "/"))
    return names


def add_notes_to_archive(gid, g, key, a, settings):
    """Put (or replace) the notes file inside an existing 7z without downloading the game again."""
    path = os.path.join(ARCHIVE_DIR, a["file"])
    size = os.path.getsize(path)
    reserve = int(settings.get("reserve_gb", 0)) * GIB
    # 7-Zip rewrites the archive into a temporary copy (kept in staging), then swaps it in.
    if free_bytes(STAGING_DIR) < size + STAGING_MARGIN or (
            same_disk(STAGING_DIR, ARCHIVE_DIR) and free_bytes(ARCHIVE_DIR) < size + STAGING_MARGIN + reserve):
        raise SpaceError("Not enough space to add notes to %s (needs about %s free). Skipped."
                         % (a["file"], human(size)))
    work = os.path.join(STAGING_DIR, "notes-" + str(gid) + "-" + key)
    shutil.rmtree(work, ignore_errors=True)
    os.makedirs(work)
    try:
        rel = [p for p in archive_listing(path) if p != NOTES_NAME]
        text = notes_text(g.get("title", ""), g.get("year_override") or g.get("year"), key, gid, rel,
                          [], get_saves(gid, settings))
        with open(os.path.join(work, NOTES_NAME), "w", encoding="utf-8") as f:
            f.write(text)
        r = subprocess.run([find_7z(), "a", "-t7z", "-mx0", "-y", "-bd", "-w" + work, path, NOTES_NAME],
                           cwd=work, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)
        if r.returncode != 0:
            err = r.stderr.decode("utf-8", "replace").strip().splitlines()
            raise RuntimeError("7z couldn't update %s: %s" % (a["file"], err[-1] if err else r.returncode))
        if settings.get("verify_archives", True):
            t = subprocess.run([find_7z(), "t", "-y", "-bd", path], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            if t.returncode != 0:
                raise RuntimeError(a["file"] + " failed its check after adding the notes. Use Re-download on this game.")
    finally:
        shutil.rmtree(work, ignore_errors=True)


def run_add_notes():
    if not sync_lock.acquire(blocking=False):
        log("Busy with a sync; try again when it finishes")
        return
    stop_flag.clear()
    try:
        probs = folder_problems()
        if probs:
            for pr in probs:
                log("NOT RUNNING: " + pr)
            return
        settings = get_settings()
        st = get_state()
        jobs = [(gid, g, k, a) for gid, g in st["games"].items() for k, a in (g.get("archives") or {}).items()
                if a.get("notes") != NOTES_VERSION and os.path.exists(os.path.join(ARCHIVE_DIR, a.get("file", "")))]
        log("Adding install notes to %d 7z file(s) (nothing is downloaded again)" % len(jobs))
        status.update(state="running", games_total=len(jobs), games_done=0, done=0, total=0)
        done = 0
        for gid, g, key, a in jobs:
            if stop_flag.is_set():
                log("Stopped by user")
                break
            status.update(game="Adding notes: " + (g.get("title") or ""), file=a["file"])
            try:
                add_notes_to_archive(gid, g, key, a, settings)
                with file_lock:
                    st2 = get_state()
                    arc = st2["games"][gid]["archives"][key]
                    arc.update(notes=NOTES_VERSION, size=os.path.getsize(os.path.join(ARCHIVE_DIR, arc["file"])))
                    save_json(STATE_FILE, st2)
                done += 1
            except Exception as e:
                log("  " + str(e))
            status["games_done"] += 1
        log("Install notes added to %d of %d 7z file(s)" % (done, len(jobs)))
    finally:
        try:
            clean_leftovers()
        except Exception:
            pass
        status.update(state="idle", game="", file="", done=0, total=0)
        sync_lock.release()


# ----------------------------------------------------------------- sync
def process_game(product, settings, force=False):
    gid = str(product["id"])
    title = product.get("title") or "Unknown"
    status.update(game=title, file="", done=0, total=0)
    details = http_json(EMBED + "/account/gameDetails/%s.json" % gid, get_token())
    title = details.get("title") or title
    st = get_state()
    g = st["games"].get(gid, {"archives": {}})
    year = g.get("year_override") or g.get("year")
    if not g.get("year"):
        g["year"] = resolve_year(gid, details)
        year = g.get("year_override") or g["year"]
    g = update_game(gid, title=title, slug=product.get("slug", ""), year=g["year"], error="")
    archives = dict(g.get("archives") or {})
    made = 0

    keys = [k for k, _, _ in PLATFORMS if settings["platforms"].get(k)]
    if settings["include_extras"]:
        keys.append("extras")

    for key in keys:
        files = plan_for(details, key, settings)
        if not files:
            continue
        sig = signature(files)
        name = archive_name(title, year, key)
        final = os.path.join(ARCHIVE_DIR, name)
        prev = archives.get(key) or {}
        old_path = os.path.join(ARCHIVE_DIR, prev.get("file", "")) if prev.get("file") else ""

        if not force and not prev and os.path.exists(final):
            # The app's records were lost (e.g. config wiped) but the 7z is already here: keep it.
            try:
                has_notes = NOTES_NAME in archive_listing(final)
            except Exception:
                has_notes = None
            if has_notes is not None:
                archives[key] = {"file": name, "sig": sig, "updated": "found", "size": os.path.getsize(final),
                                 "notes": NOTES_VERSION if has_notes else 0}
                update_game(gid, archives=archives)
                log("  %s: found %s already in the games folder, kept it (no download)" % (LABEL[key], name))
                continue
            log("  %s: %s is in the folder but can't be read, so it will be replaced" % (LABEL[key], name))

        if (not force and prev.get("sig") == sig and old_path and os.path.exists(old_path)
                and prev.get("size") and os.path.getsize(old_path) != prev["size"]):
            log("  %s: %s changed size on disk (damaged or incomplete?), downloading it again"
                % (LABEL[key], prev["file"]))
            prev = dict(prev, sig="")

        if not force and prev.get("sig") == sig and old_path and os.path.exists(old_path):
            if prev["file"] != name:  # title or year changed: just rename
                os.replace(old_path, final)
                log("  Renamed %s -> %s" % (prev["file"], name))
                archives[key] = dict(prev, file=name)
                update_game(gid, archives=archives)
            continue

        log("  %s: %s %s" % (LABEL[key], "updating" if prev else "downloading", "(%d file%s)" % (len(files), "" if len(files) == 1 else "s")))
        check_room(sum(parse_size(f["size"]) for f in files), settings)
        work = os.path.join(STAGING_DIR, gid, key)
        shutil.rmtree(work, ignore_errors=True)
        try:
            for f in files:
                download(f, os.path.join(work, f["subdir"]) if f["subdir"] else work)
            write_notes(work, title, year, key, gid, [f["version"] for f in files], settings)
            status.update(file="Packing " + name)
            make_archive(work, final, settings["keep_previous"], settings.get("verify_archives", True))
            if old_path and os.path.exists(old_path) and os.path.abspath(old_path) != os.path.abspath(final):
                if settings["keep_previous"]:
                    move_to_previous(old_path)
                else:
                    os.remove(old_path)
            archives[key] = {"file": name, "sig": sig, "updated": datetime.now().strftime("%Y-%m-%d"),
                             "size": os.path.getsize(final), "notes": NOTES_VERSION}
            update_game(gid, archives=archives)
            made += 1
            log("  Saved " + name)
        finally:
            shutil.rmtree(work, ignore_errors=True)
    shutil.rmtree(os.path.join(STAGING_DIR, gid), ignore_errors=True)
    return made


def run_sync(only=None, force=False):
    if not sync_lock.acquire(blocking=False):
        log("A sync is already running")
        return
    stop_flag.clear()
    try:
        probs = folder_problems()
        if probs:
            for pr in probs:
                log("NOT SYNCING: " + pr)
            set_result("bad", "Didn't run: a folder problem (see the red box)")
            return
        clean_leftovers()
        settings = get_settings()
        status.update(state="running", game="Checking your GOG sign-in", file="", done=0, total=0)
        auth = check_gog_auth()
        if auth in ("expired", "missing"):
            raise AuthError("not signed in to GOG" if auth == "missing" else auth_status.get("msg") or "sign-in expired")
        status.update(game="Reading your GOG library")
        log("Sync started" + (" (re-downloading one game)" if force else " (one game)" if only else ""))
        library = fetch_library()
        if only:
            library = [p for p in library if str(p["id"]) == str(only)]
        with file_lock:
            st = get_state()
            for p in library:
                g = st["games"].setdefault(str(p["id"]), {"archives": {}})
                g.setdefault("title", p.get("title"))
            save_json(STATE_FILE, st)
        status.update(games_total=len(library), games_done=0)
        log("Library has %d game(s)" % len(library))
        failures = 0
        updated = 0
        outcome = None
        for p in library:
            if stop_flag.is_set():
                log("Stopped by user")
                outcome = ("warn", "Stopped by you")
                break
            log(p.get("title", str(p["id"])))
            try:
                if process_game(p, settings, force):
                    updated += 1
            except InterruptedError:
                log("Stopped by user")
                outcome = ("warn", "Stopped by you")
                break
            except AuthError:
                raise
            except DiskFullError as e:
                update_game(p["id"], error="Disk full; nothing was kept. It will be retried next sync.")
                log("  STOPPED: %s. Partial files were removed. Free up space, then sync again." % e)
                outcome = ("bad", "Stopped: disk full. Free up space and sync again.")
                break
            except SpaceError as e:
                failures += 1
                update_game(p["id"], error=str(e))
                log("  " + str(e))
                status["games_done"] += 1
                continue
            except Exception as e:
                failures += 1
                update_game(p["id"], error=str(e)[:300])
                log("  ERROR: %s" % e)
                traceback.print_exc()
            status["games_done"] += 1
        with file_lock:
            st = get_state()
            st["last_sync"] = now_str()
            save_json(STATE_FILE, st)
        log("Sync finished" + (" with %d error(s)" % failures if failures else ""))
        done_txt = ("%d game%s updated" % (updated, "" if updated == 1 else "s")) if updated else "nothing new"
        if outcome:
            set_result(outcome[0], outcome[1] + " · " + done_txt)
        elif failures:
            set_result("warn", "%d game%s had a problem (see Errors in the Library) · %s"
                       % (failures, "" if failures == 1 else "s", done_txt))
        else:
            set_result("ok", "OK · " + done_txt)
    except AuthError as e:
        set_auth("expired", str(e)) if signed_in() else set_auth("missing")
        log("Sign-in problem: %s. Sign in again under GOG account." % e)
        set_result("bad", "Didn't run: GOG sign-in " + ("expired" if signed_in() else "missing") + ". Sign in again under GOG account.")
    except Exception as e:
        log("Sync failed: %s" % e)
        set_result("bad", "Failed: " + str(e)[:160])
        traceback.print_exc()
    finally:
        try:
            clean_leftovers()
        except Exception:
            pass
        status.update(state="idle", game="", file="", done=0, total=0)
        sync_lock.release()


def start_sync(only=None, force=False):
    threading.Thread(target=run_sync, args=(only, force), daemon=True).start()


def scheduler():
    while True:
        try:
            s = get_settings()
            now = datetime.now()
            today = now.strftime("%Y-%m-%d")
            if s["schedule_enabled"] and now.hour == int(s["schedule_hour"]) and signed_in():
                with file_lock:
                    st = get_state()
                    due = st.get("last_scheduled") != today
                    if due:
                        st["last_scheduled"] = today
                        save_json(STATE_FILE, st)
                if due:
                    log("Scheduled sync")
                    start_sync()
        except Exception as e:
            log("Scheduler error: %s" % e)
        time.sleep(30)


def set_year_override(gid, year):
    year = year.strip()
    if year and not re.fullmatch(r"\d{4}", year):
        raise ValueError("Year must be 4 digits")
    with file_lock:
        st = get_state()
        g = st["games"].get(str(gid))
        if not g:
            return
        g["year_override"] = year
        eff = year or g.get("year", "")
        for key, a in (g.get("archives") or {}).items():
            new = archive_name(g.get("title", ""), eff, key)
            old = os.path.join(ARCHIVE_DIR, a["file"])
            if a["file"] != new and os.path.exists(old):
                os.replace(old, os.path.join(ARCHIVE_DIR, new))
                log("Renamed %s -> %s" % (a["file"], new))
                a["file"] = new
        save_json(STATE_FILE, st)


# ----------------------------------------------------------------- web UI
LOGO = ("<svg xmlns='http://www.w3.org/2000/svg' viewBox='0 0 64 64'>"
        "<defs><linearGradient id='g' x1='0' y1='0' x2='1' y2='1'>"
        "<stop offset='0' stop-color='#a96cf0'/><stop offset='1' stop-color='#5b3fd1'/></linearGradient></defs>"
        "<rect x='4' y='4' width='56' height='56' rx='14' fill='url(#g)'/>"
        "<rect x='14' y='30' width='36' height='20' rx='4' fill='none' stroke='#fff' stroke-width='4'/>"
        "<path d='M32 12v20M23 24l9 9 9-9' fill='none' stroke='#fff' stroke-width='4' stroke-linecap='round' stroke-linejoin='round'/>"
        "<path d='M26 40h12' stroke='#fff' stroke-width='4' stroke-linecap='round'/></svg>")

CSS = """
:root{
  --bg:#0b0d12;--bg2:#10131a;--card:#151922;--card2:#1b202b;--line:#252b38;--line2:#313848;
  --text:#e9ecf2;--dim:#8d95a7;--faint:#5f677a;
  --acc:#a46cf2;--acc2:#6b4fe6;--accsoft:rgba(164,108,242,.14);
  --ok:#3ecf8e;--oksoft:rgba(62,207,142,.13);--warn:#f5b14c;--bad:#f2667a;--badsoft:rgba(242,102,122,.12);
  --r:16px;--shadow:0 1px 0 rgba(255,255,255,.03) inset,0 10px 30px -12px rgba(0,0,0,.6);
  color-scheme:dark}
@media (prefers-color-scheme:light){:root{
  --bg:#f4f5f9;--bg2:#eceef4;--card:#ffffff;--card2:#f6f7fb;--line:#e3e6ee;--line2:#d3d8e3;
  --text:#171a23;--dim:#5d6578;--faint:#8b93a5;--accsoft:rgba(124,77,230,.10);
  --oksoft:rgba(30,170,110,.12);--ok:#16a06a;--badsoft:rgba(220,60,80,.10);--bad:#d63c55;
  --shadow:0 1px 2px rgba(20,25,40,.05),0 8px 24px -12px rgba(20,25,40,.18);color-scheme:light}}
*{box-sizing:border-box}[hidden]{display:none!important}
html{background:var(--bg)}
body{margin:0;min-height:100vh;color:var(--text);
  font:15px/1.5 Inter,ui-sans-serif,system-ui,-apple-system,"Segoe UI",Roboto,sans-serif;
  background:radial-gradient(1200px 500px at 85% -120px,var(--accsoft),transparent 70%),var(--bg);
  -webkit-font-smoothing:antialiased}
a{color:var(--acc)}
.num{font-variant-numeric:tabular-nums}
/* top bar */
.top{position:sticky;top:0;z-index:5;backdrop-filter:blur(14px);-webkit-backdrop-filter:blur(14px);
  background:color-mix(in srgb,var(--bg) 78%,transparent);border-bottom:1px solid var(--line)}
.top .in{max-width:1240px;margin:0 auto;padding:12px 20px;display:flex;align-items:center;gap:12px}
.brand{display:flex;align-items:center;gap:11px;min-width:0}
.brand svg{width:34px;height:34px;flex:none;filter:drop-shadow(0 4px 12px rgba(124,77,230,.35))}
.brand b{font-size:16px;letter-spacing:-.01em;white-space:nowrap;overflow:hidden;text-overflow:ellipsis}
.pill{font-size:11.5px;color:var(--dim);border:1px solid var(--line);border-radius:999px;padding:2px 8px;white-space:nowrap}
.sp{flex:1}
.chip{display:inline-flex;align-items:center;gap:7px;font-size:13px;font-weight:600;border-radius:999px;
  padding:5px 11px;background:var(--card2);border:1px solid var(--line);white-space:nowrap}
.dot{width:8px;height:8px;border-radius:50%;background:var(--faint)}
.chip.run{color:var(--acc);border-color:color-mix(in srgb,var(--acc) 40%,var(--line));background:var(--accsoft)}
.chip.run .dot{background:var(--acc);animation:pulse 1.4s ease-in-out infinite}
.chip.ok .dot{background:var(--ok)}
@keyframes pulse{0%,100%{box-shadow:0 0 0 0 color-mix(in srgb,var(--acc) 60%,transparent)}50%{box-shadow:0 0 0 6px transparent}}
.user{display:flex;align-items:center;gap:8px;color:var(--dim);font-size:13px}
.avatar{width:30px;height:30px;border-radius:50%;display:grid;place-items:center;font-weight:700;font-size:13px;
  color:#fff;background:linear-gradient(135deg,var(--acc),var(--acc2))}
/* layout */
.wrap{max-width:1240px;margin:0 auto;padding:22px 20px 48px}
.layout{display:grid;grid-template-columns:minmax(0,1fr) 360px;gap:20px;align-items:start}
.col{display:grid;gap:20px;min-width:0}
@media(max-width:980px){.layout{grid-template-columns:1fr}}
.card{background:var(--card);border:1px solid var(--line);border-radius:var(--r);box-shadow:var(--shadow);padding:20px}
.card h2{font-size:15px;margin:0;letter-spacing:-.01em}
.card .sub{color:var(--dim);font-size:13px;margin:2px 0 0}
.head{display:flex;align-items:center;gap:12px;flex-wrap:wrap;margin-bottom:14px}
.head>.ico+div{flex:1;min-width:0}
.ico{width:34px;height:34px;border-radius:10px;display:grid;place-items:center;flex:none;background:var(--accsoft);color:var(--acc)}
.ico svg{width:18px;height:18px}
/* buttons */
button,.btn{white-space:nowrap;font:inherit;font-weight:600;font-size:14px;border:0;border-radius:10px;padding:9px 16px;cursor:pointer;
  display:inline-flex;align-items:center;justify-content:center;gap:8px;text-decoration:none;transition:filter .15s,transform .05s,background .15s}
button:active{transform:translateY(1px)}
.primary{color:#fff;background:linear-gradient(135deg,var(--acc),var(--acc2));box-shadow:0 6px 18px -8px rgba(124,77,230,.8)}
.primary:hover{filter:brightness(1.08)}
.ghost{background:var(--card2);color:var(--text);border:1px solid var(--line)}
.ghost:hover{border-color:var(--line2)}
.danger{background:var(--badsoft);color:var(--bad);border:1px solid transparent}
.sm{padding:6px 11px;font-size:13px;border-radius:9px}
.block{width:100%}
button[disabled]{opacity:.45;cursor:not-allowed;box-shadow:none}
button svg,.btn svg{width:16px;height:16px;flex:none}
/* inputs */
input[type=text],input[type=password],input[type=number],input[type=search],select{
  font:inherit;color:var(--text);background:var(--bg2);border:1px solid var(--line);border-radius:10px;
  padding:9px 12px;width:100%;outline:none;transition:border-color .15s,box-shadow .15s}
input:focus,select:focus{border-color:var(--acc);box-shadow:0 0 0 3px var(--accsoft)}
.field{display:grid;gap:6px;margin:12px 0;font-size:13px;color:var(--dim);font-weight:500}
/* switches */
.opt{display:flex;align-items:center;justify-content:space-between;gap:14px;padding:10px 0;border-top:1px solid var(--line);cursor:pointer}
.opt:first-of-type{border-top:0}
.opt span{font-size:14px}.opt small{display:block;color:var(--dim);font-size:12.5px;margin-top:1px}
input.tg{appearance:none;-webkit-appearance:none;flex:none;width:40px;height:23px;border-radius:999px;margin:0;cursor:pointer;
  background:var(--line2);position:relative;transition:background .2s}
input.tg::after{content:"";position:absolute;top:3px;left:3px;width:17px;height:17px;border-radius:50%;background:#fff;
  box-shadow:0 1px 3px rgba(0,0,0,.35);transition:transform .2s}
input.tg:checked{background:linear-gradient(135deg,var(--acc),var(--acc2))}
input.tg:checked::after{transform:translateX(17px)}
input.tg:focus-visible{box-shadow:0 0 0 3px var(--accsoft)}
.group{margin-top:16px}.group:first-child{margin-top:4px}
.group>b{display:block;font-size:11.5px;text-transform:uppercase;letter-spacing:.08em;color:var(--faint);margin-bottom:2px}
.inline{display:flex;align-items:center;gap:8px;flex-wrap:wrap}
.inline input[type=number]{width:84px}
/* hero */
.hero{padding:22px;position:relative;overflow:hidden}
.hero::before{content:"";position:absolute;inset:-1px;border-radius:inherit;pointer-events:none;
  background:linear-gradient(135deg,var(--accsoft),transparent 45%)}
.hero>*{position:relative}
.now{font-size:20px;font-weight:700;letter-spacing:-.015em;margin:2px 0 2px;min-height:30px}
.file{color:var(--dim);font-size:13px;min-height:20px;overflow-wrap:anywhere}
.bar{height:8px;background:var(--bg2);border:1px solid var(--line);border-radius:999px;overflow:hidden;margin:12px 0 8px}
.bar i{display:block;height:100%;width:0;border-radius:inherit;background:linear-gradient(90deg,var(--acc2),var(--acc));transition:width .6s ease}
.meta{display:flex;justify-content:space-between;gap:10px;color:var(--dim);font-size:12.5px;flex-wrap:wrap}
.stats{display:grid;grid-template-columns:repeat(4,minmax(0,1fr));gap:12px;margin-top:18px}
@media(max-width:700px){.stats{grid-template-columns:repeat(2,minmax(0,1fr))}}
.stat{background:var(--card2);border:1px solid var(--line);border-radius:12px;padding:12px 14px;min-width:0}
.stat small{display:block;color:var(--dim);font-size:12px}
.stat b{display:block;font-size:20px;letter-spacing:-.02em;margin-top:2px;white-space:nowrap;overflow:hidden;text-overflow:ellipsis}
.mini{height:5px;border-radius:999px;background:var(--bg2);overflow:hidden;margin-top:8px}
.mini i{display:block;height:100%;background:var(--ok);border-radius:inherit}
.mini i.hi{background:var(--warn)}.mini i.full{background:var(--bad)}
/* alerts */
.alert{border-radius:var(--r);padding:14px 16px;border:1px solid;display:flex;gap:12px;align-items:flex-start}
.alert.bad{background:var(--badsoft);border-color:color-mix(in srgb,var(--bad) 35%,transparent)}
.alert.bad b{color:var(--bad)}
.alert ul{margin:6px 0 4px;padding-left:18px}.alert p{margin:4px 0 0;color:var(--dim);font-size:13px}
.alert svg{width:20px;height:20px;flex:none;color:var(--bad);margin-top:2px}
.ok{color:var(--ok)}.bad{color:var(--bad)}.dim{color:var(--dim)}
/* library */
.tools{display:flex;gap:8px;flex-wrap:wrap;align-items:center;margin-left:auto}
.tools input{width:200px}
.seg{display:inline-flex;background:var(--bg2);border:1px solid var(--line);border-radius:10px;padding:3px}
.seg button{background:transparent;color:var(--dim);padding:5px 10px;font-size:12.5px;border-radius:7px}
.seg button.on{background:var(--card);color:var(--text);box-shadow:0 1px 3px rgba(0,0,0,.25)}
.games{display:grid}
.game{display:grid;grid-template-columns:minmax(0,1fr) auto auto auto;gap:14px;align-items:center;padding:12px 4px;border-top:1px solid var(--line)}
.game:first-child{border-top:0}
.game .t{font-weight:600;overflow:hidden;text-overflow:ellipsis}
.game .err{color:var(--bad);font-size:12.5px;margin-top:2px}
.tags{display:flex;gap:6px;flex-wrap:wrap;margin-top:6px}
.tag{font-size:12px;border-radius:7px;padding:2px 8px;background:var(--card2);border:1px solid var(--line);color:var(--dim);white-space:nowrap}
.tag b{color:var(--text);font-weight:600}
.tag.none{border-style:dashed}
.yr{display:flex;gap:6px;align-items:center}
.yr input{width:70px;padding:6px 8px;text-align:center}
@media(max-width:640px){.game{grid-template-columns:1fr auto auto}.game>div:first-child{grid-column:1/-1}.game .yr{grid-column:1}.tools input{width:100%}.tools{width:100%}}
.empty{color:var(--dim);text-align:center;padding:26px 10px}
@media(max-width:560px){.hero .head>div:first-child{flex-basis:100%}.hero .head form,.hero .head form button{width:100%}.top .pill{display:none}.top .in{padding:10px 14px}.wrap{padding:16px 12px 40px}.card{padding:16px}}
/* log */
pre{margin:0;background:#07090d;color:#cfd5e1;border:1px solid var(--line);border-radius:12px;padding:12px 14px;
  max-height:340px;overflow:auto;font:12px/1.55 ui-monospace,SFMono-Regular,Menlo,Consolas,monospace;white-space:pre-wrap}
details>summary{cursor:pointer;list-style:none;display:flex;align-items:center;gap:8px;color:var(--dim);font-size:13.5px;font-weight:600}
details>summary::-webkit-details-marker{display:none}
details>summary::before{content:"";width:7px;height:7px;border-right:2px solid currentColor;border-bottom:2px solid currentColor;transform:rotate(-45deg);transition:transform .2s;margin-right:2px}
details[open]>summary::before{transform:rotate(45deg)}
ol.steps{margin:6px 0 14px;padding-left:20px;color:var(--dim)}ol.steps li{margin:4px 0}
.status-row{display:flex;align-items:center;gap:10px;padding:10px 12px;border-radius:12px;background:var(--oksoft);color:var(--ok);font-weight:600;font-size:14px}
.status-row .dot{background:var(--ok)}
.status-row.bad{background:var(--badsoft);color:var(--bad)}.status-row.bad .dot{background:var(--bad)}
.status-row.warn{background:rgba(245,177,76,.13);color:var(--warn)}.status-row.warn .dot{background:var(--warn)}
.result{display:inline-flex;align-items:center;gap:8px;margin-top:10px;font-size:13px;font-weight:600;border-radius:999px;padding:4px 12px 4px 5px}
.result::first-letter{}
.result.ok{background:var(--oksoft);color:var(--ok)}.result.warn{background:rgba(245,177,76,.13);color:var(--warn)}.result.bad{background:var(--badsoft);color:var(--bad)}
.result{text-indent:0}.result>span{font-weight:500}
/* auth */
.auth{min-height:100vh;display:grid;place-items:center;padding:24px}
.auth .card{width:100%;max-width:400px;padding:30px}
.auth .logo{display:grid;place-items:center;margin-bottom:16px}
.auth .logo svg{width:60px;height:60px;filter:drop-shadow(0 10px 24px rgba(124,77,230,.45))}
.auth h1{font-size:22px;text-align:center;margin:0;letter-spacing:-.02em}
.auth .sub{text-align:center;color:var(--dim);margin:6px 0 18px;font-size:14px}
.auth .err{background:var(--badsoft);color:var(--bad);border-radius:10px;padding:9px 12px;font-size:13.5px;margin-bottom:6px}
.auth .foot{text-align:center;color:var(--faint);font-size:12px;margin-top:16px}
.toast{background:var(--badsoft);color:var(--bad);border:1px solid color-mix(in srgb,var(--bad) 35%,transparent);border-radius:12px;padding:11px 14px;font-weight:500}
"""

ICONS = {
    "sync": "<svg viewBox='0 0 24 24' fill='none' stroke='currentColor' stroke-width='2' stroke-linecap='round' stroke-linejoin='round'><path d='M21 12a9 9 0 0 1-15.3 6.4L3 16'/><path d='M3 12A9 9 0 0 1 18.3 5.6L21 8'/><path d='M21 3v5h-5'/><path d='M3 21v-5h5'/></svg>",
    "stop": "<svg viewBox='0 0 24 24' fill='currentColor'><rect x='6' y='6' width='12' height='12' rx='2'/></svg>",
    "user": "<svg viewBox='0 0 24 24' fill='none' stroke='currentColor' stroke-width='2' stroke-linecap='round'><circle cx='12' cy='8' r='4'/><path d='M4 21a8 8 0 0 1 16 0'/></svg>",
    "gear": "<svg viewBox='0 0 24 24' fill='none' stroke='currentColor' stroke-width='2' stroke-linecap='round' stroke-linejoin='round'><circle cx='12' cy='12' r='3'/><path d='M19.4 15a1.7 1.7 0 0 0 .3 1.8l.1.1a2 2 0 1 1-2.8 2.8l-.1-.1a1.7 1.7 0 0 0-1.8-.3 1.7 1.7 0 0 0-1 1.5V21a2 2 0 1 1-4 0v-.1a1.7 1.7 0 0 0-1.1-1.5 1.7 1.7 0 0 0-1.8.3l-.1.1a2 2 0 1 1-2.8-2.8l.1-.1a1.7 1.7 0 0 0 .3-1.8 1.7 1.7 0 0 0-1.5-1H3a2 2 0 1 1 0-4h.1a1.7 1.7 0 0 0 1.5-1.1 1.7 1.7 0 0 0-.3-1.8l-.1-.1a2 2 0 1 1 2.8-2.8l.1.1a1.7 1.7 0 0 0 1.8.3H9a1.7 1.7 0 0 0 1-1.5V3a2 2 0 1 1 4 0v.1a1.7 1.7 0 0 0 1 1.5 1.7 1.7 0 0 0 1.8-.3l.1-.1a2 2 0 1 1 2.8 2.8l-.1.1a1.7 1.7 0 0 0-.3 1.8V9a1.7 1.7 0 0 0 1.5 1H21a2 2 0 1 1 0 4h-.1a1.7 1.7 0 0 0-1.5 1z'/></svg>",
    "games": "<svg viewBox='0 0 24 24' fill='none' stroke='currentColor' stroke-width='2' stroke-linecap='round' stroke-linejoin='round'><rect x='2' y='6' width='20' height='12' rx='4'/><path d='M6 12h4M8 10v4'/><circle cx='15.5' cy='11' r='.8' fill='currentColor'/><circle cx='17.5' cy='13' r='.8' fill='currentColor'/></svg>",
    "log": "<svg viewBox='0 0 24 24' fill='none' stroke='currentColor' stroke-width='2' stroke-linecap='round'><path d='M4 6h16M4 12h16M4 18h10'/></svg>",
    "link": "<svg viewBox='0 0 24 24' fill='none' stroke='currentColor' stroke-width='2' stroke-linecap='round' stroke-linejoin='round'><path d='M10 13a5 5 0 0 0 7.5.5l3-3a5 5 0 0 0-7-7l-1.7 1.7'/><path d='M14 11a5 5 0 0 0-7.5-.5l-3 3a5 5 0 0 0 7 7l1.7-1.7'/></svg>",
    "download": "<svg viewBox='0 0 24 24' fill='none' stroke='currentColor' stroke-width='2' stroke-linecap='round' stroke-linejoin='round'><path d='M12 3v12'/><path d='m7 10 5 5 5-5'/><path d='M5 21h14'/></svg>",
    "doc": "<svg viewBox='0 0 24 24' fill='none' stroke='currentColor' stroke-width='2' stroke-linecap='round' stroke-linejoin='round'><path d='M14 3H6a2 2 0 0 0-2 2v14a2 2 0 0 0 2 2h12a2 2 0 0 0 2-2V9z'/><path d='M14 3v6h6M8 13h8M8 17h6'/></svg>",
    "warn": "<svg viewBox='0 0 24 24' fill='none' stroke='currentColor' stroke-width='2' stroke-linecap='round' stroke-linejoin='round'><path d='M10.3 3.9 1.8 18a2 2 0 0 0 1.7 3h17a2 2 0 0 0 1.7-3L13.7 3.9a2 2 0 0 0-3.4 0z'/><path d='M12 9v4M12 17h.01'/></svg>",
}

JS = """
const $=id=>document.getElementById(id);let was=null;
async function poll(){try{const r=await fetch('api/status',{cache:'no-store'});if(r.status===401){location.href='login';return}
const s=await r.json();const run=s.state==='running';
$('chip').className='chip '+(run?'run':'ok');$('chiptxt').textContent=run?'Syncing':'Idle';
$('now').textContent=run?(s.game||'Starting…'):'All caught up';
$('file').textContent=run?(s.file||''):($('file').dataset.idle||'');
const pct=s.total?Math.min(100,Math.round(100*s.done/s.total)):0;
$('pb').style.width=(run?pct:0)+'%';
$('bytes').textContent=run&&s.total?(s.done_h+' of '+s.total_h+' · '+pct+'%'):'';
$('games').textContent=run&&s.games_total?((s.games_done+1>s.games_total?s.games_total:s.games_done+1)+' of '+s.games_total+' games'):'';
$('runbtn').hidden=run;$('stopbtn').hidden=!run;
const lg=$('log');const atEnd=lg.scrollTop+lg.clientHeight>=lg.scrollHeight-8;lg.textContent=s.log.join('\\n');if(atEnd)lg.scrollTop=lg.scrollHeight;
if(was===true&&!run)setTimeout(()=>location.reload(),800);was=run;
}catch(e){}}
setInterval(poll,2000);poll();
let filt='all';
function lib(){const q=($('q').value||'').toLowerCase();let n=0;
document.querySelectorAll('.game').forEach(g=>{const ok=(filt==='all'||g.dataset.state===filt)&&g.dataset.t.includes(q);g.hidden=!ok;if(ok)n++});
$('nores').hidden=n>0}
document.querySelectorAll('.seg button').forEach(b=>b.onclick=()=>{document.querySelectorAll('.seg button').forEach(x=>x.classList.remove('on'));b.classList.add('on');filt=b.dataset.f;lib()});
if($('q'))$('q').oninput=lib;
"""


def page(body, poll=True, title="GOG Automatic Downloader"):
    return ("<!doctype html><html lang=en><head><meta charset=utf-8>"
            "<meta name=viewport content='width=device-width,initial-scale=1'>"
            "<meta name=theme-color content='#0b0d12'>"
            "<title>" + esc(title) + "</title><link rel=icon href='favicon.svg'><style>" + CSS + "</style></head><body>"
            + body + ("<script>" + JS + "</script>" if poll else "") + "</body></html>")


def esc(s):
    return html.escape(str(s if s is not None else ""))


def next_sync_text(s):
    if not s["schedule_enabled"]:
        return "Automatic sync is off"
    now = datetime.now()
    h = int(s["schedule_hour"])
    when = datetime(2000, 1, 1, h).strftime("%I:00 %p").lstrip("0")
    return "Next automatic sync " + ("today" if now.hour < h else "tomorrow") + " at " + when


def toggle(name, checked, text, hint=""):
    return ("<label class=opt><span>" + text + ("<small>" + hint + "</small>" if hint else "") + "</span>"
            "<input class=tg type=checkbox name=" + name + (" checked" if checked else "") + "></label>")


def render_home(msg=""):
    s = get_settings()
    st = get_state()
    sevenz = find_7z()
    probs = folder_problems()
    user = get_auth().get("username") or ""
    games = sorted(st["games"].items(), key=lambda kv: (kv[1].get("title") or "").lower())
    n_arch = sum(len(g.get("archives") or {}) for _, g in games)
    arch_size = sum((a.get("size") or 0) for _, g in games for a in (g.get("archives") or {}).values())
    try:
        du = shutil.disk_usage(ARCHIVE_DIR)
        used_pct = int(100 * (du.total - du.free) / du.total) if du.total else 0
        free_txt, total_txt = human(du.free), human(du.total)
    except OSError:
        used_pct, free_txt, total_txt = 0, "–", "–"

    out = []
    # top bar
    out.append(
        "<header class=top><div class=in><div class=brand>" + LOGO + "<b>GOG Automatic Downloader</b>"
        "<span class=pill>" + esc(VERSION.replace("-mk", " mk")) + "</span></div><div class=sp></div>"
        "<span id=chip class='chip ok'><i class=dot></i><span id=chiptxt>Idle</span></span>"
        "<div class=user><span class=avatar>" + esc((user[:1] or "?").upper()) + "</span>"
        "<form method=post action=logout><button class='ghost sm' title='Sign out'>Sign out</button></form></div>"
        "</div></header><div class=wrap>")
    if msg:
        out.append("<div class=toast style='margin-bottom:20px'>" + msg + "</div>")
    if probs:
        out.append("<div class='alert bad' style='margin-bottom:20px'>" + ICONS["warn"] + "<div><b>Syncing is paused</b><ul>"
                   + "".join("<li>" + esc(p) + "</li>" for p in probs)
                   + "</ul><p>Fix it in Apps › Installed › gog-automatic-downloader › Edit, then Save. "
                     "Nothing is downloaded until this message is gone.</p></div></div>")
    if auth_status["state"] == "expired" or (auth_status["state"] == "missing" and games):
        out.append("<div class='alert bad' style='margin-bottom:20px'>" + ICONS["warn"] + "<div><b>"
                   + ("GOG sign-in expired" if auth_status["state"] == "expired" else "Not signed in to GOG")
                   + "</b><p>Nothing can be downloaded until you sign in again under <b>GOG account</b>. "
                     "Your settings and 7z files are fine.</p></div></div>")
    out.append("<div class=layout><div class=col>")

    # hero / status
    idle_line = "Last sync " + (st.get("last_sync") or "never") + " · " + next_sync_text(s)
    bar_cls = "full" if used_pct >= 95 else ("hi" if used_pct >= 85 else "")
    out.append(
        "<section class='card hero'><div class=head><div style='min-width:0;flex:1'>"
        "<div class=sub>Status</div><div class=now id=now>All caught up</div>"
        "<div class=file id=file data-idle='" + esc(idle_line) + "'>" + esc(idle_line) + "</div>"
        + (lambda r: ("<div class='result " + esc(r.get("level", "ok")) + "'>"
                      + {"ok": "✓", "warn": "!", "bad": "✕"}.get(r.get("level"), "")
                      + "<span>Last run " + esc(r.get("when", "")) + ": " + esc(r.get("summary", "")) + "</span></div>")
           if r else "")(st.get("last_result")) + "</div>"
        "<form method=post action=sync><button class=primary id=runbtn" + (" disabled" if probs else "") + ">"
        + ICONS["sync"] + "Sync now</button></form>"
        "<form method=post action=stop><button class=danger id=stopbtn hidden>" + ICONS["stop"] + "Stop</button></form></div>"
        "<div class=bar><i id=pb></i></div><div class=meta><span id=games class=num></span><span id=bytes class=num></span></div>"
        "<div class=stats>"
        "<div class=stat><small>Games</small><b class=num>" + str(len(games)) + "</b></div>"
        "<div class=stat><small>7z files</small><b class=num>" + str(n_arch) + "</b></div>"
        "<div class=stat><small>Archived</small><b class=num>" + esc(human(arch_size)) + "</b></div>"
        "<div class=stat><small>Free space</small><b class=num title='of " + esc(total_txt) + "'>" + esc(free_txt) + "</b>"
        "<div class=mini><i class='" + bar_cls + "' style='width:" + str(used_pct) + "%'></i></div></div>"
        "</div>"
        + ("" if sevenz else "<p class=bad style='margin:12px 0 0'>7-Zip is missing from the app, so archives can't be made.</p>")
        + "</section>")

    # library
    rows = []
    for gid, g in games:
        arch = g.get("archives") or {}
        state = "error" if g.get("error") else ("done" if arch else "missing")
        tags = "".join("<span class=tag title='" + esc(a.get("file")) + "'><b>" + esc(LABEL.get(k, k)) + "</b> "
                       + esc(human(a.get("size"))) + "</span>" for k, a in arch.items())
        if not tags:
            tags = "<span class='tag none'>Not archived yet</span>"
        yr = g.get("year_override") or g.get("year") or ""
        rows.append(
            "<div class=game data-state=" + state + " data-t='" + esc((g.get("title") or "").lower()) + "'>"
            "<div style='min-width:0'><div class=t>" + esc(g.get("title")) + "</div>"
            + ("<div class=err>" + esc(g["error"]) + "</div>" if g.get("error") else "")
            + "<div class=tags>" + tags + "</div></div>"
            "<form method=post action=year class=yr><input type=hidden name=id value='" + esc(gid) + "'>"
            "<input type=text name=year value='" + esc(yr) + "' placeholder=Year inputmode=numeric maxlength=4 class=num>"
            "<button class='ghost sm'>Set</button></form>"
            "<form method=post action=sync><input type=hidden name=id value='" + esc(gid) + "'>"
            "<button class='ghost sm' title='Sync just this game'" + (" disabled" if probs else "") + ">" + ICONS["sync"] + "</button></form>"
            + ("<form method=post action=sync onsubmit=\"return confirm('Download this game again from GOG and rebuild its 7z files?')\">"
               "<input type=hidden name=id value='" + esc(gid) + "'><input type=hidden name=force value=1>"
               "<button class='ghost sm' title='Re-download this game and rebuild its 7z files'" + (" disabled" if probs else "") + ">"
               + ICONS["download"] + "</button></form>" if arch else "<span></span>")
            + "</div>")
    n_err = sum(1 for _, g in games if g.get("error"))
    n_miss = sum(1 for _, g in games if not g.get("error") and not g.get("archives"))
    out.append(
        "<section class=card><div class=head><span class=ico>" + ICONS["games"] + "</span>"
        "<div><h2>Library</h2><p class=sub>" + str(len(games)) + " games · Year comes from GOG's store page; "
        "fix it here and files are renamed instantly.</p></div>"
        + ("<div class=tools><input type=search id=q placeholder='Search games'>"
           "<div class=seg><button class=on data-f=all>All</button><button data-f=done>Archived</button>"
           "<button data-f=missing>Pending" + (" " + str(n_miss) if n_miss else "") + "</button>"
           "<button data-f=error>Errors" + (" " + str(n_err) if n_err else "") + "</button></div></div>" if rows else "")
        + "</div><div class=games>" + "".join(rows) + "</div>"
        + ("<p class=empty id=nores hidden>No games match.</p>" if rows else
           "<p class=empty>Your library shows up here after the first sync.</p>")
        + "</section>")

    # log
    out.append("<section class=card><details open><summary>Activity log</summary>"
               "<pre id=log style='margin-top:12px'></pre></details></section>")
    out.append("</div><div class=col>")

    # GOG account
    a_state = auth_status["state"]
    checked = ("checked " + datetime.fromtimestamp(auth_status["at"]).strftime("%I:%M %p").lstrip("0")) if auth_status["at"] else ""
    if signed_in() and a_state != "expired":
        row = {"ok": ("", "Signed in to GOG"), "unknown": ("", "Signed in to GOG (checking…)"),
               "unreachable": ("warn", "Couldn't reach GOG to check the sign-in. Will retry.")}.get(a_state, ("", "Signed in to GOG"))
        gog = ("<div class='status-row " + row[0] + "'><i class=dot></i>" + row[1] + "</div>"
               + ("<p class=sub style='margin:6px 2px 0'>Sign-in " + checked + "</p>" if checked else "")
               + "<form method=post action=gog-logout style='margin-top:12px'><button class='ghost sm'>Sign out of GOG</button></form>")
    else:
        gog = (("<div class='status-row bad' style='margin-bottom:10px'><i class=dot></i>Sign-in expired. Sign in again:</div>"
                if a_state == "expired" else "")
               + "<ol class=steps><li>Open the GOG sign-in and sign in.</li><li>You'll land on a mostly blank GOG page.</li>"
               "<li>Copy that page's full address and paste it below.</li></ol>"
               "<a class='btn primary block' href='" + esc(LOGIN_URL) + "' target=_blank rel=noopener>" + ICONS["link"] + "Open GOG sign-in</a>"
               "<form method=post action=gog-login><label class=field>Address of the blank GOG page"
               "<input type=text name=url placeholder='https://embed.gog.com/on_login_success?…code=…' required></label>"
               "<button class='ghost block'>Finish sign-in</button></form>")
    out.append("<section class=card><div class=head><span class=ico>" + ICONS["link"] + "</span>"
               "<div><h2>GOG account</h2><p class=sub>Lets the app download your games</p></div></div>" + gog + "</section>")

    # settings
    plat = "".join(toggle("p_" + k, s["platforms"].get(k), l, "No suffix" if not suf else "Adds “" + suf.strip() + "” after the year")
                   for k, l, suf in PLATFORMS)
    hours = "".join("<option value=%d%s>%s</option>" % (h, " selected" if int(s["schedule_hour"]) == h else "",
                    datetime(2000, 1, 1, h).strftime("%I:00 %p").lstrip("0")) for h in range(24))
    out.append(
        "<section class=card><div class=head><span class=ico>" + ICONS["gear"] + "</span>"
        "<div><h2>Settings</h2><p class=sub>What to download and when</p></div></div>"
        "<form method=post action=settings>"
        "<div class=group><b>Platforms</b>" + plat + "</div>"
        "<div class=group><b>Content</b>"
        + toggle("include_dlc", s["include_dlc"], "Include DLC", "Inside each game's 7z")
        + toggle("include_extras", s["include_extras"], "Extras", "Soundtracks, manuals… as a separate 7z")
        + toggle("keep_previous", s["keep_previous"], "Keep last old version", "One copy per game in _Previous")
        + "<label class=field>Language<input type=text name=language value='" + esc(s["language"]) + "'></label></div>"
        "<div class=group><b>Space and safety</b>"
        "<label class=field>Always leave free on the games folder<span class=inline>"
        "<input type=number min=0 max=100000 name=reserve_gb value='" + esc(s.get("reserve_gb", 20)) + "' class=num> GB</span></label>"
        + toggle("verify_archives", s.get("verify_archives", True), "Check each 7z", "Slower, catches damaged files") + "</div>"
        "<div class=group><b>Install notes</b>"
        + toggle("lookup_saves", s.get("lookup_saves", True), "Look up save locations",
                 "Asks PCGamingWiki using the game's GOG ID; off = notes link there instead") + "</div>"
        "<div class=group><b>Schedule</b>"
        + toggle("schedule_enabled", s["schedule_enabled"], "Sync automatically every day")
        + "<label class=field>Time<select name=schedule_hour>" + hours + "</select></label></div>"
        "<button class='primary block' style='margin-top:6px'>Save settings</button></form></section>")

    # tools
    missing_notes = sum(1 for _, g in games for a in (g.get("archives") or {}).values() if a.get("notes") != NOTES_VERSION)
    out.append(
        "<section class=card><div class=head><span class=ico>" + ICONS["doc"] + "</span>"
        "<div><h2>Install notes</h2><p class=sub>Every 7z includes “" + esc(NOTES_NAME) + "”</p></div></div>"
        + ("<p class=sub style='margin:0 0 12px'>" + str(missing_notes) + " existing 7z file" + ("s don't" if missing_notes != 1 else " doesn't")
           + " have it yet. Adding it doesn't download anything again.</p>"
           "<form method=post action=add-notes><button class='ghost block'" + (" disabled" if probs else "") + ">"
           + ICONS["doc"] + "Add notes to existing 7z files</button></form>"
           if missing_notes else "<p class=sub style='margin:0'>All your 7z files have it.</p>")
        + "</section>")

    # account
    out.append(
        "<section class=card><div class=head><span class=ico>" + ICONS["user"] + "</span>"
        "<div><h2>Account</h2><p class=sub>Signed in as <b>" + esc(user) + "</b></p></div></div>"
        "<details><summary>Change username or password</summary>"
        "<form method=post action=account style='margin-top:6px'>"
        "<label class=field>Username<input type=text name=username value='" + esc(user) + "' required autocomplete=username></label>"
        "<label class=field>Current password<input type=password name=current required autocomplete=current-password></label>"
        "<label class=field>New password<input type=password name=password minlength=8 required autocomplete=new-password></label>"
        "<label class=field>New password again<input type=password name=confirm minlength=8 required autocomplete=new-password></label>"
        "<button class='ghost block'>Save</button><p class=sub style='margin-top:8px'>Saving signs out every other device.</p>"
        "</form></details></section>")
    out.append("</div></div></div>")
    return page("".join(out))


def render_auth(mode, msg=""):
    err = "<div class=err>" + esc(msg) + "</div>" if msg else ""
    if mode == "setup":
        body = ("<h1>Welcome</h1><p class=sub>Create the account you'll use to sign in to this page.</p>" + err +
                "<form method=post action=setup>"
                "<label class=field>Username<input type=text name=username required autofocus autocomplete=username></label>"
                "<label class=field>Password<input type=password name=password minlength=8 required autocomplete=new-password></label>"
                "<label class=field>Password again<input type=password name=confirm minlength=8 required autocomplete=new-password></label>"
                "<button class='primary block' style='margin-top:6px'>Create account</button></form>"
                "<p class=foot>At least 8 characters. This page only appears once.</p>")
    else:
        body = ("<h1>Sign in</h1><p class=sub>GOG Automatic Downloader</p>" + err +
                "<form method=post action=login>"
                "<label class=field>Username<input type=text name=username required autofocus autocomplete=username></label>"
                "<label class=field>Password<input type=password name=password required autocomplete=current-password></label>"
                "<button class='primary block' style='margin-top:6px'>Sign in</button></form>")
    return page("<main class=auth><div class=card><div class=logo>" + LOGO + "</div>" + body
                + "<p class=foot>" + esc(VERSION.replace("-mk", " mk")) + "</p></div></main>", poll=False)


class Handler(BaseHTTPRequestHandler):
    server_version = "GOGAutomaticDownloader"

    def log_message(self, *a):
        pass

    def cookie_token(self):
        c = SimpleCookie()
        try:
            c.load(self.headers.get("Cookie", ""))
        except Exception:
            return ""
        return c[COOKIE_NAME].value if COOKIE_NAME in c else ""

    def signed_in_web(self):
        return session_valid(self.cookie_token())

    def client_ip(self):
        return self.client_address[0]

    def send(self, code, body, ctype="text/html; charset=utf-8", cookie=None):
        data = body.encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Frame-Options", "DENY")
        self.send_header("Referrer-Policy", "same-origin")
        if cookie is not None:
            self.send_header("Set-Cookie", cookie)
        self.end_headers()
        self.wfile.write(data)

    def redirect(self, to="./", cookie=None):
        self.send_response(303)
        self.send_header("Location", to)
        if cookie is not None:
            self.send_header("Set-Cookie", cookie)
        self.end_headers()

    def session_cookie(self, token):
        if not token:
            return COOKIE_NAME + "=; Path=/; Max-Age=0; HttpOnly; SameSite=Strict"
        return (COOKIE_NAME + "=" + token + "; Path=/; Max-Age=" + str(SESSION_DAYS * 86400)
                + "; HttpOnly; SameSite=Strict" + ("; Secure" if COOKIE_SECURE else ""))

    def do_GET(self):
        path = urllib.parse.urlparse(self.path).path
        if path == "/healthz":
            return self.send(200, "ok", "text/plain")
        if path == "/favicon.svg":
            return self.send(200, LOGO, "image/svg+xml")
        if not has_account():
            if path == "/setup":
                return self.send(200, render_auth("setup"))
            return self.send(401, "Not set up", "text/plain") if path.startswith("/api/") else self.redirect("setup")
        if path in ("/setup", "/login"):
            if self.signed_in_web():
                return self.redirect("./")
            if path == "/login":
                return self.send(200, render_auth("login"))
            return self.redirect("login")
        if not self.signed_in_web():
            return self.send(401, "Signed out", "text/plain") if path.startswith("/api/") else self.redirect("login")
        if path == "/api/status":
            body = dict(status, log=list(log_lines)[-150:], done_h=human(status["done"]), total_h=human(status["total"]))
            return self.send(200, json.dumps(body), "application/json")
        if path == "/":
            return self.send(200, render_home())
        self.send(404, "Not found", "text/plain")

    def do_POST(self):
        origin = self.headers.get("Origin") or self.headers.get("Referer") or ""
        if origin and urllib.parse.urlparse(origin).netloc != self.headers.get("Host"):
            return self.send(403, "Cross-site request refused", "text/plain")
        length = min(int(self.headers.get("Content-Length") or 0), 64 * 1024)
        form = {k: v[0] for k, v in urllib.parse.parse_qs(self.rfile.read(length).decode("utf-8", "replace"),
                                                          keep_blank_values=True).items()}
        path = urllib.parse.urlparse(self.path).path

        # Sign-in pages (no session needed)
        if path == "/setup":
            if has_account():
                return self.send(403, "Already set up", "text/plain")
            try:
                if not form.get("username", "").strip():
                    raise ValueError("Enter a username.")
                check_new_password(form.get("password", ""), form.get("confirm", ""))
            except ValueError as e:
                return self.send(200, render_auth("setup", str(e)))
            set_account(form["username"], form["password"])
            log("Web account created for %s" % form["username"].strip())
            return self.redirect("./", self.session_cookie(new_session()))
        if path == "/login":
            ip = self.client_ip()
            if too_many_failures(ip):
                return self.send(429, render_auth("login", "Too many wrong tries. Wait 15 minutes and try again."))
            if check_login(form.get("username", ""), form.get("password", "")):
                login_failures.pop(ip, None)
                return self.redirect("./", self.session_cookie(new_session()))
            login_failures.setdefault(ip, []).append(time.time())
            log("Failed web sign-in from %s" % ip)
            time.sleep(1)
            return self.send(200, render_auth("login", "Wrong username or password."))

        if not has_account():
            return self.redirect("setup")
        if not self.signed_in_web():
            return self.redirect("login")

        try:
            if path == "/logout":
                end_session(self.cookie_token())
                return self.redirect("login", self.session_cookie(""))
            elif path == "/account":
                if not check_login(get_auth().get("username", ""), form.get("current", "")):
                    raise ValueError("Current password is wrong.")
                if not form.get("username", "").strip():
                    raise ValueError("Enter a username.")
                check_new_password(form.get("password", ""), form.get("confirm", ""))
                set_account(form["username"], form["password"])
                log("Web account changed; other devices signed out")
                return self.redirect("./", self.session_cookie(new_session()))
            elif path == "/sync":
                start_sync(form.get("id"), form.get("force") == "1" and bool(form.get("id")))
            elif path == "/add-notes":
                threading.Thread(target=run_add_notes, daemon=True).start()
            elif path == "/stop":
                stop_flag.set()
                log("Stopping after the current chunk...")
            elif path == "/gog-login":
                login_with(form.get("url", ""))
            elif path == "/gog-logout":
                with file_lock:
                    if os.path.exists(TOKEN_FILE):
                        os.remove(TOKEN_FILE)
                set_auth("missing")
                log("Signed out of GOG")
            elif path == "/settings":
                s = get_settings()
                s["platforms"] = {k: ("p_" + k) in form for k, _, _ in PLATFORMS}
                for k in ("include_dlc", "include_extras", "keep_previous", "schedule_enabled", "verify_archives", "lookup_saves"):
                    s[k] = k in form
                s["language"] = form.get("language", "English").strip() or "English"
                s["schedule_hour"] = max(0, min(23, int(form.get("schedule_hour", 3))))
                s["reserve_gb"] = max(0, min(100000, int(form.get("reserve_gb") or 0)))
                save_json(SETTINGS_FILE, s)
                log("Settings saved")
            elif path == "/year":
                set_year_override(form.get("id"), form.get("year", ""))
            else:
                return self.send(404, "Not found", "text/plain")
        except Exception as e:
            log("Error: %s" % e)
            return self.send(200, render_home("<span class=bad>" + esc(e) + "</span>"))
        self.redirect()

def main():
    for d in (CONFIG_DIR, STAGING_DIR):
        os.makedirs(d, exist_ok=True)
    # Leftovers from an interrupted run are useless: downloads restart cleanly.
    try:
        clean_leftovers()
    except OSError as e:
        log("Couldn't clean leftovers: %s" % e)
    if RESET_LOGIN and os.path.exists(AUTH_FILE):
        if get_auth().get("reset_used") == RESET_LOGIN:
            log("GOGA_RESET_LOGIN was already used with this value; keeping the current account. "
                "You can remove it from the YAML.")
        else:
            with file_lock:
                a = get_auth()
                os.remove(AUTH_FILE)
                save_json(AUTH_FILE, {"reset_used": RESET_LOGIN}) if a else None
            log("GOGA_RESET_LOGIN: web account removed. Open the page to create a new one.")
    if os.environ.get("GOGA_PASSWORD"):
        log("Note: GOGA_PASSWORD is no longer used; the page now has its own sign-in. You can remove it from the YAML.")
    log("GOG Automatic Downloader %s listening on port %d" % (VERSION, PORT))
    if not has_account():
        log("First run: open the page to create your account")
    if not find_7z():
        log("WARNING: 7z not found; archives cannot be made")
    for pr in folder_problems():
        log("WARNING: " + pr + " Syncing is paused until this is fixed.")
    threading.Thread(target=scheduler, daemon=True).start()
    threading.Thread(target=auth_monitor, daemon=True).start()
    ThreadingHTTPServer(("0.0.0.0", PORT), Handler).serve_forever()


if __name__ == "__main__":
    main()
