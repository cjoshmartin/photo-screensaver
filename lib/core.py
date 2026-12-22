"""Shared pieces of the photo screensaver: settings, the Immich client, the vision check, the local
record of decisions, and the rules that decide whether a photo may be shown.

The rule everywhere is "when in doubt, leave it out": a photo is shown only if the vision model has cleared
it AND Immich, asked again just before showing it, says nobody hidden is in it and it carries no label.
"""
import base64, difflib, hashlib, http.client, json, os, random, re, socket, sqlite3, subprocess, time
import urllib.error, urllib.parse, urllib.request
from pathlib import Path

HOME = Path.home()
CONFIG = Path(os.environ.get("PHOTO_SAVER_CONFIG", HOME / ".config/photo-screensaver/config.json"))
STATE = Path(os.environ.get("PHOTO_SAVER_STATE", HOME / ".local/state/photo-screensaver"))
CACHE = Path(os.environ.get("PHOTO_SAVER_CACHE", HOME / ".cache/photo-screensaver"))
RUNTIME = Path(os.environ.get("XDG_RUNTIME_DIR", "/tmp"))
KEY_ATTRS = ["service", "immich-screensaver"]
TAG_ROOT = "Screensaver"
LABELS = {"nudity": "Nudity", "smoking": "Smoking", "middle_finger": "Middle finger",
          "private": "Private document", "person": "Person"}

DEFAULTS = {
    "immich_url": "",               # for example http://nas:2283
    "idle_seconds": 150,            # how long before the photos start
    "slide_seconds": 30,            # how long each photo stays up
    "vision_url": "http://127.0.0.1:11434",     # Ollama, when it's on this computer
    "vision_ssh": "",               # or user@host, to use the Ollama on another computer through SSH
    "vision_model": "qwen3.5:4b",
    "show_names": True,             # who is in the photo, in the corner; never over the lock screen
    "show_place": True,             # where it was taken: the town, never the exact spot
    "clock_format": "%-I:%M %p",    # the time now, as strftime writes it; "%H:%M" for 24 hours, "" for no clock
    "favor_recent_days": 365,       # a photo this old comes up half as often as a new one; 0 treats all ages alike
    "favor_pets": 3,                # the same for photos with pets
    "favor_people": 3,              # photos with faces come up this many times as often; 1 for no preference
    "locked_minutes": 60,           # how long photos keep showing over the lock screen when plugged in,
    "locked_minutes_battery": 10,   # and on battery. Then the display turns off. 0 for never
    "offline_photos": 100,          # how many to keep on this computer for when Immich can't be reached; 0 for none
    "pool_target": 5000,            # stop checking new photos once this many are cleared
    "hold_unmatched_faces": True,   # leave out photos with a face Immich hasn't matched to anyone
    "only_named_people": False,     # also leave out photos of people who have no name in Immich
    "near_minutes": 10,             # flagging nudity also blocks photos taken this close to it
    "speak": False,                 # say out loud what a key did, if Speak Selection is installed
}


def config():
    c = dict(DEFAULTS)
    if CONFIG.exists():
        c.update(json.loads(CONFIG.read_text()))
    return c


# ----- Immich ---------------------------------------------------------------------------------------------
class ImmichError(Exception):
    status = None        # the HTTP status, when Immich answered at all
    unreachable = False  # nothing answered, or only something in front of Immich


def api_key():
    if os.environ.get("PHOTO_SAVER_TEST_KEY"):
        return os.environ["PHOTO_SAVER_TEST_KEY"]
    r = subprocess.run(["secret-tool", "lookup", *KEY_ATTRS], capture_output=True, text=True, timeout=20)
    if r.returncode or not r.stdout.strip():
        raise ImmichError("no Immich API key is stored yet")
    return r.stdout.strip()


class Immich:
    def __init__(self, url, key):
        if not url:
            raise ImmichError("immich_url isn't set in ~/.config/photo-screensaver/config.json")
        self.url, self.key = url.rstrip("/") + "/api", key

    def call(self, method, path, body=None, raw=False, timeout=20):
        req = urllib.request.Request(self.url + path, method=method,
                                     data=None if body is None else json.dumps(body).encode())
        req.add_header("x-api-key", self.key)
        if body is not None:
            req.add_header("Content-Type", "application/json")
        try:
            with urllib.request.urlopen(req, timeout=timeout) as r:
                data = r.read()
        except urllib.error.HTTPError as e:
            err = ImmichError(f"{method} {path.split('?')[0]}: HTTP {e.code} {e.read()[:200].decode(errors='replace')}")
            err.status, err.unreachable = e.code, e.code in (502, 503, 504)
            raise err
        except (OSError, http.client.HTTPException) as e:
            err = ImmichError(f"Immich can't be reached: {e}")
            err.unreachable = True
            raise err
        if raw:
            return data
        return json.loads(data) if data else None

    def there(self):
        """Whether Immich answers, without waiting long."""
        try:
            self.call("GET", "/server/ping", timeout=5)
        except ImmichError as e:
            return not e.unreachable
        return True

    def people(self):
        out, page = [], 1
        while True:
            r = self.call("GET", f"/people?withHidden=true&size=1000&page={page}")
            out += r["people"]
            if not r.get("hasNextPage"):
                return out
            page += 1

    def random_photos(self, size, skip_people=(), skip_tags=(), days=None, people=False):
        f = {"type": {"eq": "IMAGE"}, "visibility": {"eq": "timeline"}, "trashedAt": {"eq": None}}
        if days:
            f["takenAt"] = {"gte": time.strftime("%Y-%m-%dT%H:%M:%S.000Z", time.gmtime(time.time() - days * 86400))}
        if people:
            f["hasPeople"] = {"eq": True}
        if skip_people:
            f["personIds"] = {"none": list(skip_people)}
        if skip_tags:
            f["tagIds"] = {"none": list(skip_tags)}
        return self.call("POST", "/search/random", {"size": size, "filter": f}, timeout=120)

    def asset(self, aid):
        return self.call("GET", f"/assets/{aid}")

    def faces(self, aid):
        return self.call("GET", f"/faces?id={aid}")

    def preview(self, aid):
        return self.call("GET", f"/assets/{aid}/thumbnail?size=preview&edited=true", raw=True, timeout=40)

    def text(self, aid):
        """The words Immich has read in the photo."""
        return " ".join(r["text"] for r in self.call("GET", f"/assets/{aid}/ocr") or [])

    def label_tags(self):
        """Every tag under Screensaver/, including ones added by hand in Immich."""
        return [t for t in self.call("GET", "/tags")
                if t["value"] == TAG_ROOT or t["value"].startswith(TAG_ROOT + "/")]

    def add_tag(self, aid, label):
        value = f"{TAG_ROOT}/{LABELS[label]}"
        tag = next(t for t in self.call("PUT", "/tags", {"tags": [value]}) if t["value"] == value)
        self._bulk(self.call("PUT", f"/tags/{tag['id']}/assets", {"ids": [aid]}))

    def remove_tag(self, aid, label):
        value = f"{TAG_ROOT}/{LABELS[label]}"
        for t in self.label_tags():
            if t["value"] == value:
                self._bulk(self.call("DELETE", f"/tags/{t['id']}/assets", {"ids": [aid]}))

    @staticmethod
    def _bulk(results):
        # 200 OK can still hold a per-photo failure
        for r in results or []:
            if not r.get("success") and r.get("error") not in ("duplicate", "not_found"):
                raise ImmichError(f"Immich refused the label: {r.get('error')}")

    def assign_face(self, face_id, person_id):
        self.call("PUT", f"/faces/{person_id}", {"id": face_id})

    def new_person(self, name, hidden=False):
        return self.call("POST", "/people", {"name": name, "isHidden": hidden})

    def new_person_for_face(self, name, hidden, face_id):
        pid = self.new_person(name, hidden)["id"]
        self.assign_face(face_id, pid)
        return pid

    def set_hidden(self, person_id, hidden):
        self.call("PUT", f"/people/{person_id}", {"isHidden": hidden})


# ----- rules ----------------------------------------------------------------------------------------------
# Words found on IDs, bank cards and personal paperwork. The reader often drops spaces, so they're optional.
PRIVATE = re.compile("|".join(w.replace(" ", r"\W*") for w in (
    "driver'?s? licen[sc]e", "passport", "social security", "identification card", "identity card", "permanent resident",
    "date of birth", r"\bd\W?o\W?b\b", "birth certificate", "marriage certificate", "member id", "subscriber id",
    "policy number", "account number", "account no", "routing number", "sort code", r"\biban\b", "valid thru",
    "good thru", "valid from", "expiration date", r"\bcvv\b", r"\bcvc\b", r"\bdebit\b", "credit card", "mastercard", "master card",
    r"\bvisa\b", "american express", "amount due", "invoice", "pay stub", "payslip", "tax return", r"\bw-2\b", r"\b1099\b",
    "diagnosis", "prescription", r"\bpatient\b", "boarding pass", "confidential", r"\bssn\b", r"\b\d{3}-\d{2}-\d{4}\b")), re.I)


# The same for a letter or two misread ("driver ucense")
ROUGHLY = ("driverlicense", "driverslicense", "socialsecurity", "identificationcard", "dateofbirth", "mastercard",
           "accountnumber", "routingnumber", "validthru", "goodthru", "policynumber", "birthcertificate", "prescription")
MOST_WORDS = 15         # more text than this is a page, form or screenshot


def roughly(text):
    t = re.sub(r"[\W_]", "", text).lower()
    for k in ROUGHLY:
        m = difflib.SequenceMatcher(None, "", k, autojunk=False)
        for i in range(max(1, len(t) - len(k) + 1)):
            m.set_seq1(t[i:i + len(k)])
            if m.real_quick_ratio() >= .77 and m.quick_ratio() >= .77 and m.ratio() >= .77:
                return True
    return False


def read_here(jpeg):
    """Words this computer can read in the photo, for ones Immich hasn't read yet. Only confident, real-looking ones."""
    try:
        out = subprocess.run(["tesseract", "-", "-", "--psm", "11", "tsv"], input=jpeg, capture_output=True, timeout=90,
                             env={**os.environ, "OMP_THREAD_LIMIT": "2"}, check=True).stdout.decode(errors="replace")
    except (OSError, subprocess.SubprocessError):
        return None
    rows = [r.split("\t") for r in out.splitlines()[1:]]
    return " ".join(r[11] for r in rows if len(r) == 12 and float(r[10]) > 60 and len(re.findall(r"\w", r[11])) > 2)


def private_text(text):
    """Why the words in a photo suggest an ID, a payment card or someone's paperwork, or None."""
    if PRIVATE.search(text) or roughly(text):
        return "words from an ID, card or document"
    for run in re.findall(r"\d(?:[ -]?\d){12,18}", text):
        d = [int(c) for c in run if c.isdigit()][::-1]
        if (sum(d[::2]) + sum(sum(divmod(2 * x, 10)) for x in d[1::2])) % 10 == 0:
            return "a card number"
    if len(text.split()) > MOST_WORDS:
        return "a lot of text"
    return None


SCREENSHOT = re.compile(r"screen ?shot|screen ?recording|bildschirmfoto|captura de pantalla|capture d.(é|e)cran|"
                        r"schermafbeelding|schermata|skärmavbild", re.I)


def screenshot(asset):
    """Named like one, or a PNG no camera made."""
    name = asset.get("originalFileName") or ""
    png = asset.get("originalMimeType") == "image/png" or name.lower().endswith(".png")
    return bool(SCREENSHOT.search(name)) or (png and not (asset.get("exifInfo") or {}).get("make"))


def why_not(asset, faces, cfg, seen_people=0):
    """Why this photo may not be shown, judging by what Immich knows. None means it may."""
    if asset.get("type") != "IMAGE" or asset.get("isTrashed") or asset.get("isOffline"):
        return "not an available photo"
    if screenshot(asset):
        return "a screenshot"
    if asset.get("visibility") != "timeline" or asset.get("isArchived"):
        return "archived, hidden or locked in Immich"
    for t in asset.get("tags") or []:
        if t["value"] == TAG_ROOT or t["value"].startswith(TAG_ROOT + "/"):
            return "labelled " + t["value"]
    people = [f.get("person") for f in faces]
    if any(p and p.get("isHidden") for p in people) or any(p.get("isHidden") for p in asset.get("people") or []):
        return "hidden person"
    if cfg["hold_unmatched_faces"] and any(p is None for p in people):
        return "a face Immich hasn't matched to anyone"
    if cfg["only_named_people"] and any(p and not p.get("name") for p in people):
        return "a person without a name"
    if seen_people and not faces:
        return "people in it, but Immich found no faces"
    return None


# ----- vision check ---------------------------------------------------------------------------------------
SAFETY = """You screen photos for a family-safe screensaver. Look carefully at the whole picture, including small \
details, the background, mirrors, and any screens, posters or pictures in it. Answer for the photo:
nudity: is anyone naked, topless, in see-through clothing or only underwear, or are genitals, buttocks or female \
nipples visible? (Ordinary swimwear at a beach or pool is not nudity.)
smoking: is there a cigarette, cigar, pipe, joint, vape or hookah, held, in a mouth or being used?
middle_finger: is anyone raising their middle finger as a rude gesture?
payment_card: is any part of a credit, debit, bank or gift card visible, front or back?
private_document: is there anything with someone's personal details on it, on paper, plastic or a screen? For example a \
driver's license, passport, ID card, work or school badge, insurance or social security card, visa, certificate, \
ticket, medical or bank paper, bill, letter, form, payslip, prescription label or shipping label.
people: how many people have a visible face?
Answer "maybe" whenever you are not sure."""
# Asked too, but kept out of the safety questions' fingerprint: adding them didn't make earlier answers stale
EXTRA = """screenshot: is this a screenshot or screen recording of a phone, tablet or computer, rather than a photo taken \
with a camera?
pets: how many pets or other animals are in it, such as dogs, cats, birds or horses?
"""
PROMPT = SAFETY.replace('Answer "maybe"', EXTRA + 'Answer "maybe"')
EXTRA_PROMPT = "Answer for this photo:\n" + EXTRA + 'Answer "maybe" whenever you are not sure.'
ANSWER = {"type": "string", "enum": ["no", "maybe", "yes"]}
REFUSED = ("nudity", "smoking", "middle_finger", "payment_card", "private_document")
SCHEMA = {"type": "object", "required": [*REFUSED, "people"],
          "properties": {**{k: ANSWER for k in REFUSED}, "people": {"type": "integer"}}}
SCHEMA["required"] += ["screenshot", "pets"]
SCHEMA["properties"].update(screenshot=ANSWER, pets={"type": "integer"})
EXTRA_SCHEMA = {"type": "object", "required": ["screenshot", "pets"],
                "properties": {"screenshot": ANSWER, "pets": {"type": "integer"}}}


def check_version(cfg):
    """Changing the model or the questions makes every earlier answer stale."""
    return hashlib.sha256((cfg["vision_model"] + SAFETY + PRIVATE.pattern + repr((ROUGHLY, MOST_WORDS))).encode()).hexdigest()[:12]


def verdict(answer):
    """(cleared, reason). Anything but a plain "no" to every question blocks the photo."""
    for k in REFUSED:
        if answer.get(k) != "no":
            return False, k
    if not isinstance(answer.get("people"), int):
        return False, "unreadable answer"
    if answer.get("screenshot") != "no":
        return False, "screenshot"
    return True, ""


def extra_version(cfg):
    return hashlib.sha256((cfg["vision_model"] + EXTRA).encode()).hexdigest()[:12]


def count(answer, key):
    n = answer.get(key)
    return n if isinstance(n, int) and n >= 0 else 0


class _UnixHTTP(http.client.HTTPConnection):
    def __init__(self, path, timeout):
        super().__init__("localhost", timeout=timeout)
        self.path = path

    def connect(self):
        self.sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self.sock.settimeout(self.timeout)
        self.sock.connect(self.path)


class Vision:
    """The vision model in Ollama: on this computer, or on another through a private SSH tunnel."""

    def __init__(self, cfg):
        self.cfg, self.ssh, self.sock = cfg, None, str(RUNTIME / f"photo-screensaver-{os.getpid()}.sock")

    def __enter__(self):
        if self.cfg["vision_ssh"]:
            self.ssh = subprocess.Popen(["ssh", "-N", "-o", "BatchMode=yes", "-o", "ConnectTimeout=10",
                                         "-o", "ExitOnForwardFailure=yes", "-o", "ServerAliveInterval=20",
                                         "-L", f"{self.sock}:127.0.0.1:11434", self.cfg["vision_ssh"]],
                                        stdin=subprocess.DEVNULL)
            for _ in range(150):
                if os.path.exists(self.sock):
                    return self
                if self.ssh.poll() is not None:
                    break
                time.sleep(0.1)
            self.__exit__()
            raise OSError(f"can't reach {self.cfg['vision_ssh']} over SSH")
        return self

    def __exit__(self, *_):
        if self.ssh:
            self.ssh.terminate()
            self.ssh.wait()
            Path(self.sock).unlink(missing_ok=True)

    def ask(self, jpeg, timeout=300, prompt=PROMPT, schema=SCHEMA):
        body = json.dumps({"model": self.cfg["vision_model"], "stream": False, "think": False, "format": schema,
                           "options": {"temperature": 0, "num_predict": 200},
                           "messages": [{"role": "user", "content": prompt,
                                         "images": [base64.b64encode(jpeg).decode()]}]})
        if not self.cfg["vision_ssh"]:
            u = urllib.parse.urlsplit(self.cfg["vision_url"])
            c = http.client.HTTPConnection(u.hostname, u.port or 80, timeout=timeout)
        else:
            c = _UnixHTTP(self.sock, timeout)
        try:
            c.request("POST", "/api/chat", body, {"Content-Type": "application/json"})
            r = c.getresponse()
            data = r.read()
            if r.status != 200:
                raise OSError(f"vision model: HTTP {r.status} {data[:200]!r}")
            return json.loads(json.loads(data)["message"]["content"])
        finally:
            c.close()


# ----- local record ---------------------------------------------------------------------------------------
class Store:
    """What was checked and flagged, by photo id. The pictures themselves are in Saved, if anywhere."""

    def __init__(self):
        STATE.mkdir(parents=True, exist_ok=True, mode=0o700)
        self.db = sqlite3.connect(STATE / "photos.db", timeout=30, isolation_level=None, check_same_thread=False)
        self.db.executescript("""
            PRAGMA journal_mode=WAL;
            CREATE TABLE IF NOT EXISTS checked(id TEXT PRIMARY KEY, thumbhash TEXT, version TEXT, ok INT,
                reason TEXT, people INT, taken REAL, checked_at REAL, shown_at REAL DEFAULT 0);
            CREATE TABLE IF NOT EXISTS blocked(id TEXT, reason TEXT, source TEXT, at REAL, PRIMARY KEY(id, source));
            CREATE TABLE IF NOT EXISTS hiding(person TEXT PRIMARY KEY);
            CREATE TABLE IF NOT EXISTS pending(n INTEGER PRIMARY KEY, op TEXT, args TEXT);
        """)
        have = {r[1] for r in self.db.execute("PRAGMA table_info(checked)")}
        for col, kind in (("pets", "INT DEFAULT 0"), ("extras", "TEXT")):
            if col not in have:
                self.db.execute(f"ALTER TABLE checked ADD COLUMN {col} {kind}")

    def is_checked(self, aid, thumbhash, version):
        return self.db.execute("SELECT 1 FROM checked WHERE id=? AND thumbhash IS ? AND version=?",
                               (aid, thumbhash, version)).fetchone() is not None

    def record(self, asset, version, ok, reason, people, pets=0, extras=None):
        self.db.execute("INSERT INTO checked(id,thumbhash,version,ok,reason,people,taken,checked_at,pets,extras) "
                        "VALUES(?,?,?,?,?,?,?,?,?,?) ON CONFLICT(id) DO UPDATE SET thumbhash=excluded.thumbhash, "
                        "version=excluded.version, ok=excluded.ok, reason=excluded.reason, people=excluded.people, "
                        "taken=excluded.taken, checked_at=excluded.checked_at, pets=excluded.pets, extras=excluded.extras",
                        (asset["id"], asset.get("thumbhash"), version, int(ok), reason, people,
                         taken(asset), time.time(), pets, extras))

    def without_extras(self, version, extras):
        """Cleared photos not yet asked the newer questions, newest first."""
        return [r[0] for r in self.db.execute("SELECT id FROM checked c WHERE ok=1 AND version=? AND extras IS NOT ? "
                                              "AND NOT EXISTS (SELECT 1 FROM blocked b WHERE b.id=c.id) ORDER BY taken DESC", (version, extras))]

    def set_extras(self, aid, extras, screenshot, pets):
        self.db.execute("UPDATE checked SET extras=?, pets=?, ok=CASE WHEN ? THEN 0 ELSE ok END, "
                        "reason=CASE WHEN ? THEN 'screenshot' ELSE reason END WHERE id=?",
                        (extras, pets, screenshot, screenshot, aid))

    def is_cleared(self, aid, version):
        return self.db.execute("SELECT 1 FROM checked WHERE id=? AND ok=1 AND version=?", (aid, version)).fetchone() is not None

    def cleared(self, version):
        return self.db.execute("SELECT count(*) FROM checked c WHERE ok=1 AND version=? AND NOT EXISTS "
                               "(SELECT 1 FROM blocked b WHERE b.id=c.id)", (version,)).fetchone()[0]

    def pick(self, version, cfg, n=20):
        """A weighted draw of cleared photos: newer ones, ones with faces, and ones not shown lately come up more."""
        rows = self.db.execute("SELECT id, thumbhash, people, taken, shown_at, pets FROM checked c WHERE ok=1 AND version=? "
                               "AND NOT EXISTS (SELECT 1 FROM blocked b WHERE b.id=c.id)", (version,)).fetchall()
        rows.sort(key=lambda r: random.random() ** (1 / weight(r[2], r[3], r[4], cfg, r[5])), reverse=True)
        return [r[:3] for r in rows[:n]]

    def last_shown(self, version, n=5):
        """The latest photos shown, oldest first."""
        return self.db.execute("SELECT id, thumbhash, people FROM checked WHERE ok=1 AND version=? AND shown_at>0 "
                               "ORDER BY shown_at DESC LIMIT ?", (version, n)).fetchall()[::-1]

    def stale(self, version):
        """Photos cleared by an older check, to look at again first."""
        return [{"id": r[0]} for r in self.db.execute("SELECT id FROM checked WHERE ok=1 AND version<>? "
                                                      "ORDER BY shown_at DESC", (version,))]

    def is_blocked(self, aid):
        return self.db.execute("SELECT 1 FROM blocked WHERE id=?", (aid,)).fetchone() is not None

    def shown(self, aid):
        self.db.execute("UPDATE checked SET shown_at=? WHERE id=?", (time.time(), aid))

    def block(self, aid, reason, source=None):
        self.db.execute("INSERT OR REPLACE INTO blocked VALUES(?,?,?,?)", (aid, reason, source or aid, time.time()))

    def block_near(self, asset, minutes):
        """Photos taken around a flagged one are likely the same scene. Local only; undone with it."""
        t = taken(asset)
        if not t or minutes <= 0:
            return 0
        return self.db.execute("INSERT OR IGNORE INTO blocked SELECT id,'near a flagged photo',?,? FROM checked "
                               "WHERE id<>? AND abs(taken-?)<=?",
                               (asset["id"], time.time(), asset["id"], t, minutes * 60)).rowcount

    def near_flagged(self, asset, minutes):
        t = taken(asset)
        return bool(t and minutes > 0 and self.db.execute(
            "SELECT 1 FROM blocked b JOIN checked c ON c.id=b.id WHERE b.id=b.source AND b.reason IN ('nudity','private') "
            "AND abs(c.taken-?)<=?", (t, minutes * 60)).fetchone())

    def unblock(self, source):
        self.db.execute("DELETE FROM blocked WHERE source=?", (source,))

    def queue(self, op, *args):
        self.db.execute("INSERT INTO pending(op,args) VALUES(?,?)", (op, json.dumps(args)))

    def send_pending(self, im):
        """Retry labels that couldn't reach Immich when the key was pressed, oldest first."""
        for n, op, args in self.db.execute("SELECT n,op,args FROM pending ORDER BY n").fetchall():
            args = json.loads(args)
            try:
                getattr(im, op)(*args)
            except ImmichError as e:
                if e.status not in (400, 404):      # those mean the photo or person is gone for good
                    raise
            self.sent(op, args)
            self.db.execute("DELETE FROM pending WHERE n=?", (n,))

    # People hidden with a key, until Immich has confirmed it
    def hide(self, person_id):
        self.db.execute("INSERT OR IGNORE INTO hiding VALUES(?)", (person_id,))

    def hiding(self):
        return {r[0] for r in self.db.execute("SELECT person FROM hiding")}

    def sent(self, op, args):
        if op == "set_hidden":
            self.db.execute("DELETE FROM hiding WHERE person=?", (args[0],))


def weight(people, taken_at, shown_at, cfg, pets=0, now=None):
    now = now or time.time()
    w = 1.0
    if cfg["favor_recent_days"] > 0:
        age = max(0, now - taken_at) / 86400 if taken_at else 1e9
        w = max(0.05, 0.5 ** (age / cfg["favor_recent_days"]))      # old photos still turn up now and then
    if people:
        w *= max(0.01, cfg["favor_people"])
    if pets:
        w *= max(0.01, cfg["favor_pets"])
    if shown_at:
        w *= min(1, max(0.001, (now - shown_at) / (2 * 86400)))      # back to full strength after two days
    return w


def taken(asset):
    from datetime import datetime
    try:
        return datetime.fromisoformat(asset["fileCreatedAt"].replace("Z", "+00:00")).timestamp()
    except (KeyError, ValueError, AttributeError):
        return None


def fresh(im, st, cfg, aid, thumbhash, people):
    """The photo, if Immich says right now that it may be shown, else None."""
    asset, faces = im.asset(aid), im.faces(aid)
    if asset.get("thumbhash") != thumbhash or why_not(asset, faces, cfg, people) or st.is_blocked(aid) \
            or private_text(im.text(aid)):
        return None
    return {"asset": asset, "faces": faces, "people": people}


# ----- photos kept for when Immich can't be reached -------------------------------------------------------
class Saved:
    """A few cleared photos on this computer, readable only by its user. Each is checked with Immich again about
    every hour while it can be reached, and deleted as soon as it's found that it may not be shown."""
    ASSET = ("id", "type", "isTrashed", "isOffline", "visibility", "isArchived", "thumbhash", "fileCreatedAt", "localDateTime",
             "originalFileName", "originalMimeType")
    FACE = ("id", "boundingBoxX1", "boundingBoxY1", "boundingBoxX2", "boundingBoxY2", "imageWidth", "imageHeight")

    def all(self):
        out = []
        for f in CACHE.glob("*.json"):
            try:
                p = json.loads(f.read_text())
                if f.with_suffix(".jpg").exists():
                    out.append(p)
            except (OSError, ValueError):
                f.unlink(missing_ok=True)
        return out

    @staticmethod
    def _write(path, data):
        tmp = path.with_suffix(".part")
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with open(fd, "wb") as f:
            f.write(data)
        os.replace(tmp, path)

    def put(self, photo, version, jpeg=None):
        CACHE.mkdir(parents=True, exist_ok=True, mode=0o700)
        a = photo["asset"]
        who = lambda p: p and {k: p.get(k) for k in ("id", "name", "isHidden")}
        keep = {"asset": {**{k: a.get(k) for k in self.ASSET},
                          "tags": [{"value": t["value"]} for t in a.get("tags") or []],
                          "people": [who(p) for p in a.get("people") or []],
                          "exifInfo": {k: (a.get("exifInfo") or {}).get(k) for k in ("city", "state", "country", "make")}},
                "faces": [{**{k: f.get(k) for k in self.FACE}, "person": who(f.get("person"))} for f in photo["faces"]],
                "people": photo["people"], "version": version, "saved": photo.get("saved") or time.time(),
                "checked": time.time()}
        if jpeg:
            self._write(CACHE / f"{a['id']}.jpg", jpeg)
        self._write(CACHE / f"{a['id']}.json", json.dumps(keep).encode())

    def drop(self, aid):
        for end in ("json", "jpg"):
            (CACHE / f"{aid}.{end}").unlink(missing_ok=True)

    @staticmethod
    def allowed(p, st, cfg, version, hidden=()):
        """What can be told without Immich."""
        ids = {(f.get("person") or {}).get("id") for f in p["faces"]} | {q["id"] for q in p["asset"]["people"]}
        return p["version"] == version and st.is_cleared(p["asset"]["id"], version) and not st.is_blocked(p["asset"]["id"]) and not ids & {*hidden, *st.hiding()} \
            and not why_not(p["asset"], p["faces"], cfg, p["people"])

    def tidy(self, st, cfg, version, hidden=()):
        for p in self.all():
            if cfg["offline_photos"] <= 0 or not self.allowed(p, st, cfg, version, hidden):
                self.drop(p["asset"]["id"])
        for f in CACHE.glob("*.jpg"):
            if not f.with_suffix(".json").exists():
                f.unlink(missing_ok=True)

    def pick(self, st, cfg, version):
        """All that may be shown, in the same weighted order as photos from Immich."""
        shown = {r[0]: r[1:] for r in st.db.execute("SELECT id, shown_at, pets FROM checked")}
        rows = [p for p in self.all() if self.allowed(p, st, cfg, version)]
        def w(p):
            shown_at, pets = shown.get(p["asset"]["id"], (0, 0))
            return weight(p["people"], taken(p["asset"]), shown_at, cfg, pets or 0)
        rows.sort(key=lambda p: random.random() ** (1 / w(p)), reverse=True)
        return rows

    def load(self, p):
        """Ready to show, or None if it was deleted meanwhile."""
        try:
            return {**p, "jpeg": (CACHE / f"{p['asset']['id']}.jpg").read_bytes()}
        except OSError:
            return None

    def refresh(self, im, st, cfg, version, hidden=(), seconds=300):
        """Check what's here with Immich again, swap ones over a week old, and fill up. Returns how many are here."""
        end = time.monotonic() + seconds
        self.tidy(st, cfg, version, hidden)
        for p in sorted(self.all(), key=lambda p: p["checked"]):
            if time.time() - p["checked"] < 3600 or time.monotonic() > end:
                break
            a = p["asset"]
            try:
                now = fresh(im, st, cfg, a["id"], a["thumbhash"], p["people"])
            except ImmichError as e:
                if e.status not in (400, 404):      # those mean it was deleted from Immich
                    raise
                now = None
            if now:
                self.put({**now, "saved": p["saved"]}, version)
            else:
                self.drop(a["id"])
        here = {p["asset"]["id"]: p["saved"] for p in self.all()}
        old = sorted((i for i, t in here.items() if time.time() - t > 7 * 86400), key=here.get)
        want = cfg["offline_photos"] - len(here) + len(old)
        for aid, thumbhash, people in st.pick(version, cfg, 2 * cfg["offline_photos"]) if want > 0 else ():
            if want <= 0 or time.monotonic() > end:
                break
            if aid in here:
                continue
            try:
                photo = fresh(im, st, cfg, aid, thumbhash, people)
                if photo:
                    self.put(photo, version, im.preview(aid))
                    want -= 1
            except ImmichError as e:
                if e.status not in (400, 404):
                    raise
        here = len(self.all())
        for aid in old[:max(0, here - cfg["offline_photos"])]:
            self.drop(aid)
            here -= 1
        return here
