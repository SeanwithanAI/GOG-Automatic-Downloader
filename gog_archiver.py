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

VERSION = "2026-12-05-mk2"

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
    log("Signed in to GOG")


def get_token():
    with file_lock:
        t = load_json(TOKEN_FILE, {})
        if not t.get("refresh_token"):
            raise AuthError("Not signed in to GOG yet")
        if t.get("expires_at", 0) - 300 < time.time():
            t = token_request({"grant_type": "refresh_token", "refresh_token": t["refresh_token"]})
        return t["access_token"]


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
                        "size": f.get("size", ""), "subdir": subdir})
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


# ----------------------------------------------------------------- sync
def process_game(product, settings):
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

        if prev.get("sig") == sig and old_path and os.path.exists(old_path):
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
            status.update(file="Packing " + name)
            make_archive(work, final, settings["keep_previous"], settings.get("verify_archives", True))
            if old_path and os.path.exists(old_path) and os.path.abspath(old_path) != os.path.abspath(final):
                if settings["keep_previous"]:
                    move_to_previous(old_path)
                else:
                    os.remove(old_path)
            archives[key] = {"file": name, "sig": sig, "updated": datetime.now().strftime("%Y-%m-%d"),
                             "size": os.path.getsize(final)}
            update_game(gid, archives=archives)
            log("  Saved " + name)
        finally:
            shutil.rmtree(work, ignore_errors=True)
    shutil.rmtree(os.path.join(STAGING_DIR, gid), ignore_errors=True)


def run_sync(only=None):
    if not sync_lock.acquire(blocking=False):
        log("A sync is already running")
        return
    stop_flag.clear()
    try:
        probs = folder_problems()
        if probs:
            for pr in probs:
                log("NOT SYNCING: " + pr)
            return
        clean_leftovers()
        settings = get_settings()
        status.update(state="running", game="Reading your GOG library", file="", done=0, total=0)
        log("Sync started" + (" (one game)" if only else ""))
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
        for p in library:
            if stop_flag.is_set():
                log("Stopped by user")
                break
            log(p.get("title", str(p["id"])))
            try:
                process_game(p, settings)
            except InterruptedError:
                log("Stopped by user")
                break
            except AuthError:
                raise
            except DiskFullError as e:
                update_game(p["id"], error="Disk full; nothing was kept. It will be retried next sync.")
                log("  STOPPED: %s. Partial files were removed. Free up space, then sync again." % e)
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
    except AuthError as e:
        log("Sign-in problem: %s. Sign in again from the web page." % e)
    except Exception as e:
        log("Sync failed: %s" % e)
        traceback.print_exc()
    finally:
        try:
            clean_leftovers()
        except Exception:
            pass
        status.update(state="idle", game="", file="", done=0, total=0)
        sync_lock.release()


def start_sync(only=None):
    threading.Thread(target=run_sync, args=(only,), daemon=True).start()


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
:root{--bg:#14161a;--card:#1d2026;--line:#2c3038;--text:#e7e9ee;--dim:#9aa1ad;--acc:#a96cf0;--ok:#4cc38a;--bad:#ef6461}
*{box-sizing:border-box}[hidden]{display:none!important}input[type=checkbox]{accent-color:var(--acc);width:16px;height:16px}body{margin:0;background:var(--bg);color:var(--text);font:15px/1.5 system-ui,-apple-system,Segoe UI,Roboto,sans-serif}
header{padding:14px 20px;border-bottom:1px solid var(--line);display:flex;align-items:center;gap:12px;flex-wrap:wrap}header svg{width:34px;height:34px}
h1{font-size:20px;margin:0}header small{color:var(--dim)}
main{max-width:1000px;margin:0 auto;padding:16px;display:grid;gap:16px}
.card{background:var(--card);border:1px solid var(--line);border-radius:12px;padding:16px}
h2{font-size:16px;margin:0 0 10px}
button,.btn{background:var(--acc);color:#fff;border:0;border-radius:8px;padding:8px 14px;font:inherit;cursor:pointer;text-decoration:none;display:inline-block}
button.ghost{background:transparent;border:1px solid var(--line);color:var(--text)}
button.small{padding:4px 10px;font-size:13px}
input[type=text],input[type=number],input[type=password],select{background:#111318;color:var(--text);border:1px solid var(--line);border-radius:8px;padding:8px;font:inherit;width:100%}
label{display:flex;gap:8px;align-items:center;margin:6px 0}
.grid2{display:grid;grid-template-columns:repeat(auto-fit,minmax(220px,1fr));gap:12px}
.bar{height:8px;background:#111318;border-radius:6px;overflow:hidden;margin:8px 0}.bar i{display:block;height:100%;background:var(--acc);width:0}
.dim{color:var(--dim)}.ok{color:var(--ok)}.bad{color:var(--bad)}
table{width:100%;border-collapse:collapse}td,th{padding:8px 6px;border-bottom:1px solid var(--line);text-align:left;vertical-align:top}
th{color:var(--dim);font-weight:500;font-size:13px}
.chip{display:inline-block;background:#111318;border:1px solid var(--line);border-radius:999px;padding:1px 8px;margin:2px;font-size:12px}
pre{background:#0e1014;border-radius:8px;padding:10px;max-height:320px;overflow:auto;font-size:12px;white-space:pre-wrap;margin:0}
.auth{max-width:400px;width:100%;margin:6vh auto 0}.auth label{display:block}.auth input{margin-top:4px}
.row{display:flex;justify-content:space-between;align-items:center;gap:10px;flex-wrap:wrap}
details summary{cursor:pointer;color:var(--dim);margin:8px 0}
.problem{border-color:var(--bad)}.problem ul{margin:6px 0;padding-left:20px}
button[disabled]{opacity:.45;cursor:not-allowed}
label.numrow{display:block;margin:6px 0}input.num{width:80px!important;display:inline-block;margin:0 4px;padding:4px 6px}
.year{width:76px!important;padding:4px 6px!important}
form.inline{display:inline-flex;gap:6px;align-items:center;margin:0}
ol{padding-left:20px}
@media(max-width:640px){td.hide,th.hide{display:none}}
"""

JS = """
async function poll(){try{const r=await fetch('api/status');const s=await r.json();
document.getElementById('st').textContent=s.state==='running'?'Working':'Idle';
document.getElementById('game').textContent=s.game||'';
document.getElementById('file').textContent=s.file?(s.file+(s.total?'  '+s.done_h+' of '+s.total_h:'')):'';
document.getElementById('games').textContent=s.games_total?(s.games_done+' of '+s.games_total+' games'):'';
document.getElementById('pb').style.width=(s.total?Math.round(100*s.done/s.total):0)+'%';
document.getElementById('log').textContent=s.log.join('\\n');
document.getElementById('runbtn').hidden=s.state==='running';document.getElementById('stopbtn').hidden=s.state!=='running';
}catch(e){}}
setInterval(poll,2000);poll();
"""


def page(body, poll=True):
    return ("<!doctype html><html lang=en><head><meta charset=utf-8>"
            "<meta name=viewport content='width=device-width,initial-scale=1'>"
            "<title>GOG Automatic Downloader</title><link rel=icon href='favicon.svg'><style>" + CSS + "</style></head><body>"
            "<header>" + LOGO + "<h1>GOG Automatic Downloader</h1><small>" + VERSION.replace("-mk", " mk") + "</small></header><main>"
            + body + "</main>" + ("<script>" + JS + "</script>" if poll else "") + "</body></html>")


def esc(s):
    return html.escape(str(s if s is not None else ""))


def render_home(msg=""):
    s = get_settings()
    st = get_state()
    sevenz = find_7z()
    parts = []
    if msg:
        parts.append("<div class=card>" + msg + "</div>")

    probs = folder_problems()
    if probs:
        parts.append("<section class='card problem'><h2 class=bad>Syncing is paused</h2><ul>"
                     + "".join("<li>" + esc(p) + "</li>" for p in probs)
                     + "</ul><p class=dim>Fix it in Apps &gt; Installed &gt; gog-automatic-downloader &gt; Edit, "
                       "then Save. Nothing will be downloaded until this message is gone.</p></section>")

    # status
    def usage(path):
        try:
            du = shutil.disk_usage(path)
            return human(du.free) + " free of " + human(du.total)
        except OSError:
            return "<span class=bad>not found</span>"
    if same_disk(ARCHIVE_DIR, STAGING_DIR):
        space = "Games folder: " + usage(ARCHIVE_DIR) + " (staging shares it)"
    else:
        space = "Games folder: " + usage(ARCHIVE_DIR) + " &middot; Staging: " + usage(STAGING_DIR)
    parts.append(
        "<section class=card><h2>Status: <span id=st>Idle</span></h2>"
        "<div id=game></div><div id=file class=dim></div><div class=bar><i id=pb></i></div>"
        "<div id=games class=dim></div>"
        "<p class=dim>Last finished sync: " + esc(st.get("last_sync") or "never") + " &middot; " + space
        + (" &middot; <span class=bad>7z missing</span>" if not sevenz else "") + "</p>"
        "<form method=post action=sync class=inline><button id=runbtn" + (" disabled" if probs else "") + ">Sync now</button></form> "
        "<form method=post action=stop class=inline><button id=stopbtn class=ghost hidden>Stop</button></form>"
        "</section>")

    # account
    if signed_in():
        acct = ("<p class=ok>Signed in to GOG.</p><form method=post action=gog-logout>"
                "<button class='ghost small'>Sign out</button></form>")
    else:
        acct = ("<ol><li><a class=btn href='" + esc(LOGIN_URL) + "' target=_blank rel=noopener>Open GOG sign-in</a></li>"
                "<li>Sign in. You will land on a mostly blank GOG page.</li>"
                "<li>Copy that page's full address from the address bar and paste it here:</li></ol>"
                "<form method=post action=gog-login><input type=text name=url placeholder='https://embed.gog.com/on_login_success?origin=client&amp;code=...' required>"
                "<p><button>Finish sign-in</button></p></form>")
    parts.append("<section class=card><h2>GOG account</h2>" + acct + "</section>")

    # settings
    plat = "".join("<label><input type=checkbox name=p_" + k + (" checked" if s["platforms"].get(k) else "") + "> " + l
                   + (" (no suffix)" if not suf else " (adds \"" + suf.strip() + "\")") + "</label>"
                   for k, l, suf in PLATFORMS)

    def cb(name, text):
        return "<label><input type=checkbox name=" + name + (" checked" if s[name] else "") + "> " + text + "</label>"
    hours = "".join("<option value=%d%s>%s</option>" % (h, " selected" if int(s["schedule_hour"]) == h else "",
                    datetime(2000, 1, 1, h).strftime("%I:00 %p").lstrip("0")) for h in range(24))
    parts.append(
        "<section class=card><h2>Settings</h2><form method=post action=settings><div class=grid2>"
        "<div><b>Platforms</b>" + plat + "</div>"
        "<div><b>Content</b>" + cb("include_dlc", "Include DLC (inside each game's 7z)")
        + cb("include_extras", "Extras as a separate \"Extras\" 7z") + cb("keep_previous", "Keep the last old 7z when a game updates (in _Previous, one per game)")
        + "<label>Language <input type=text name=language value='" + esc(s["language"]) + "'></label></div>"
        "<div><b>Space and safety</b>"
        "<label class=numrow>Always leave <input class=num type=number min=0 max=100000 name=reserve_gb value='"
        + esc(s.get("reserve_gb", 20)) + "'> GB free on the games folder</label>"
        + cb("verify_archives", "Check each 7z after packing (slower, catches damaged files)") + "</div>"
        "<div><b>Schedule</b>" + cb("schedule_enabled", "Sync automatically every day")
        + "<label>At <select name=schedule_hour>" + hours + "</select></label></div>"
        "</div><p><button>Save settings</button></p></form></section>")

    # library
    games = sorted(st["games"].items(), key=lambda kv: (kv[1].get("title") or "").lower())
    rows = []
    for gid, g in games:
        chips = "".join("<span class=chip title='" + esc(a.get("file")) + "'>" + esc(LABEL.get(k, k)) + " &middot; "
                        + esc(human(a.get("size"))) + "</span>" for k, a in (g.get("archives") or {}).items())
        err = "<div class=bad>" + esc(g["error"]) + "</div>" if g.get("error") else ""
        yr = g.get("year_override") or g.get("year") or ""
        rows.append(
            "<tr><td>" + esc(g.get("title")) + err + "</td>"
            "<td><form method=post action=year class=inline><input type=hidden name=id value='" + esc(gid) + "'>"
            "<input class=year type=text name=year value='" + esc(yr) + "' placeholder=year>"
            "<button class='ghost small'>Set</button></form></td>"
            "<td class=hide>" + (chips or "<span class=dim>not archived yet</span>") + "</td>"
            "<td><form method=post action=sync class=inline><input type=hidden name=id value='" + esc(gid) + "'>"
            "<button class='ghost small'>Sync</button></form></td></tr>")
    parts.append(
        "<section class=card><h2>Library (" + str(len(games)) + ")</h2>"
        "<p class=dim>The year comes from GOG's store page. GOG sometimes lists a re-release year, "
        "so you can correct it here; existing 7z files are renamed right away.</p>"
        + ("<table><tr><th>Game</th><th>Year</th><th class=hide>Archives</th><th></th></tr>" + "".join(rows) + "</table>"
           if rows else "<p class=dim>Run a sync to load your library.</p>") + "</section>")

    parts.append("<section class=card><h2>Log</h2><pre id=log></pre></section>")

    # web page account
    parts.append(
        "<section class=card><div class=row><h2 style='margin:0'>Account</h2>"
        "<form method=post action=logout class=inline><button class='ghost small'>Sign out</button></form></div>"
        "<p class=dim>Signed in as <b>" + esc(get_auth().get("username")) + "</b>.</p>"
        "<details><summary>Change username or password</summary>"
        "<form method=post action=account class=grid2>"
        "<label>Username<input type=text name=username value='" + esc(get_auth().get("username")) + "' required autocomplete=username></label>"
        "<label>Current password<input type=password name=current required autocomplete=current-password></label>"
        "<label>New password<input type=password name=password minlength=8 required autocomplete=new-password></label>"
        "<label>New password again<input type=password name=confirm minlength=8 required autocomplete=new-password></label>"
        "<p><button>Save</button></p></form>"
        "<p class=dim>Saving signs out every other device.</p></details></section>")
    return page("".join(parts))


def render_auth(mode, msg=""):
    err = "<p class=bad>" + esc(msg) + "</p>" if msg else ""
    if mode == "setup":
        body = ("<section class='card auth'><h2>Welcome</h2>"
                "<p class=dim>Create the account you'll use to sign in to this page. "
                "This only appears once, the first time it's opened.</p>" + err +
                "<form method=post action=setup>"
                "<label>Username<input type=text name=username required autofocus autocomplete=username></label>"
                "<label>Password<input type=password name=password minlength=8 required autocomplete=new-password></label>"
                "<label>Password again<input type=password name=confirm minlength=8 required autocomplete=new-password></label>"
                "<p><button>Create account</button></p></form>"
                "<p class=dim>At least 8 characters. Forgot it later? See Troubleshooting in the README.</p></section>")
    else:
        body = ("<section class='card auth'><h2>Sign in</h2>" + err +
                "<form method=post action=login>"
                "<label>Username<input type=text name=username required autofocus autocomplete=username></label>"
                "<label>Password<input type=password name=password required autocomplete=current-password></label>"
                "<p><button>Sign in</button></p></form></section>")
    return page(body, poll=False)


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
                start_sync(form.get("id"))
            elif path == "/stop":
                stop_flag.set()
                log("Stopping after the current chunk...")
            elif path == "/gog-login":
                login_with(form.get("url", ""))
            elif path == "/gog-logout":
                with file_lock:
                    if os.path.exists(TOKEN_FILE):
                        os.remove(TOKEN_FILE)
                log("Signed out of GOG")
            elif path == "/settings":
                s = get_settings()
                s["platforms"] = {k: ("p_" + k) in form for k, _, _ in PLATFORMS}
                for k in ("include_dlc", "include_extras", "keep_previous", "schedule_enabled", "verify_archives"):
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
    ThreadingHTTPServer(("0.0.0.0", PORT), Handler).serve_forever()


if __name__ == "__main__":
    main()
