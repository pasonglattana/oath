#!/usr/bin/env python3
"""
Oath House — content backend.

A single-file, dependency-free server (Python standard library only):
  • Serves the static website (index.html, assets, /admin)
  • SQLite database for editable content (events, experiences, stories)
  • JSON API:  GET /api/content        → published content for the public site
               POST /api/login         → start an admin session
               GET/POST/PUT/DELETE /api/admin/<collection>[/id]  (auth required)
  • Password-protected admin dashboard at /admin

Run it:   python3 server/app.py
Then open http://localhost:8080  (site)  and  http://localhost:8080/admin

First run creates server/oath.db (seeded with the current site content) and
server/config.json (holds the admin password hash + a session secret).
Default admin password: oathhouse  — change it from the admin Settings panel.
"""
import os, io, re, json, sqlite3, hashlib, hmac, base64, secrets, time, mimetypes, threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from http.cookies import SimpleCookie
from urllib.parse import urlparse, parse_qs, unquote

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)                       # project root (static site)
# Where persistent data lives (database, admin config, uploaded media).
# In production point DATA_DIR at a mounted disk so it survives restarts/deploys.
DATA_DIR = os.environ.get("DATA_DIR", HERE)
DB   = os.path.join(DATA_DIR, "oath.db")
CONFIG = os.path.join(DATA_DIR, "config.json")
PORT = int(os.environ.get("PORT", "8080"))         # hosts (Render/Railway) set $PORT
HOST = os.environ.get("HOST", "0.0.0.0")           # 0.0.0.0 so the host can route to it
DEFAULT_PASSWORD = os.environ.get("ADMIN_PASSWORD", "oathhouse")
SESSION_HOURS = 12

mimetypes.add_type("image/webp", ".webp")
mimetypes.add_type("text/javascript", ".js")
mimetypes.add_type("application/json", ".json")

# ── collections: which DB columns are editable per content type ──────────────
COLLECTIONS = {
    "events":      ["featured","date","day","month","room","title","description","time","image","published","sort"],
    "experiences": ["key","label","where_txt","party_type","slots","full","classes","published","sort"],
    "stories":     ["featured","category","date","title","excerpt","body","image","gallery","link","published","sort"],
    "media":       ["key","label","image","caption","sort"],
    "music":       ["title","artist","src","active","sort"],
    "reservations":["status"],   # admin only flips status; rows are created via /api/reserve
    "instructors": ["name","role","bio","image","specialties","published","sort"],
    "hours":       ["label","value","closed","published","sort"],
    "subscribers": [],   # admin can view/remove; rows created via /api/subscribe
}
BOOL_FIELDS = {"featured", "published", "active", "closed"}
UPLOAD_DIR = os.path.join(DATA_DIR, "uploads")
ALLOWED_IMG = {".jpg", ".jpeg", ".png", ".webp", ".gif", ".avif", ".svg"}
ALLOWED_AUDIO = {".mp3", ".m4a", ".aac", ".wav", ".ogg", ".oga", ".flac"}
ALLOWED_UPLOAD = ALLOWED_IMG | ALLOWED_AUDIO
JSON_FIELDS = {"slots","full","classes","gallery"}   # stored as JSON text in SQLite

# ── image optimisation ───────────────────────────────────────────────────────
# Uploaded photos can be 5–12 MB straight off a phone or camera. With Pillow
# installed we (a) shrink new uploads on the way in and (b) serve every uploaded
# photo as a cached, right-sized WebP (/uploads/x.jpg?w=640). Without Pillow the
# originals are served untouched, so the site still works.
try:
    from PIL import Image, ImageOps
    Image.MAX_IMAGE_PIXELS = 90_000_000
except Exception:                      # Pillow missing → no optimisation
    Image = None
OPT_WIDTHS    = (320, 640, 960, 1600)  # the only widths we generate (bounds the cache)
OPT_DIR       = os.path.join(UPLOAD_DIR, ".opt")
OPT_MIN_BYTES = 120 * 1024             # smaller files aren't worth converting
OPT_TYPES     = {".jpg", ".jpeg", ".png", ".webp"}
_opt_lock     = threading.Lock()       # one conversion at a time keeps memory flat

def _open_rgb(src, max_w):
    """Open an image, honour phone rotation, normalise the colour mode."""
    im = Image.open(src)
    try: im.draft(None, (max_w * 2, max_w * 2))   # JPEG: decode at reduced size (fast, low memory)
    except Exception: pass
    im = ImageOps.exif_transpose(im)
    if im.mode not in ("RGB", "RGBA"):
        im = im.convert("RGBA" if (im.mode in ("P", "LA", "PA") or "transparency" in im.info) else "RGB")
    return im

def optimised_variant(src, want):
    """Path to a cached WebP of `src` no wider than the allowed width covering
    `want` px — or None when it can't / needn't be made (serve the original)."""
    if Image is None or os.path.splitext(src)[1].lower() not in OPT_TYPES:
        return None
    w = next((x for x in OPT_WIDTHS if x >= want), OPT_WIDTHS[-1])
    out = os.path.join(OPT_DIR, f"{os.path.basename(src)}.{w}.webp")
    try:
        def ready():   # an empty file marks "tried, not smaller than the original"
            return os.path.isfile(out) and os.path.getmtime(out) >= os.path.getmtime(src)
        if not ready():
            with _opt_lock:
                if not ready():
                    os.makedirs(OPT_DIR, exist_ok=True)
                    tmp = out + ".tmp"
                    im = _open_rgb(src, w)
                    if im.width > w:
                        im.thumbnail((w, w * 20), Image.LANCZOS)
                    im.save(tmp, "WEBP", quality=80, method=4)
                    im.close()
                    if os.path.getsize(tmp) >= os.path.getsize(src):
                        os.remove(tmp); open(out, "wb").close()
                    else:
                        os.replace(tmp, out)
        return out if os.path.getsize(out) > 0 else None
    except Exception as e:
        print("  (image optimise skipped:", os.path.basename(src), e, ")")
        return None

def shrink_upload(blob, ext):
    """Re-encode a freshly uploaded photo as a sensible WebP (≤2400px) so the
    disk doesn't fill with 10 MB originals. Returns (bytes, extension)."""
    if Image is None or ext not in OPT_TYPES or len(blob) < 400 * 1024:
        return blob, ext
    try:
        im = _open_rgb(io.BytesIO(blob), 2400)
        if im.width > 2400:
            im.thumbnail((2400, 2400 * 20), Image.LANCZOS)
        buf = io.BytesIO(); im.save(buf, "WEBP", quality=86, method=4); im.close()
        return (buf.getvalue(), ".webp") if buf.tell() < len(blob) else (blob, ext)
    except Exception as e:
        print("  (upload kept as-is:", e, ")")
        return blob, ext

def warm_image_cache(names=None):
    """Build the WebP variants in the background so no visitor waits for them."""
    if Image is None: return
    def run():
        try:
            for name in (names or sorted(os.listdir(UPLOAD_DIR))):
                src = os.path.join(UPLOAD_DIR, name)
                if os.path.isfile(src) and os.path.getsize(src) > OPT_MIN_BYTES:
                    for w in OPT_WIDTHS: optimised_variant(src, w)
        except Exception as e:
            print("  (image warm-up stopped:", e, ")")
    threading.Thread(target=run, daemon=True).start()

# ── database ─────────────────────────────────────────────────────────────────
def db():
    c = sqlite3.connect(DB)
    c.row_factory = sqlite3.Row
    c.execute("PRAGMA journal_mode=WAL")
    return c

def init_db():
    c = db()
    c.executescript("""
    CREATE TABLE IF NOT EXISTS events (
      id INTEGER PRIMARY KEY AUTOINCREMENT,
      featured INTEGER DEFAULT 0, date TEXT, day TEXT, month TEXT, room TEXT,
      title TEXT, description TEXT, time TEXT, image TEXT, published INTEGER DEFAULT 1, sort INTEGER DEFAULT 0
    );
    CREATE TABLE IF NOT EXISTS experiences (
      id INTEGER PRIMARY KEY AUTOINCREMENT,
      key TEXT, label TEXT, where_txt TEXT, party_type TEXT,
      slots TEXT, full TEXT, classes TEXT, published INTEGER DEFAULT 1, sort INTEGER DEFAULT 0
    );
    CREATE TABLE IF NOT EXISTS stories (
      id INTEGER PRIMARY KEY AUTOINCREMENT,
      featured INTEGER DEFAULT 0, category TEXT, date TEXT, title TEXT,
      excerpt TEXT, body TEXT, image TEXT, gallery TEXT, link TEXT, published INTEGER DEFAULT 1, sort INTEGER DEFAULT 0
    );
    CREATE TABLE IF NOT EXISTS media (
      id INTEGER PRIMARY KEY AUTOINCREMENT,
      key TEXT UNIQUE, label TEXT, image TEXT, caption TEXT, sort INTEGER DEFAULT 0
    );
    CREATE TABLE IF NOT EXISTS music (
      id INTEGER PRIMARY KEY AUTOINCREMENT,
      title TEXT, artist TEXT, src TEXT, active INTEGER DEFAULT 0, sort INTEGER DEFAULT 0
    );
    CREATE TABLE IF NOT EXISTS reservations (
      id INTEGER PRIMARY KEY AUTOINCREMENT,
      exp TEXT, exp_label TEXT, date TEXT, time TEXT, party TEXT,
      name TEXT, email TEXT, phone TEXT, notes TEXT,
      status TEXT DEFAULT 'new', created TEXT, sort INTEGER DEFAULT 0
    );
    CREATE TABLE IF NOT EXISTS instructors (
      id INTEGER PRIMARY KEY AUTOINCREMENT,
      name TEXT, role TEXT, bio TEXT, image TEXT, specialties TEXT,
      published INTEGER DEFAULT 1, sort INTEGER DEFAULT 0
    );
    CREATE TABLE IF NOT EXISTS subscribers (
      id INTEGER PRIMARY KEY AUTOINCREMENT,
      email TEXT UNIQUE, created TEXT, sort INTEGER DEFAULT 0
    );
    CREATE TABLE IF NOT EXISTS hours (
      id INTEGER PRIMARY KEY AUTOINCREMENT,
      label TEXT, value TEXT, closed INTEGER DEFAULT 0,
      published INTEGER DEFAULT 1, sort INTEGER DEFAULT 0
    );
    """)
    # migrations for databases created before a column existed
    try: c.execute("ALTER TABLE stories ADD COLUMN body TEXT")
    except Exception: pass
    try: c.execute("ALTER TABLE media ADD COLUMN caption TEXT")
    except Exception: pass
    try: c.execute("ALTER TABLE events ADD COLUMN image TEXT")
    except Exception: pass
    try: c.execute("ALTER TABLE stories ADD COLUMN gallery TEXT")
    except Exception: pass
    try: c.execute("ALTER TABLE reservations ADD COLUMN mailed TEXT")
    except Exception: pass
    # backfill the on-photo captions for the known slots when still empty
    for k, v in {"garden_gather":"The gathering room","garden_hands":"Warmth & texture",
                 "garden_table":"The long table","garden_light":"Morning light",
                 "studio_tool":"The studio tools","hero":""}.items():
        c.execute("UPDATE media SET caption=? WHERE key=? AND (caption IS NULL OR caption='')", (v, k))
    c.commit()
    # seed only when empty, so the site looks identical until the team edits
    if c.execute("SELECT COUNT(*) n FROM events").fetchone()["n"] == 0:
        seed(c)
    if c.execute("SELECT COUNT(*) n FROM media").fetchone()["n"] == 0:
        seed_media(c)
    if c.execute("SELECT COUNT(*) n FROM instructors").fetchone()["n"] == 0:
        seed_instructors(c)
    if c.execute("SELECT COUNT(*) n FROM hours").fetchone()["n"] == 0:
        seed_hours(c)
    # ensure newer photo slots exist even on databases seeded before they existed
    for key, label, image, caption, sort in [
        ("studio_2", "Oath Studio — photo 1", "photos/garden/garden-light.webp", "Natural light", 6),
        ("studio_3", "Oath Studio — photo 2", "photos/studio/studio-tool.webp",  "The practice",  7),
        ("studio_4", "Oath Studio — photo 3", "photos/garden/garden-hands.webp", "Stillness",     8),
        ("hifi_hero",      "Hi-Fi — hero background photo", "", "", 8),
        ("hifi_turntable", "Hi-Fi — turntable photo", "", "Our Turntable", 9),
        ("hifi_amp",       "Hi-Fi — amplifier photo", "", "Our Amplifier", 10),
        ("hifi_speakers",  "Hi-Fi — speakers photo",  "", "Our Speakers",  11),
    ]:
        c.execute("INSERT OR IGNORE INTO media (key,label,image,caption,sort) VALUES (?,?,?,?,?)",
                  (key, label, image, caption, sort))
    c.commit()
    c.close()

def seed_hours(c):
    # the opening hours shown in the site footer — editable from the admin
    rows = [
        ("Every day",          "08:00 – Midnight", 0, 1, 0),
        ("Open 7 days a week", "",                 0, 1, 1),
    ]
    c.executemany("INSERT INTO hours (label,value,closed,published,sort) VALUES (?,?,?,?,?)", rows)
    c.commit()

def seed_instructors(c):
    rows = [
        ("Noi Souvannavong", "Breath & Stillness",
         "Noi guides the house's breathwork and sound sessions. Trained between Vientiane and Chiang Mai, she works with the breath as a way back into the body — slow, deliberate, unforced.\n\n"
         "Her mornings open the studio: a guided breath as the first light crosses the floor, and a closing sound bath that lets the week dissolve.",
         "photos/studio/studio-tool.webp", "Breathwork, Sound healing, Meditation", 1, 0),
        ("Maly Phongsavanh", "Slow Flow Yoga",
         "Maly teaches an unhurried vinyasa — long holds, deep breath, the body finding its own pace. Strength through softness, never strain.\n\n"
         "She believes a practice should leave you steadier than it found you, and builds each class around that single idea.",
         "photos/garden/garden-light.webp", "Vinyasa, Mobility, Alignment", 1, 1),
        ("Khampha Inthavong", "Movement & Mobility",
         "Khampha leads the evening movement and mobility sessions — functional, grounded work to release the desk and the day. For bodies that sit too long.\n\n"
         "His sessions are practical and warm: real movement for real people, with room to laugh.",
         "photos/garden/garden-hands.webp", "Mobility, Strength, Recovery", 1, 2),
    ]
    c.executemany("INSERT INTO instructors (name,role,bio,image,specialties,published,sort) VALUES (?,?,?,?,?,?,?)", rows)
    c.commit()

def seed_media(c):
    # named photo "slots" on the site, pointed at the current images. Editing a
    # slot's image swaps that photo everywhere it appears on the site.
    media = [
        ("hero",          "Landing — hero background",   "photos/landing-hero-1600.webp", "", 0),
        ("garden_gather", "Oath Garden — gathering room","photos/garden/garden-gather.webp", "The gathering room", 1),
        ("garden_hands",  "Oath Garden — warmth & texture","photos/garden/garden-hands.webp", "Warmth & texture", 2),
        ("garden_table",  "Oath Garden — the long table","photos/garden/garden-table.webp", "The long table", 3),
        ("garden_light",  "Oath Garden — morning light", "photos/garden/garden-light.webp", "Morning light", 4),
        ("studio_tool",   "Oath Studio — the studio",    "photos/studio/studio-tool.webp", "The studio tools", 5),
    ]
    c.executemany("INSERT INTO media (key,label,image,caption,sort) VALUES (?,?,?,?,?)", media)
    c.commit()

def seed(c):
    events = [
        (1,"2026-06-21","21","Jun","Both rooms","Solstice — A Night of Gathering",
         "Once a year the whole house opens at once — fire and a long table in the garden, breath in the studio. A single evening where food, sound and movement become one ritual.",
         "Sundown — Late","photos/garden/garden-table.webp",1,0),
        (0,"2026-06-19","19","Jun","Oath Garden","Natural Wine & Long Table",
         "A shared harvest dinner. Low-intervention wine, fire-cooked vegetables, bread torn by hand.","18:30 — 22:00","photos/garden/garden-gather.webp",1,2),
        (0,"2026-06-28","28","Jun","Oath Studio","Breathwork & Sound Bath",
         "A morning of guided breath and resonant tone. Linen, concrete, and the body returning to stillness.","07:30 — 09:00","photos/studio/studio-tool.webp",1,3),
        (0,"2026-07-05","05","Jul","The House","Makers in Residence — Clay",
         "A week-long open studio with a guest ceramicist. Throw, fire, gather. Closing exhibition Sunday.","All week","photos/garden/garden-hands.webp",1,4),
    ]
    c.executemany("INSERT INTO events (featured,date,day,month,room,title,description,time,image,published,sort) VALUES (?,?,?,?,?,?,?,?,?,?,?)", events)
    experiences = [
        ("table","Table · Oath Garden","Oath Garden","guests",
         json.dumps(["08:00","09:30","11:00","12:30","14:00","18:00","19:30","21:00"]), json.dumps(["12:30"]), json.dumps(None),1,0),
        ("class","Class · Oath Studio","Oath Studio","class",
         json.dumps(None), json.dumps([]), json.dumps([
            {"name":"Sunrise Breathwork","slots":["07:30"]},
            {"name":"Slow Flow Yoga","slots":["09:00"]},
            {"name":"Movement & Mobility","slots":["18:00"]},
            {"name":"Sound Bath & Stillness","slots":["19:30"]},
            {"name":"Restorative & Recovery","slots":["17:00"]},
         ]),1,2),
    ]
    c.executemany("INSERT INTO experiences (key,label,where_txt,party_type,slots,full,classes,published,sort) VALUES (?,?,?,?,?,?,?,?,?)", experiences)
    stories = [
        (1,"Culture","June 2026","The slow return — why we built a House of Rituals",
         "In a city that never stops, we made a place that does. A note on gathering, sound and stillness — and the year that brought Oath House to the heart of Vientiane.",
         "Vientiane is changing quickly. New towers, new traffic, new speed. Somewhere in that rush we felt a quieter need — for a place that remembers how to slow down, how to gather, how to listen.\n\n"
         "Oath House began as a habit long before it became a building. A long table on trestles. A borrowed turntable. A morning of breath on a bare floor. For nine years it had no address — it lived in courtyards and borrowed kitchens, on cassette reels and in a thousand sketches.\n\n"
         "What we built is not a restaurant, or a kitchen, or a studio, though it is all of those things. It is a house of rituals: food shared slowly, movement that returns the body to itself. Two rooms under one roof, each a different way of arriving.\n\n"
         "We named it Oath because that is what it is — a promise to keep things real. The grain of the wood. The weight of a cup. The conversation between strangers who leave as friends. Come empty. Stay late. Let the room hold you.",
         "photos/garden/garden-light.webp","#",1,0),
        (0,"Food","April 2026","On natural wine & the ritual of the long table",
         "A shared harvest, low-intervention wine, and bread torn by hand.",
         "The long table is the oldest ritual we have. Strangers seated shoulder to shoulder, plates passed, glasses filled by whoever sits nearest the bottle.\n\n"
         "We pour natural wine — low-intervention, alive, a little unpredictable — because it tastes like the place it came from. Fire-cooked vegetables, bread torn by hand, conversation that outlasts the meal.\n\n"
         "Come hungry. Leave as kin.",
         "photos/garden/garden-table.webp","#",1,2),
        (0,"Wellness","March 2026","Breath, concrete & light — a morning inside Oath Studio",
         "Concrete and linen, natural light moving slowly across a bare floor.",
         "The studio is where the house exhales. A bare floor, soft shadow, the smell of linen. A room built for the body to return to itself — through breath, through movement, through stillness.\n\n"
         "Mornings begin with guided breath as the first light crosses the floor. No mirrors, no rush. Just the slow work of arriving.\n\n"
         "Come empty. Leave grounded.",
         "photos/garden/garden-hands.webp","#",1,3),
    ]
    c.executemany("INSERT INTO stories (featured,category,date,title,excerpt,body,image,link,published,sort) VALUES (?,?,?,?,?,?,?,?,?,?)", stories)
    c.commit()

def row_to_obj(row):
    o = dict(row)
    for f in JSON_FIELDS:
        if f in o and o[f] is not None:
            try: o[f] = json.loads(o[f])
            except Exception: pass
    return o

# ── config / auth ────────────────────────────────────────────────────────────
def load_config():
    if not os.path.exists(CONFIG):
        salt = secrets.token_hex(16)
        cfg = {
            "salt": salt,
            "password_hash": hash_pw(DEFAULT_PASSWORD, salt),
            "secret": secrets.token_hex(32),
        }
        env_pw = os.environ.get("ADMIN_PASSWORD")
        if env_pw:
            cfg["pw_env_sig"] = cfg["password_hash"]   # remember which env value we applied
        save_config(cfg)
        print(f"  ↳ created {CONFIG}  (default admin password: {DEFAULT_PASSWORD})")
    with open(CONFIG) as f:
        cfg = json.load(f)
    # Let ADMIN_PASSWORD reset the admin password from Render's dashboard: when the
    # env value CHANGES, re-apply it. A password changed from the admin panel still
    # persists across deploys (the env value is unchanged, so we don't touch it).
    env_pw = os.environ.get("ADMIN_PASSWORD")
    if env_pw:
        sig = hash_pw(env_pw, cfg["salt"])
        if cfg.get("pw_env_sig") != sig:
            cfg["password_hash"] = sig
            cfg["pw_env_sig"] = sig
            save_config(cfg)
            print("  ↳ admin password reset from the ADMIN_PASSWORD environment variable")
    return cfg

def save_config(cfg):
    with open(CONFIG, "w") as f:
        json.dump(cfg, f, indent=2)
    try: os.chmod(CONFIG, 0o600)       # holds the password hash and mail password
    except OSError: pass

def hash_pw(password, salt):
    return hashlib.pbkdf2_hmac("sha256", password.encode(), bytes.fromhex(salt), 200000).hex()

# ── booking emails ───────────────────────────────────────────────────────────
def smtp_settings():
    """Mail settings: Render env vars win, otherwise what was saved in
    admin → Settings → Booking emails (config.json)."""
    saved = (CFG or {}).get("smtp") or {}
    def pick(env, key, default=""): return os.environ.get(env) or saved.get(key) or default
    user = pick("SMTP_USER", "user")
    return {"host": pick("SMTP_HOST", "host"), "port": int(pick("SMTP_PORT", "port", 587)),
            "user": user, "pass": pick("SMTP_PASS", "pass"), "notify": pick("SMTP_NOTIFY", "notify", user)}

def one_line(v, limit=120):
    """Guest-typed text, made safe for a subject line or a single row."""
    return " ".join(str(v or "").split())[:limit]

def build_mail(smtp, to, subject, body, reply_to=None):
    from email.message import EmailMessage
    from email.utils import formataddr, formatdate, make_msgid
    m = EmailMessage()
    m["Subject"], m["From"], m["To"] = subject, formataddr(("Oath House", smtp["user"])), to
    m["Date"], m["Message-ID"] = formatdate(), make_msgid(domain=smtp["user"].split("@")[-1])
    if reply_to: m["Reply-To"] = reply_to
    m.set_content(body)
    return m

def _mail_connect(smtp, port):
    """Open one encrypted, logged-out connection to the mail server on `port`."""
    import smtplib, ssl, socket
    ctx = ssl.create_default_context()
    try:                                   # some hosts ship Python without root certificates
        import certifi; ctx.load_verify_locations(certifi.where())
    except Exception: pass
    class V4First(smtplib.SMTP):
        """Try IPv4 before IPv6: many hosts have no outbound IPv6 at all."""
        def _get_socket(self, host, port, timeout):
            err = None
            found = socket.getaddrinfo(host, port, 0, socket.SOCK_STREAM)
            for fam, kind, proto, _, addr in sorted(found, key=lambda f: f[0] != socket.AF_INET)[:3]:
                sock = socket.socket(fam, kind, proto)
                try: sock.settimeout(8); sock.connect(addr); sock.settimeout(timeout); return sock
                except OSError as e: err = e; sock.close()
            raise err or OSError("no address found")
    class V4FirstSSL(smtplib.SMTP_SSL, V4First): pass
    me = smtp["user"].split("@")[-1] or None      # skip a slow lookup of our own hostname
    def hello(s):
        code, msg = s.ehlo()
        if code != 250: raise smtplib.SMTPResponseException(code, msg)
    s = (V4FirstSSL(smtp["host"], port, local_hostname=me, timeout=15, context=ctx) if port == 465
         else V4First(smtp["host"], port, local_hostname=me, timeout=15))
    try:
        hello(s)
        if port == 465: return s
        if s.has_extn("starttls"): s.starttls(context=ctx); hello(s)
        elif smtp["host"] not in ("localhost", "127.0.0.1"):
            raise RuntimeError("The mail server doesn't offer an encrypted connection")
        return s
    except Exception: s.close(); raise

def _mail_login(s, smtp):
    """Sign in with one method only. smtplib's own login() answers a refusal by trying
    the next method; Google hangs up on that, which hides the real "wrong password"."""
    import smtplib
    s.user, s.password = smtp["user"], smtp["pass"]
    offered = s.esmtp_features.get("auth", "").upper().split()
    if "PLAIN" in offered: s.auth("PLAIN", s.auth_plain)
    elif "LOGIN" in offered: s.auth("LOGIN", s.auth_login)
    else: raise smtplib.SMTPNotSupportedError("The mail server offers no sign-in method we support")

class MailUnavailable(Exception):
    """Every attempt failed before anything was sent; `args[0]` lists what happened."""

def send_mails(smtp, mails):
    """Send over one encrypted connection. Returns a list of errors (None = sent),
    so one bad address can't stop the others. Until we're signed in, nothing has been
    sent, so a dropped line is safely retried on both ports; a refused sign-in is not
    retried (repeating it could lock the mailbox)."""
    import smtplib
    s, trail, t0 = None, [], time.time()
    ports = [x for x in (smtp["port"], {587: 465, 465: 587}.get(smtp["port"])) if x]
    for port in ports * 2:
        if trail and time.time() - t0 > 35: break
        step, s = "connecting", None
        try:
            s = _mail_connect(smtp, port); step = "signing in"
            if smtp["pass"]: _mail_login(s, smtp)
            smtp["port"] = port; break
        except smtplib.SMTPAuthenticationError: s.close(); raise
        except Exception as e:
            if s: s.close()
            s = None; trail.append((port, step, e))
            print(f"  (mail server {smtp['host']}:{port}, {step}: {type(e).__name__}: {e})")
            if len(trail) >= len(ports): time.sleep(1.5)
    if s is None: raise MailUnavailable(trail)
    with s:
        out = []
        for m in mails:
            try: s.send_message(m); out.append(None)
            except smtplib.SMTPServerDisconnected: raise
            except Exception as e: out.append(e)
        return out

def mail_error(e):
    """Turn a mail failure into something the team can act on. (Every smtplib error
    is also an OSError, so the specific cases have to come first.)"""
    import smtplib, socket, ssl
    if isinstance(e, MailUnavailable):
        seen = []                          # one line per distinct problem, e.g. "587 signing in: …"
        for port, step, err in e.args[0]:
            t = f"{port} {step}: {mail_error(err)}"
            if t not in seen: seen.append(t)
        return f"Could not sign in to the mail server after {len(e.args[0])} tries. " + " | ".join(seen)[:500]
    if isinstance(e, smtplib.SMTPServerDisconnected): return "it hung up without giving a reason"
    if isinstance(e, smtplib.SMTPAuthenticationError):
        txt = e.smtp_error.decode("utf-8", "replace") if isinstance(e.smtp_error, bytes) else str(e.smtp_error)
        why = ("The App Password must be created while signed in as exactly the “Send from” address. If that "
               "address is an alias or a group, use the main account's address instead.")
        if e.smtp_code == 534: why = "It wants an App Password (16 letters), not the normal password."
        return f"Google refused this address and App Password. {why} ({e.smtp_code} {one_line(txt, 70)})"
    if isinstance(e, smtplib.SMTPRecipientsRefused): return "The mail server refused that recipient address."
    if isinstance(e, smtplib.SMTPResponseException):
        txt = e.smtp_error.decode("utf-8", "replace") if isinstance(e.smtp_error, bytes) else e.smtp_error
        return f"The mail server said: {e.smtp_code} {one_line(txt, 180)}"
    if isinstance(e, ssl.SSLError): return "Secure connection to the mail server failed: " + one_line(e, 120)
    if isinstance(e, socket.gaierror): return "The mail server's address could not be found."
    if isinstance(e, (TimeoutError, socket.timeout)) or (isinstance(e, OSError) and e.errno in (101, 110, 111, 113, 60, 61, 65)):
        return ("The website's host is blocking outgoing email (" + one_line(e, 60) + "). On Render, the Free "
                "plan blocks it: check the service is on a paid instance type.")
    return (type(e).__name__ + ": " + one_line(e, 140)).rstrip(": ")

# The booking form is public, so cap guest confirmations: it must not become a
# way to make the house email strangers. Bookings themselves are never capped.
_guest_sent, _guest_lock = [], threading.Lock()
def may_email_guest(addr):
    now, addr = time.time(), addr.lower()
    with _guest_lock:
        _guest_sent[:] = [(t, a) for t, a in _guest_sent if now - t < 3600]
        if len(_guest_sent) >= 60 or sum(a == addr for _, a in _guest_sent) >= 3: return False
        _guest_sent.append((now, addr)); return True

def notify_reservation(rid, d):
    """Email the house an alert and the guest a confirmation, then note the result
    on the booking so the team can see it in admin → Bookings."""
    smtp = smtp_settings()
    if not smtp["host"] or not smtp["user"]:
        status = "Not sent — booking emails aren't set up (Settings)"
    else:
        try:
            name, what = one_line(d.get("name"), 60), one_line(d.get("exp_label"), 80)
            when = " · ".join(x for x in (one_line(d.get("date"), 20), one_line(d.get("time"), 20)) if x)
            party, guest = one_line(d.get("party"), 60), one_line(d.get("email"))
            house_body = (f"New reservation request (#{rid})\n\n"
                f"Guest:       {name}\nExperience:  {what}\nWhen:        {when}\nParty:       {party}\n"
                f"Email:       {guest}\nPhone:       {one_line(d.get('phone'), 40)}\n"
                f"Note:        {str(d.get('notes') or '').strip()[:1500]}\n\n"
                f"Reply to this email to write to the guest.\n"
                f"Manage it in the admin: https://oathhouse.co/admin\n")
            ok_addr = re.fullmatch(r"[^@\s<>,;\"]+@[^@\s<>,;\"]+\.[^@\s<>,;\"]+", guest)
            hello = "guest" if re.search(r"://|www\.", name) else name
            guest_body = (f"Dear {hello},\n\n"
                f"Thank you for your reservation request at Oath House. We have received it and "
                f"will write to you shortly to confirm.\n\n"
                f"    {what}\n    {when}\n    {party}\n\n"
                f"If anything changes, simply reply to this email or call +856 20 9519 0500.\n\n"
                f"Warmly,\nOath House\nBan Wat Chan, Chanthabouly, Vientiane\nhttps://oathhouse.co\n")
            mails = [build_mail(smtp, smtp["notify"], f"New reservation: {name}, {when}", house_body, guest if ok_addr else None)]
            send_guest = bool(ok_addr) and may_email_guest(guest)
            if send_guest:
                mails.append(build_mail(smtp, guest, "Your reservation request at Oath House", guest_body, smtp["notify"]))
            res = send_mails(smtp, mails)
            team = "Team: sent" if res[0] is None else "Team: failed (" + mail_error(res[0]) + ")"
            if not send_guest: g = "Guest: not sent" + ("" if ok_addr else " (invalid address)")
            else: g = "Guest: sent" if res[1] is None else "Guest: failed (" + mail_error(res[1]) + ")"
            status = team + " · " + g
        except Exception as e:
            status = "Not sent — " + mail_error(e)
    if "sent —" in status or "failed" in status: print("  (booking email:", status, ")")
    c = db()
    try: c.execute("UPDATE reservations SET mailed=? WHERE id=?", (status, rid)); c.commit()
    finally: c.close()

def make_token(secret):
    exp = int(time.time()) + SESSION_HOURS*3600
    payload = base64.urlsafe_b64encode(json.dumps({"exp": exp}).encode()).decode()
    sig = hmac.new(secret.encode(), payload.encode(), hashlib.sha256).hexdigest()
    return f"{payload}.{sig}"

def verify_token(token, secret):
    try:
        payload, sig = token.split(".")
        good = hmac.new(secret.encode(), payload.encode(), hashlib.sha256).hexdigest()
        if not hmac.compare_digest(sig, good): return False
        data = json.loads(base64.urlsafe_b64decode(payload.encode()))
        return data.get("exp", 0) > time.time()
    except Exception:
        return False

# ── HTTP handler ─────────────────────────────────────────────────────────────
class Handler(BaseHTTPRequestHandler):
    server_version = "OathHouse/1.0"

    def log_message(self, *a):  # quieter logs
        pass

    # -- helpers --
    def send_json(self, obj, status=200, set_cookie=None):
        body = json.dumps(obj).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        if set_cookie:
            self.send_header("Set-Cookie", set_cookie)
        self.end_headers()
        self.wfile.write(body)

    def read_json(self):
        n = int(self.headers.get("Content-Length") or 0)
        if not n: return {}
        try: return json.loads(self.rfile.read(n) or b"{}")
        except Exception: return {}

    def authed(self):
        cookie = SimpleCookie(self.headers.get("Cookie", ""))
        tok = cookie["oath_session"].value if "oath_session" in cookie else ""
        return bool(tok) and verify_token(tok, CFG["secret"])

    # -- routing --
    def do_GET(self):
        path = urlparse(self.path).path
        if path == "/api/content":      return self.api_content()
        if path == "/api/instructors":  return self.api_instructors()
        if path.startswith("/api/story/"): return self.api_story(path)
        if path == "/api/session":      return self.send_json({"authed": self.authed()})
        if path == "/api/admin/email": return self.api_email_get()
        if path.startswith("/api/admin/"): return self.api_admin("GET", path)
        return self.serve_static(path)

    def do_POST(self):
        path = urlparse(self.path).path
        if path == "/api/login":  return self.api_login()
        if path == "/api/logout": return self.api_logout()
        if path == "/api/reserve": return self.api_reserve()
        if path == "/api/subscribe": return self.api_subscribe()
        if path == "/api/admin/password": return self.api_password()
        if path == "/api/admin/upload": return self.api_upload()
        if path == "/api/admin/email": return self.api_email_save()
        if path.startswith("/api/admin/"): return self.api_admin("POST", path)
        self.send_json({"error":"not found"}, 404)

    def do_PUT(self):
        path = urlparse(self.path).path
        if path.startswith("/api/admin/"): return self.api_admin("PUT", path)
        self.send_json({"error":"not found"}, 404)

    def do_DELETE(self):
        path = urlparse(self.path).path
        if path.startswith("/api/admin/"): return self.api_admin("DELETE", path)
        self.send_json({"error":"not found"}, 404)

    # -- auth endpoints --
    def api_login(self):
        data = self.read_json()
        if hash_pw(data.get("password",""), CFG["salt"]) == CFG["password_hash"]:
            tok = make_token(CFG["secret"])
            ck = f"oath_session={tok}; HttpOnly; Path=/; Max-Age={SESSION_HOURS*3600}; SameSite=Lax"
            return self.send_json({"ok": True}, set_cookie=ck)
        return self.send_json({"ok": False, "error":"Wrong password"}, 401)

    def api_logout(self):
        ck = "oath_session=; HttpOnly; Path=/; Max-Age=0; SameSite=Lax"
        return self.send_json({"ok": True}, set_cookie=ck)

    def api_password(self):
        if not self.authed(): return self.send_json({"error":"unauthorised"}, 401)
        data = self.read_json()
        if hash_pw(data.get("current",""), CFG["salt"]) != CFG["password_hash"]:
            return self.send_json({"ok": False, "error":"Current password is wrong"}, 400)
        newpw = data.get("new","")
        if len(newpw) < 6:
            return self.send_json({"ok": False, "error":"New password must be at least 6 characters"}, 400)
        CFG["password_hash"] = hash_pw(newpw, CFG["salt"])
        save_config(CFG)
        return self.send_json({"ok": True})

    # -- booking email settings (the password is never sent back to the browser) --
    def api_email_get(self):
        if not self.authed(): return self.send_json({"error":"unauthorised"}, 401)
        m = smtp_settings()
        return self.send_json({"on": bool(m["host"] and m["user"]), "user": m["user"], "notify": m["notify"],
                               "has_pass": bool(m["pass"]), "from_render": bool(os.environ.get("SMTP_HOST"))})

    def api_email_save(self):
        """Try the settings with a real test email first; keep them only if it works."""
        if not self.authed(): return self.send_json({"error":"unauthorised"}, 401)
        if os.environ.get("SMTP_HOST"):
            return self.send_json({"error":"Email is set by Render environment variables. Change it there."}, 400)
        d = self.read_json()
        if d.get("off"):
            CFG.pop("smtp", None); save_config(CFG)
            return self.send_json({"ok": True})
        old = CFG.get("smtp") or {}
        user, notify = one_line(d.get("user")), one_line(d.get("notify"), 400)
        pw = re.sub(r"\s", "", d.get("pass") or "")             # Google shows App Passwords with spaces
        if not pw and user == old.get("user"): pw = old.get("pass", "")
        if "@" not in user or not pw:
            return self.send_json({"error":"Enter the sending address and its App Password"}, 400)
        smtp = {"host": one_line(d.get("host")) or "smtp.gmail.com", "port": int(d.get("port") or 587),
                "user": user, "pass": pw, "notify": notify or user}
        try:
            err = send_mails(smtp, [build_mail(smtp, smtp["notify"], "Oath House booking emails are on",
                "This is a test from your website admin.\n\nFrom now on this address gets an alert for every new "
                "reservation, and the guest gets a confirmation.\n")])[0]
            if err: raise err
        except Exception as e:
            return self.send_json({"error": mail_error(e)}, 400)
        CFG["smtp"] = smtp; save_config(CFG)
        return self.send_json({"ok": True, "notify": smtp["notify"]})

    # -- public reservation request --
    def api_reserve(self):
        d = self.read_json()
        name = (d.get("name") or "").strip()
        email = (d.get("email") or "").strip()
        if len(name) < 2 or "@" not in email:
            return self.send_json({"ok": False, "error": "Name and a valid email are required"}, 400)
        c = db()
        cur = c.execute(
            "INSERT INTO reservations (exp,exp_label,date,time,party,name,email,phone,notes,status,created) "
            "VALUES (?,?,?,?,?,?,?,?,?,'new',?)",
            (d.get("exp"), d.get("exp_label"), d.get("date"), d.get("time"), d.get("party"),
             name, email, (d.get("phone") or "").strip(), (d.get("notes") or "").strip(),
             time.strftime("%Y-%m-%d %H:%M")))
        c.commit(); rid = cur.lastrowid; c.close()
        # in the background: the guest shouldn't wait on the mail server
        threading.Thread(target=notify_reservation, args=(rid, d), daemon=True).start()
        return self.send_json({"ok": True, "ref": rid})

    # -- newsletter signup (public) --
    def api_subscribe(self):
        email = (self.read_json().get("email") or "").strip().lower()
        if "@" not in email or "." not in email.split("@")[-1]:
            return self.send_json({"ok": False, "error": "Enter a valid email"}, 400)
        c = db()
        try:
            c.execute("INSERT OR IGNORE INTO subscribers (email, created) VALUES (?, ?)",
                      (email, time.strftime("%Y-%m-%d %H:%M")))
            c.commit()
        finally:
            c.close()
        return self.send_json({"ok": True})

    # -- image upload (base64 from the admin) --
    def api_upload(self):
        if not self.authed():
            return self.send_json({"error":"unauthorised"}, 401)
        data = self.read_json()
        name = data.get("name", "image")
        raw = data.get("data", "")
        if "," in raw and raw.strip().startswith("data:"):
            raw = raw.split(",", 1)[1]               # strip data:…;base64, prefix
        ext = os.path.splitext(name)[1].lower()
        if ext not in ALLOWED_UPLOAD:
            return self.send_json({"error": f"Unsupported file type ({ext or 'unknown'})"}, 400)
        try:
            blob = base64.b64decode(raw)
        except Exception:
            return self.send_json({"error":"Could not read the file"}, 400)
        limit = 30 if ext in ALLOWED_AUDIO else 12
        if len(blob) > limit * 1024 * 1024:
            return self.send_json({"error": f"File is larger than {limit} MB"}, 400)
        os.makedirs(UPLOAD_DIR, exist_ok=True)
        blob, ext = shrink_upload(blob, ext)             # big photos → compact WebP
        fname = f"{secrets.token_hex(8)}{ext}"
        with open(os.path.join(UPLOAD_DIR, fname), "wb") as f:
            f.write(blob)
        warm_image_cache([fname])
        return self.send_json({"url": f"uploads/{fname}"})

    # -- public content --
    def api_content(self):
        self.send_json(self.content_payload())

    def content_payload(self):
        c = db()
        ev = [row_to_obj(r) for r in c.execute("SELECT * FROM events WHERE published=1 ORDER BY sort, id")]
        ex = [row_to_obj(r) for r in c.execute("SELECT * FROM experiences WHERE published=1 ORDER BY sort, id")]
        st = [row_to_obj(r) for r in c.execute("SELECT * FROM stories WHERE published=1 ORDER BY sort, id")]
        for s in st: s.pop("body", None); s.pop("gallery", None)   # keep the homepage payload lean
        md, mcaps = {}, {}
        for r in c.execute("SELECT key, image, caption FROM media"):
            md[r["key"]] = r["image"]
            if r["caption"]: mcaps[r["key"]] = r["caption"]
        hr = [row_to_obj(r) for r in c.execute("SELECT * FROM hours WHERE published=1 ORDER BY sort, id")]
        song = c.execute("SELECT title, artist, src FROM music WHERE active=1 AND src!='' ORDER BY sort, id LIMIT 1").fetchone()
        c.close()
        return {"events": ev, "experiences": ex, "stories": st, "media": md, "media_caps": mcaps, "hours": hr,
                "music": (row_to_obj(song) if song else None)}

    def send_home(self, target):
        """The homepage, with its content already inside it. Saves phones a whole
        extra request before photos can start loading, and lets the hero photo be
        fetched straight from the first response."""
        with open(target, encoding="utf-8") as f:
            html = f.read()
        try:
            data = self.content_payload()
            hero = (data.get("media") or {}).get("hero") or ""
            if hero.startswith("uploads/") and Image is not None:
                sizes = "(max-width: 800px) 65vw, 100vw"
                srcset = ", ".join(f"{hero}?w={w} {w}w" for w in (640, 960, 1600))
                html = html.replace('<link rel="preload" as="image" href="photos/landing-hero-1600.webp" />',
                    f'<link rel="preload" as="image" href="{hero}?w=1600" imagesrcset="{srcset}" imagesizes="{sizes}" />')
                def swap(m):
                    tag = re.sub(r'\ssrc="[^"]*"', f' src="{hero}?w=1600"', m.group(0), count=1)
                    tag = re.sub(r'\ssrcset="[^"]*"', f' srcset="{srcset}"', tag, count=1)
                    return re.sub(r'\ssizes="[^"]*"', f' sizes="{sizes}"', tag, count=1)
                html = re.sub(r'<img class="arrival-photo"[^>]*>', swap, html, count=1)
            boot = json.dumps(data).replace("</", "<\\/")
            html = html.replace("</head>", f"<script>window.OATH_BOOT={boot};</script>\n</head>", 1)
        except Exception as e:
            print("  (homepage served without inlined content:", e, ")")
        body = html.encode("utf-8")
        etag = '"' + hashlib.md5(body).hexdigest() + '"'
        if etag in (self.headers.get("If-None-Match") or "").replace("W/", ""):
            self.send_response(304); self.send_header("ETag", etag)
            self.send_header("Cache-Control", "no-cache"); self.end_headers(); return
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("ETag", etag)
        self.send_header("Cache-Control", "no-cache")
        self.end_headers()
        self.wfile.write(body)

    # -- instructors (for the Our Instructors page) --
    def api_instructors(self):
        c = db()
        rows = [row_to_obj(r) for r in c.execute("SELECT * FROM instructors WHERE published=1 ORDER BY sort, id")]
        c.close()
        self.send_json({"instructors": rows})

    # -- single article (full body) --
    def api_story(self, path):
        sid = path.rsplit("/", 1)[-1]
        if not sid.isdigit():
            return self.send_json({"error": "not found"}, 404)
        c = db()
        row = c.execute("SELECT * FROM stories WHERE id=? AND published=1", (sid,)).fetchone()
        c.close()
        if not row:
            return self.send_json({"error": "not found"}, 404)
        self.send_json({"story": row_to_obj(row)})

    # -- admin CRUD --
    def api_admin(self, method, path):
        if not self.authed():
            return self.send_json({"error":"unauthorised"}, 401)
        parts = path.strip("/").split("/")     # api admin <collection> [id]
        collection = parts[2] if len(parts) > 2 else ""
        if collection not in COLLECTIONS:
            return self.send_json({"error":"unknown collection"}, 404)
        cols = COLLECTIONS[collection]
        rid = parts[3] if len(parts) > 3 else None
        c = db()
        try:
            if method == "GET":
                rows = [row_to_obj(r) for r in c.execute(f"SELECT * FROM {collection} ORDER BY sort, id")]
                return self.send_json({"items": rows})
            if method == "POST":
                data = self.clean(self.read_json(), cols)
                fields = list(data.keys())
                ph = ",".join("?" for _ in fields)
                cur = c.execute(f"INSERT INTO {collection} ({','.join(fields)}) VALUES ({ph})", [data[f] for f in fields])
                if collection == "music" and data.get("active"): self.solo_active(c, cur.lastrowid)
                c.commit()
                row = c.execute(f"SELECT * FROM {collection} WHERE id=?", (cur.lastrowid,)).fetchone()
                return self.send_json({"item": row_to_obj(row)}, 201)
            if method == "PUT":
                if not rid: return self.send_json({"error":"id required"}, 400)
                data = self.clean(self.read_json(), cols)
                if data:
                    sets = ",".join(f"{f}=?" for f in data)
                    c.execute(f"UPDATE {collection} SET {sets} WHERE id=?", [*data.values(), rid])
                    if collection == "music" and data.get("active"): self.solo_active(c, rid)
                    c.commit()
                row = c.execute(f"SELECT * FROM {collection} WHERE id=?", (rid,)).fetchone()
                return self.send_json({"item": row_to_obj(row) if row else None})
            if method == "DELETE":
                if not rid: return self.send_json({"error":"id required"}, 400)
                c.execute(f"DELETE FROM {collection} WHERE id=?", (rid,))
                c.commit()
                return self.send_json({"ok": True})
        finally:
            c.close()

    def solo_active(self, c, keep_id):
        """Only one song can be the active 'now playing' track at a time."""
        c.execute("UPDATE music SET active=0 WHERE id!=?", (keep_id,))

    def clean(self, data, cols):
        """Keep only allowed columns; coerce booleans + JSON fields for storage."""
        out = {}
        for k in cols:
            if k not in data: continue
            v = data[k]
            if k in BOOL_FIELDS: v = 1 if v in (1, True, "1", "true", "on") else 0
            elif k == "sort": v = int(v or 0)
            elif k in JSON_FIELDS: v = json.dumps(v)
            out[k] = v
        return out

    # -- static files --
    def serve_static(self, path):
        if path == "/" or path == "":
            path = "/index.html"
        if path.rstrip("/") == "/admin":
            return self.send_file(os.path.join(ROOT, "admin", "index.html"))
        if path.startswith("/admin/"):
            target = safe_join(os.path.join(ROOT, "admin"), path[len("/admin/"):])
        elif path.startswith("/uploads/"):
            target = safe_join(UPLOAD_DIR, path[len("/uploads/"):])   # may live on a mounted disk
            if target and os.path.isfile(target) and os.path.getsize(target) > OPT_MIN_BYTES:
                try: want = int(parse_qs(urlparse(self.path).query).get("w", ["1600"])[0])
                except ValueError: want = 1600
                target = optimised_variant(target, max(1, want)) or target
        else:
            rel = os.path.normpath(unquote(path).lstrip("/")).lower()
            if rel.startswith((".", "server" + os.sep)) or rel == "server" or os.sep + "." in rel \
               or rel in ("render.yaml", "requirements.txt") or rel.endswith((".py", ".md", ".db")):
                return self.send_json({"error":"not found"}, 404)
            target = safe_join(ROOT, path.lstrip("/"))
        if target and os.path.isdir(target):
            target = os.path.join(target, "index.html")
        if not target or not os.path.isfile(target):
            return self.send_json({"error":"not found"}, 404)
        if target == os.path.join(ROOT, "index.html"):
            return self.send_home(target)
        self.send_file(target)

    def cache_policy(self, target):
        """How long a browser may keep a file without asking again."""
        ext = os.path.splitext(target)[1].lower()
        if target.startswith(UPLOAD_DIR + os.sep):
            return "public, max-age=31536000, immutable"      # random names, never rewritten
        if ext in (".css", ".js") and "v=" in urlparse(self.path).query:
            return "public, max-age=31536000, immutable"      # versioned: style.css?v=82
        if ext in ALLOWED_IMG or ext in ALLOWED_AUDIO or ext in (".woff", ".woff2", ".ttf", ".otf", ".ico"):
            return "public, max-age=604800"                   # site photos, logos, textures: a week
        return "no-cache"                                     # pages: always re-check (cheap 304)

    def send_file(self, target):
        ctype = mimetypes.guess_type(target)[0] or "application/octet-stream"
        st = os.stat(target)
        etag = f'"{int(st.st_mtime)}-{st.st_size}"'
        policy = self.cache_policy(target)
        if etag in (self.headers.get("If-None-Match") or "").replace("W/", ""):
            self.send_response(304)                           # unchanged → no body to send
            self.send_header("ETag", etag)
            self.send_header("Cache-Control", policy)
            self.end_headers()
            return
        with open(target, "rb") as f:
            body = f.read()
        self.send_response(200)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("ETag", etag)
        self.send_header("Cache-Control", policy)
        self.end_headers()
        self.wfile.write(body)


def safe_join(base, rel):
    target = os.path.normpath(os.path.join(base, rel))
    if target == base or target.startswith(base + os.sep):
        return target
    return None


class Server(ThreadingHTTPServer):
    request_queue_size = 128           # default is 5: bursts from one page load overflowed it
    allow_reuse_address = True
    daemon_threads = True


CFG = None
def main():
    global CFG
    os.makedirs(DATA_DIR, exist_ok=True)
    os.makedirs(UPLOAD_DIR, exist_ok=True)
    init_db()
    CFG = load_config()
    warm_image_cache()                                        # pre-build photo variants
    print(f"Oath House backend → http://{HOST}:{PORT}")
    print(f"  • site   http://{HOST}:{PORT}/")
    print(f"  • admin  http://{HOST}:{PORT}/admin")
    Server((HOST, PORT), Handler).serve_forever()


if __name__ == "__main__":
    main()
