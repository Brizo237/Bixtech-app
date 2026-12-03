"""
BIXTECH complete website (Flask).  ONE link does everything:
public website, student accounts (email+password or Google), emailed password-reset code,
internship application with school letter, student dashboard + notifications,
hidden admin area (applications, students, news, inbox, settings, reports).
Files: app.py (this file), assets.py (pages, design, images), requirements.txt.
"""
import os, re, io, csv, time, hmac, hashlib, secrets, sqlite3, base64, threading, html as _html
from email.message import EmailMessage
import requests
from flask import (Flask, request, session, redirect, url_for, render_template, g, flash,
                   abort, Response, jsonify)
from jinja2 import DictLoader
from markupsafe import Markup
from werkzeug.security import generate_password_hash, check_password_hash
from werkzeug.middleware.proxy_fix import ProxyFix
import assets

# ---------- Settings come from environment variables (never written in the code) ----------
SECRET_KEY = os.environ.get("SECRET_KEY") or secrets.token_hex(32)       # signs the login cookie
DATABASE_URL = os.environ.get("DATABASE_URL", "")                         # Postgres (Neon) in production
DB_PATH = os.environ.get("DB_PATH", "bixtech.db")                         # local test file otherwise
USE_PG = DATABASE_URL.startswith(("postgres://", "postgresql://"))
GOOGLE_ID, GOOGLE_SECRET = os.environ.get("GOOGLE_CLIENT_ID", ""), os.environ.get("GOOGLE_CLIENT_SECRET", "")
BREVO_API_KEY = os.environ.get("BREVO_API_KEY", "")                       # free email API (HTTPS)
EMAIL_FROM = os.environ.get("EMAIL_FROM", "bixtech3@gmail.com")
ADMIN_USER = os.environ.get("ADMIN_USERNAME", "admin")
ADMIN_INITIAL_PASSWORD = os.environ.get("ADMIN_INITIAL_PASSWORD", "bixtech26")   # only used the first time
GSV = os.environ.get("GOOGLE_SITE_VERIFICATION", "")                      # Google Search Console tag
PRODUCTION = os.environ.get("FLASK_ENV") == "production"

STATUSES = ["Submitted", "Under Review", "Shortlisted", "Accepted", "Rejected", "Waitlisted"]
FIELDS = ["Web Development", "Frontend Development", "Backend Development", "Software Engineering", "Cybersecurity",
          "Artificial Intelligence", "Machine Learning", "Data Science", "UI/UX Design", "Mobile App Development",
          "Networking", "Cloud Computing", "Database Management", "DevOps", "IT Support", "Other"]
DURATIONS = ["4 weeks", "2 months", "3 months", "6 months"]
DEFAULTS = {"open": "1", "deadline": "", "banner_on": "0", "banner": "", "wa": "237682613312", "email": "bixtech3@gmail.com"}
MAX_LETTER = 4 * 1024 * 1024
CATS = ["Internship", "Bootcamp", "Scholarship", "Workshop", "Hackathon", "Event", "Job", "Other"]

app = Flask(__name__)
app.wsgi_app = ProxyFix(app.wsgi_app, x_proto=1, x_host=1)   # host proxy: keeps https addresses correct
app.jinja_loader = DictLoader(assets.TEMPLATES)                # pages are stored inside assets.py
app.config.update(SECRET_KEY=SECRET_KEY, MAX_CONTENT_LENGTH=6 * 1024 * 1024, SESSION_COOKIE_HTTPONLY=True,
                  SESSION_COOKIE_SAMESITE="Lax", SESSION_COOKIE_SECURE=PRODUCTION)

google = None
if GOOGLE_ID and GOOGLE_SECRET:
    from authlib.integrations.flask_client import OAuth
    google = OAuth(app).register("google", client_id=GOOGLE_ID, client_secret=GOOGLE_SECRET,
        server_metadata_url="https://accounts.google.com/.well-known/openid-configuration",
        client_kwargs={"scope": "openid email profile"})

# ---------- Database: the same code runs on SQLite (testing) and Postgres (production) ----------
class DB:
    def __init__(self):
        if USE_PG:
            import psycopg2, psycopg2.extras
            self.c = psycopg2.connect(DATABASE_URL); self.f = psycopg2.extras.RealDictCursor
        else:
            self.c = sqlite3.connect(DB_PATH); self.c.row_factory = sqlite3.Row
    def execute(self, sql, p=()):
        if USE_PG:
            cur = self.c.cursor(cursor_factory=self.f); cur.execute(sql.replace("?", "%s"), p); return cur
        return self.c.execute(sql, p)
    def commit(self): self.c.commit()
    def rollback(self): self.c.rollback()
    def close(self): self.c.close()

def db():
    if "db" not in g: g.db = DB()
    return g.db
@app.teardown_appcontext
def _close(_):
    d = g.pop("db", None)
    if d: d.close()
def one(sql, *p): return db().execute(sql, p).fetchone()
def many(sql, *p): return db().execute(sql, p).fetchall()
def run(sql, *p): db().execute(sql, p); db().commit()
def blob(b):
    if USE_PG:
        import psycopg2; return psycopg2.Binary(b)
    return b
def now(): return int(time.time())
def get_lang():
    """Language comes from the cookie set by the EN/FR buttons; first visit follows the browser language."""
    if "lang" not in g:
        l = request.cookies.get("lang")
        g.lang = l if l in ("en", "fr") else ("fr" if request.accept_languages.best_match(["en", "fr"]) == "fr" else "en")
    return g.lang
def t_(s, lang=None, **kw): return t(s, lang, **kw)
def t(s, lang=None, **kw):
    out = assets.FR.get(s, s) if (lang or get_lang()) == "fr" else s
    return out.format(**kw) if kw else out
def trn(s):                                   # notification titles are stored in English; translate when showing them in French
    m = re.fullmatch(r"Your application (\S+) was received", s)
    if m: return f"Votre candidature {m.group(1)} a été reçue"
    m = re.fullmatch(r"Your application (\S+) is now (.+)", s)
    if m: return f"Votre candidature {m.group(1)} est maintenant : {assets.FR.get(m.group(2), m.group(2))}"
    return assets.FR.get(s, s)
NODE = re.compile(r">([^<>]+)<"); ATTR = re.compile(r'\b(placeholder|alt|title|aria-label|content)="([^"]*)"')
def translate_html(h):
    def node(m):
        raw = m.group(1); core = raw.strip()
        fr = assets.FR.get(re.sub(r"\s+", " ", _html.unescape(core))) if core else None
        return ">" + raw.replace(core, _html.escape(fr, quote=False)) + "<" if fr else m.group(0)
    def attr(m):
        fr = assets.FR.get(_html.unescape(m.group(2)))
        return f'{m.group(1)}="{_html.escape(fr)}"' if fr else m.group(0)
    return ATTR.sub(attr, NODE.sub(node, h))

def init_db():
    d = DB(); pk = "SERIAL PRIMARY KEY" if USE_PG else "INTEGER PRIMARY KEY"
    bl = "BYTEA" if USE_PG else "BLOB"
    for s in [
     f"CREATE TABLE IF NOT EXISTS users(id {pk}, email TEXT UNIQUE NOT NULL, first_name TEXT, last_name TEXT, phone TEXT, bio TEXT, photo TEXT, password_hash TEXT, google_id TEXT, created_at INTEGER NOT NULL)",
     "CREATE TABLE IF NOT EXISTS reset_codes(email TEXT PRIMARY KEY, code_hash TEXT NOT NULL, expires_at INTEGER NOT NULL, attempts INTEGER NOT NULL DEFAULT 0)",
     f"CREATE TABLE IF NOT EXISTS applications(id {pk}, user_id INTEGER UNIQUE NOT NULL, ref TEXT, school TEXT, level TEXT, field TEXT, duration TEXT, motivation TEXT, letter {bl}, letter_name TEXT, letter_type TEXT, status TEXT, feedback TEXT, created_at INTEGER, updated_at INTEGER)",
     f"CREATE TABLE IF NOT EXISTS status_history(id {pk}, app_id INTEGER, old TEXT, new TEXT, admin TEXT, created_at INTEGER)",
     f"CREATE TABLE IF NOT EXISTS announcements(id {pk}, title TEXT, body TEXT, pinned INTEGER DEFAULT 0, created_at INTEGER)",
     f"CREATE TABLE IF NOT EXISTS notifications(id {pk}, user_id INTEGER, kind TEXT, title TEXT, created_at INTEGER, is_read INTEGER DEFAULT 0)",
     f"CREATE TABLE IF NOT EXISTS messages(id {pk}, name TEXT, email TEXT, subject TEXT, body TEXT, created_at INTEGER, is_read INTEGER DEFAULT 0)",
     f"CREATE TABLE IF NOT EXISTS admins(id {pk}, username TEXT UNIQUE NOT NULL, password_hash TEXT NOT NULL)",
     f"CREATE TABLE IF NOT EXISTS activity(id {pk}, admin TEXT, action TEXT, detail TEXT, created_at INTEGER)",
     "CREATE TABLE IF NOT EXISTS settings(k TEXT PRIMARY KEY, v TEXT)"]:
        d.execute(s)
    d.commit()
    for col in ("phone", "bio", "photo", "lang"):  # upgrade an older users table made by earlier versions
        try:
            d.execute(f"ALTER TABLE users ADD COLUMN {'IF NOT EXISTS ' if USE_PG else ''}{col} TEXT"); d.commit()
        except Exception: d.rollback()
    for col in ("category", "deadline", "link"):   # opportunity details for announcements
        try:
            d.execute(f"ALTER TABLE announcements ADD COLUMN {'IF NOT EXISTS ' if USE_PG else ''}{col} TEXT"); d.commit()
        except Exception: d.rollback()
    if not d.execute("SELECT 1 FROM admins").fetchone():        # first-time administrator (password is stored hashed)
        d.execute("INSERT INTO admins(username,password_hash) VALUES(?,?)", (ADMIN_USER, generate_password_hash(ADMIN_INITIAL_PASSWORD))); d.commit()
    d.close()

# ---------- Helpers ----------
def settings():
    if "S" not in g:
        g.S = dict(DEFAULTS)
        for r in many("SELECT k,v FROM settings"): g.S[r["k"]] = r["v"]
    return g.S
def apps_open():
    S = settings()
    if S["open"] != "1": return False
    return not (S["deadline"] and time.strftime("%Y-%m-%d") > S["deadline"])
def notify(uid, kind, title):
    run("INSERT INTO notifications(user_id,kind,title,created_at,is_read) VALUES(?,?,?,?,0)", uid, kind, title, now())
def log(action, detail=""):
    run("INSERT INTO activity(admin,action,detail,created_at) VALUES(?,?,?,?)", session.get("aname", "?"), action, detail, now())
def cur_user():
    if "uid" in session and "user" not in g:
        g.user = one("SELECT id,email,first_name,last_name,phone,bio,photo,lang,password_hash FROM users WHERE id=?", session["uid"])
        if not g.user: session.clear()
    return g.get("user")
def csrf():
    if "csrf" not in session: session["csrf"] = secrets.token_hex(16)
    return session["csrf"]
def login_required(f):
    def w(*a, **k):
        if not cur_user(): return redirect(url_for("login"))
        return f(*a, **k)
    w.__name__ = f.__name__; return w
def admin_required(f):
    def w(*a, **k):
        if "aid" not in session: return redirect(url_for("admin_login"))
        return f(*a, **k)
    w.__name__ = f.__name__; return w
def icon(n): return Markup('<svg viewBox="0 0 24 24" aria-hidden="true">%s</svg>' % assets.CONTENT["icons"].get(n, ""))
HITS = {}
def too_many(key, limit=6, window=600):
    t = time.time(); HITS[key] = [x for x in HITS.get(key, []) if t - x < window]
    if len(HITS[key]) >= limit: return True
    HITS[key].append(t); return False
def valid_email(e): return re.fullmatch(r"[^@\s]+@[^@\s]+\.[^@\s]+", e or "") is not None
def clean_photo(s):                      # profile picture = small JPEG data address made by the browser
    return s if s.startswith("data:image/jpeg;base64,") and len(s) < 150000 and re.fullmatch(r"[A-Za-z0-9+/=:;,]+", s) else ""
def send_email(to, subject, text, html=None):
    """Sends one email with Brevo. Returns (True, '') or (False, reason). Never claims success without Brevo accepting it."""
    if not BREVO_API_KEY:
        print(f"[DEV MODE - email not configured] to {to}: {subject}\n{text}"); return False, "BREVO_API_KEY is not set in Render."
    body = {"sender": {"name": "BIXTECH", "email": EMAIL_FROM}, "to": [{"email": to}], "subject": subject, "textContent": text}
    if html: body["htmlContent"] = html
    try:
        r = requests.post("https://api.brevo.com/v3/smtp/email", timeout=15, json=body,
            headers={"api-key": BREVO_API_KEY, "accept": "application/json", "content-type": "application/json"})
        if r.status_code in (200, 201): return True, ""
        print("Brevo error:", r.status_code, r.text[:300]); return False, f"Brevo said {r.status_code}: {r.text[:160]}"
    except Exception as e:
        print("Brevo error:", e); return False, str(e)
def mail_html(title, lines, btn=None, lang="en"):
    e = _html.escape; S = settings()
    body = "".join(f'<p style="margin:0 0 14px;color:rgb(60,66,85);font-size:15px;line-height:1.6">{e(l)}</p>' for l in lines)
    b = f'<p style="margin:22px 0 0"><a href="{e(btn[1])}" style="background:rgb(61,111,255);color:white;padding:12px 22px;border-radius:10px;text-decoration:none;font-weight:600;display:inline-block">{e(btn[0])}</a></p>' if btn else ""
    foot = t("Technology with purpose. Built in Cameroon.", lang) + " " + t("Questions? WhatsApp +{wa} or email {em}.", lang, wa=S["wa"], em=S["email"])
    return ('<div style="background:rgb(244,246,252);padding:24px 12px;font-family:Arial,sans-serif"><div style="max-width:520px;margin:auto;background:white;border-radius:16px;overflow:hidden;border:1px solid rgb(225,229,240)">'
            '<div style="background:rgb(8,9,16);padding:20px 24px;color:white;font-size:20px;font-weight:bold">BIXTECH<span style="color:rgb(61,111,255)">.</span></div>'
            f'<div style="padding:26px 24px"><h2 style="margin:0 0 16px;color:rgb(20,24,40);font-size:20px">{e(title)}</h2>{body}{b}</div>'
            f'<div style="padding:14px 24px;background:rgb(248,249,253);color:rgb(120,126,145);font-size:12px">{e(foot)}</div></div></div>')
def mail_to(to, subject, title, lines, btn=None, lang="en", **kw):
    """English keys in, student's language out. Built now (needs the request), sent in a background thread."""
    subject, title, L = t(subject, lang, **kw), t(title, lang, **kw), [t(x, lang, **kw) for x in lines]
    b = (t(btn[0], lang), btn[1]) if btn else None
    text = "\n".join(L) + (f"\n\n{b[0]}: {b[1]}" if b else "")
    threading.Thread(target=send_email, args=(to, subject, text, mail_html(title, L, b, lang)), daemon=True).start()
def welcome(email, name, lang="en"):
    mail_to(email, "Welcome to BIXTECH", "Welcome, {name}", ["Your BIXTECH student account is ready.", "You can now explore opportunities, complete your profile and apply for the internship."],
            ("Open my dashboard", url_for("dashboard", _external=True)), lang, name=name)
def hash_code(email, code): return hashlib.sha256(f"{SECRET_KEY}:{email}:{code}".encode()).hexdigest()

@app.context_processor
def inject():
    return dict(S=settings(), user=cur_user(), csrf=csrf(), icon=icon, C=assets.CONTENT, GSV=GSV, google_on=bool(google),
                csrf_input=Markup(f'<input type="hidden" name="csrf" value="{csrf()}">'), STATUSES=STATUSES, FIELDS=FIELDS,
                DURATIONS=DURATIONS, CATS=CATS, lang=get_lang(), t=t, JS_FR=assets.JS_FR, is_admin="aid" in session)
@app.template_filter("dt")
def _dt(t): return time.strftime("%Y-%m-%d %H:%M", time.gmtime(t or 0))
@app.before_request
def guard():
    if request.method == "POST":
        sent = request.form.get("csrf") or request.headers.get("X-CSRF", "")
        if not hmac.compare_digest(sent, session.get("csrf", "x")): abort(400, "Invalid form token. Go back and try again.")
@app.after_request
def headers(r):
    if get_lang() == "fr" and r.mimetype == "text/html" and r.status_code < 500 and not request.path.startswith(("/admin", "/api")):
        r.set_data(translate_html(r.get_data(as_text=True)))      # French version of every public and student page
    r.headers.update({"X-Content-Type-Options": "nosniff", "X-Frame-Options": "DENY", "Referrer-Policy": "same-origin"})
    return r
@app.errorhandler(404)
def e404(_): return render_template("error.html", code=404, msg="We could not find that page."), 404
@app.errorhandler(400)
def e400(e): return render_template("error.html", code=400, msg=getattr(e, "description", "Bad request")), 400
@app.errorhandler(413)
def e413(_): return render_template("error.html", code=413, msg="That file is too large. Please use a file under 4 MB."), 413
@app.errorhandler(500)
def e500(_): return render_template("error.html", code=500, msg="Something went wrong on our side. Please try again."), 500

# ---------- Public pages ----------
@app.route("/static/<name>")
def static_files(name):
    m = {"style.css": ("text/css", assets.CSS.encode()), "app.js": ("application/javascript", assets.JS.encode()),
         "logo.png": ("image/png", base64.b64decode(assets.LOGO_B64)), "logo_light.png": ("image/png", base64.b64decode(assets.LOGO_LIGHT_B64)), "mark.png": ("image/png", base64.b64decode(assets.MARK_B64))}
    if name not in m: abort(404)
    return Response(m[name][1], mimetype=m[name][0], headers={"Cache-Control": "public, max-age=3600"})
@app.route("/")
def home():
    news = many("SELECT * FROM announcements ORDER BY pinned DESC, created_at DESC LIMIT 6")
    return render_template("home.html", news=news)
@app.route("/legal/<k>")
def legal(k):
    d = assets.CONTENT["legal"].get(k) or abort(404)
    return render_template("legal.html", d=d, k=k)
@app.route("/contact", methods=["POST"])
def contact():
    f = request.form
    if too_many("contact:" + request.remote_addr, 4): flash("Too many messages. Please wait a few minutes.")
    elif not (f.get("name", "").strip() and valid_email(f.get("email", "")) and f.get("message", "").strip()):
        flash("Please fill in your name, a valid email and a message.")
    else:
        run("INSERT INTO messages(name,email,subject,body,created_at) VALUES(?,?,?,?,?)", f["name"].strip()[:100], f["email"].strip()[:150],
            f.get("subject", "").strip()[:150], f["message"].strip()[:3000], now())
        notify(0, "New message", f"{f['name'].strip()[:60]}: {f.get('subject', '').strip()[:60]}")
        flash("Thank you. Your message was sent to the BIXTECH team.")
    return redirect(url_for("home") + "#contact")
@app.route("/lang/<code>")
def set_lang(code):
    if code not in ("en", "fr"): abort(404)
    if "uid" in session: run("UPDATE users SET lang=? WHERE id=?", code, session["uid"])
    r = redirect(request.referrer or url_for("home")); r.set_cookie("lang", code, max_age=31536000, samesite="Lax", secure=PRODUCTION); return r
@app.route("/robots.txt")
def robots():
    return Response(f"User-agent: *\nAllow: /\nDisallow: /admin\nDisallow: /api\nDisallow: /letter\nDisallow: /dashboard\nDisallow: /apply\nSitemap: {request.url_root}sitemap.xml\n", mimetype="text/plain")
@app.route("/sitemap.xml")
def sitemap():
    urls = [url_for("home", _external=True), url_for("signup", _external=True), url_for("login", _external=True)] + \
           [url_for("legal", k=k, _external=True) for k in assets.CONTENT["legal"]]
    return Response('<?xml version="1.0" encoding="UTF-8"?><urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">' +
                    "".join(f"<url><loc>{u}</loc></url>" for u in urls) + "</urlset>", mimetype="application/xml")

# ---------- Accounts ----------
def start_session(uid): session.clear(); session["uid"] = uid; csrf()
@app.route("/signup", methods=["GET", "POST"])
def signup():
    if request.method == "POST":
        f = request.form; email = f.get("email", "").strip().lower(); pw = f.get("password", "")
        if not (valid_email(email) and len(pw) >= 8 and f.get("first_name", "").strip()): flash("Enter your name, a valid email and a password of at least 8 characters.")
        elif not f.get("agree"): flash("Please accept the Terms of Service and Privacy Policy.")
        elif one("SELECT 1 FROM users WHERE email=?", email): flash("An account with this email already exists. Please log in.")
        else:
            uid = db().execute("INSERT INTO users(email,first_name,last_name,phone,photo,password_hash,created_at,lang) VALUES(?,?,?,?,?,?,?,?) RETURNING id",
                (email, f["first_name"].strip()[:60], f.get("last_name", "").strip()[:60], f.get("phone", "").strip()[:30],
                 clean_photo(f.get("photo", "")), generate_password_hash(pw), now(), get_lang())).fetchone()["id"]
            db().commit(); notify(uid, "Account", "Welcome to BIXTECH, your account is ready"); notify(0, "New student", f["first_name"].strip()); welcome(email, f["first_name"].strip(), get_lang())
            start_session(uid); return redirect(url_for("dashboard"))
    return render_template("auth.html", mode="signup")
@app.route("/login", methods=["GET", "POST"])
def login():
    if request.method == "POST":
        email = request.form.get("email", "").strip().lower()
        if too_many("login:" + request.remote_addr + email): flash("Too many attempts. Please wait 10 minutes.")
        else:
            u = one("SELECT * FROM users WHERE email=?", email)
            if u and u["password_hash"] and check_password_hash(u["password_hash"], request.form.get("password", "")):
                start_session(u["id"]); return redirect(url_for("dashboard"))
            flash("Incorrect email or password. If you joined with Google, use Continue with Google.")
    return render_template("auth.html", mode="login")
@app.route("/logout", methods=["POST"])
def logout(): session.clear(); return redirect(url_for("home"))
@app.route("/google/login")
def google_login():
    if not google:
        flash("Google sign-in is not set up yet. The administrator must add the Google keys."); return redirect(url_for("login"))
    return google.authorize_redirect(url_for("google_callback", _external=True))
@app.route("/google/callback")
def google_callback():
    if not google: abort(404)
    try: info = google.authorize_access_token()["userinfo"]
    except Exception: flash("Google sign-in failed. Please try again."); return redirect(url_for("login"))
    if not info.get("email_verified"): flash("Your Google email is not verified."); return redirect(url_for("login"))
    email = info["email"].lower(); u = one("SELECT * FROM users WHERE email=?", email)
    if u: run("UPDATE users SET google_id=? WHERE id=?", info["sub"], u["id"]); uid = u["id"]
    else:
        uid = db().execute("INSERT INTO users(email,first_name,last_name,google_id,created_at,lang) VALUES(?,?,?,?,?,?) RETURNING id",
            (email, info.get("given_name", ""), info.get("family_name", ""), info["sub"], now(), get_lang())).fetchone()["id"]; db().commit()
        notify(uid, "Account", "Welcome to BIXTECH, your account is ready"); notify(0, "New student", info.get("given_name", email)); welcome(email, info.get("given_name", "student"), get_lang())
    start_session(uid); return redirect(url_for("dashboard"))
@app.route("/forgot", methods=["GET", "POST"])
def forgot():
    if request.method == "POST":
        email = request.form.get("email", "").strip().lower()
        if too_many("forgot:" + request.remote_addr, 5) or too_many("forgot:" + email, 3): flash("Too many requests. Please wait 10 minutes.")
        else:
            if valid_email(email) and one("SELECT 1 FROM users WHERE email=?", email):
                code = f"{secrets.randbelow(1000000):06d}"
                run("""INSERT INTO reset_codes(email,code_hash,expires_at,attempts) VALUES(?,?,?,0) ON CONFLICT(email)
                       DO UPDATE SET code_hash=excluded.code_hash, expires_at=excluded.expires_at, attempts=0""", email, hash_code(email, code), now() + 600)
                ul = one("SELECT lang FROM users WHERE email=?", email)["lang"] or get_lang()
                mail_to(email, "Your BIXTECH password reset code", "Your confirmation code", ["Your confirmation code is {code}.", "It expires in 10 minutes.", "If you did not ask to reset your password, you can ignore this email."], lang=ul, code=code)
            flash("If that email has an account, we sent a 6-digit code to it. It expires in 10 minutes.")
            return redirect(url_for("reset", email=email))
    return render_template("auth.html", mode="forgot")
@app.route("/reset", methods=["GET", "POST"])
def reset():
    email = (request.values.get("email") or "").strip().lower()
    if request.method == "POST":
        code, pw = request.form.get("code", "").strip(), request.form.get("password", "")
        r = one("SELECT * FROM reset_codes WHERE email=?", email)
        if len(pw) < 8: flash("Your new password must have at least 8 characters.")
        elif not r or r["expires_at"] < now() or r["attempts"] >= 5: flash("This code has expired or was used too many times. Please request a new one.")
        elif not hmac.compare_digest(r["code_hash"], hash_code(email, code)):
            run("UPDATE reset_codes SET attempts=attempts+1 WHERE email=?", email); flash("That code is not correct.")
        else:
            run("UPDATE users SET password_hash=? WHERE email=?", generate_password_hash(pw), email)
            run("DELETE FROM reset_codes WHERE email=?", email)
            mail_to(email, "Your BIXTECH password was changed", "Password changed", ["The password of your BIXTECH account was just changed.", "If this was not you, reset it again at once and contact support."], lang=get_lang())
            flash("Password changed. Please log in with your new password."); return redirect(url_for("login"))
    return render_template("auth.html", mode="reset", email=email)

# ---------- Student area ----------
def strength(u, a):
    items = [("Profile photo", bool(u["photo"])), ("Full name", bool(u["first_name"] and u["last_name"])), ("Phone number", bool(u["phone"])),
             ("About you", bool(u["bio"])), ("Application submitted", bool(a)), ("School letter uploaded", bool(a and a["letter_name"]))]
    return int(100 * sum(1 for _, d in items if d) / len(items)), items
@app.route("/dashboard")
@login_required
def dashboard():
    u = cur_user(); a = one("SELECT id,ref,status,feedback,field,duration,letter_name,created_at,updated_at FROM applications WHERE user_id=?", u["id"])
    news = many("SELECT * FROM announcements ORDER BY pinned DESC, created_at DESC LIMIT 6"); pct, items = strength(u, a)
    return render_template("dashboard.html", a=a, news=news, open=apps_open(), pct=pct, items=items)
@app.route("/opportunities")
def opportunities():
    q, cat = request.args.get("q", "").strip().lower(), request.args.get("cat", "")
    rows = [r for r in many("SELECT * FROM announcements ORDER BY pinned DESC, created_at DESC LIMIT 300")
            if (not cat or r["category"] == cat) and (not q or q in f"{r['title']} {r['body']} {r['category'] or ''}".lower())]
    return render_template("opps.html", rows=rows, q=request.args.get("q", "").strip(), cat=cat)
@app.route("/news/<int:i>")
def news_item(i):
    n = one("SELECT * FROM announcements WHERE id=?", i) or abort(404)
    return render_template("news_item.html", n=n)
def check_letter(f):
    if not f or not f.filename: return None, ""
    ext = f.filename.rsplit(".", 1)[-1].lower(); data = f.read(MAX_LETTER + 1)
    magic = {"pdf": b"%PDF", "png": b"\x89PNG", "jpg": b"\xff\xd8\xff", "jpeg": b"\xff\xd8\xff"}
    if ext not in magic or not data.startswith(magic[ext]): return None, "Upload a real JPG, JPEG, PNG or PDF file."
    if len(data) > MAX_LETTER: return None, "The letter is too large (max 4 MB)."
    return (data, f.filename[:120], {"pdf": "application/pdf", "png": "image/png"}.get(ext, "image/jpeg")), ""
@app.route("/apply", methods=["GET", "POST"])
@login_required
def apply():
    u = cur_user(); a = one("SELECT id,ref,status,school,level,field,duration,motivation,letter_name FROM applications WHERE user_id=?", u["id"])
    locked = a is not None and a["status"] != "Submitted"
    if request.method == "POST":
        f = request.form; field = f.get("field", "")
        other = f.get("other", "").strip()[:80]
        if locked: flash("Your application is already being reviewed and can no longer be edited.")
        elif not apps_open(): flash("Applications are currently closed.")
        elif field not in FIELDS or f.get("duration") not in DURATIONS or not f.get("school", "").strip() or not f.get("level", "").strip() or (field == "Other" and not other):
            flash("Please complete every field.")
        else:
            letter, err = check_letter(request.files.get("letter"))
            if err: flash(err)
            elif not letter and not a: flash("Please upload your school application letter.")
            else:
                fld = f"Other: {other}" if field == "Other" else field; ts = now()   # (ts, not t: t() is the translator)
                if a:
                    run("UPDATE applications SET school=?,level=?,field=?,duration=?,motivation=?,updated_at=? WHERE id=?", f["school"].strip()[:150], f["level"].strip()[:60], fld, f["duration"], f.get("motivation", "").strip()[:2000], ts, a["id"])
                    if letter: run("UPDATE applications SET letter=?,letter_name=?,letter_type=? WHERE id=?", blob(letter[0]), letter[1], letter[2], a["id"])
                    flash("Your application was updated.")
                else:
                    ref = "BIX-" + secrets.token_hex(3).upper()
                    run("""INSERT INTO applications(user_id,ref,school,level,field,duration,motivation,letter,letter_name,letter_type,status,feedback,created_at,updated_at)
                           VALUES(?,?,?,?,?,?,?,?,?,?,'Submitted','',?,?)""", u["id"], ref, f["school"].strip()[:150], f["level"].strip()[:60], fld, f["duration"],
                        f.get("motivation", "").strip()[:2000], blob(letter[0]), letter[1], letter[2], ts, ts)
                    notify(u["id"], "Application submitted", f"Your application {ref} was received"); notify(0, "New application", f"{u['first_name']} · {fld}")
                    flash(t("Application submitted. Your reference is {ref}.", ref=ref))
                    mail_to(u["email"], "We received your BIXTECH application", "Application received", ["Hello {name}, your internship application {ref} was received.", "The team will review it and email you whenever its status changes."], ("Open my dashboard", url_for("dashboard", _external=True)), u["lang"] or "en", name=u["first_name"], ref=ref)
                return redirect(url_for("dashboard"))
    return render_template("apply.html", a=a, locked=locked, open=apps_open())
@app.route("/letter/<int:i>")
def letter(i):
    a = one("SELECT user_id,letter,letter_name,letter_type FROM applications WHERE id=?", i)
    if not a or not ("aid" in session or session.get("uid") == a["user_id"]): abort(404)     # only the owner or an administrator
    return Response(bytes(a["letter"]), mimetype=a["letter_type"], headers={"Content-Disposition": f'inline; filename="{a["letter_name"].replace(chr(34), "")}"', "Cache-Control": "private, no-store"})
@app.route("/profile", methods=["GET", "POST"])
@login_required
def profile():
    u = cur_user()
    if request.method == "POST":
        f = request.form; photo = clean_photo(f.get("photo", "")) or u["photo"]
        if not f.get("first_name", "").strip(): flash("Your first name is required.")
        else:
            run("UPDATE users SET first_name=?,last_name=?,phone=?,bio=?,photo=? WHERE id=?", f["first_name"].strip()[:60], f.get("last_name", "").strip()[:60], f.get("phone", "").strip()[:30], f.get("bio", "").strip()[:500], photo, u["id"])
            flash("Profile saved."); return redirect(url_for("profile"))
    return render_template("profile.html")
def feed(uid):
    rows = many("SELECT kind,title,created_at,is_read FROM notifications WHERE user_id=? ORDER BY created_at DESC, id DESC LIMIT 40", uid)
    fr = uid != 0 and get_lang() == "fr"
    return jsonify([{"kind": assets.FR.get(r["kind"], r["kind"]) if fr else r["kind"], "title": trn(r["title"]) if fr else r["title"], "t": r["created_at"], "unread": not r["is_read"]} for r in rows])
@app.route("/api/notifs")
@login_required
def notifs(): return feed(cur_user()["id"])
@app.route("/api/notifs/read", methods=["POST"])
@login_required
def notifs_read(): run("UPDATE notifications SET is_read=1 WHERE user_id=?", cur_user()["id"]); return jsonify(ok=True)

# ---------- Administration (hidden: only the small footer link leads here) ----------
@app.route("/admin/login", methods=["GET", "POST"])
def admin_login():
    if request.method == "POST":
        if too_many("admin:" + request.remote_addr, 5): flash("Too many attempts. Please wait 10 minutes.")
        else:
            a = one("SELECT * FROM admins WHERE username=?", request.form.get("username", "").strip())
            if a and check_password_hash(a["password_hash"], request.form.get("password", "")):
                session.clear(); session["aid"] = a["id"]; session["aname"] = a["username"]; csrf(); log("Admin login"); return redirect(url_for("admin", tab="home"))
            flash("Incorrect username or password.")
    return render_template("admin_login.html")
@app.route("/admin/logout", methods=["POST"])
def admin_logout(): session.clear(); return redirect(url_for("home"))
@app.route("/api/admin/notifs")
@admin_required
def admin_notifs(): return feed(0)
@app.route("/api/admin/notifs/read", methods=["POST"])
@admin_required
def admin_notifs_read(): run("UPDATE notifications SET is_read=1 WHERE user_id=0"); return jsonify(ok=True)

APP_COLS = "a.id,a.user_id,a.ref,a.school,a.level,a.field,a.duration,a.motivation,a.letter_name,a.status,a.feedback,a.created_at,u.first_name,u.last_name,u.email,u.phone,u.photo"
@app.route("/admin", defaults={"tab": "home"})
@app.route("/admin/<tab>")
@admin_required
def admin(tab):
    if tab not in ("home", "students", "apps", "news", "inbox", "settings"): abort(404)
    q = request.args.get("q", "").strip(); ctx = {"tab": tab, "q": q}
    if tab == "home":
        by_field, by_status, months = {}, {}, {}
        for a in many("SELECT field,status,created_at FROM applications"):
            by_field[a["field"]] = by_field.get(a["field"], 0) + 1; by_status[a["status"]] = by_status.get(a["status"], 0) + 1
        for s in many("SELECT created_at FROM users"):
            m = time.strftime("%Y-%m", time.gmtime(s["created_at"])); months[m] = months.get(m, 0) + 1
        ctx.update(n_students=one("SELECT COUNT(*) AS n FROM users")["n"], n_apps=one("SELECT COUNT(*) AS n FROM applications")["n"],
                   n_pending=one("SELECT COUNT(*) AS n FROM applications WHERE status IN ('Submitted','Under Review')")["n"],
                   n_acc=one("SELECT COUNT(*) AS n FROM applications WHERE status='Accepted'")["n"],
                   latest=many("SELECT id,first_name,last_name,email,photo,created_at FROM users ORDER BY created_at DESC LIMIT 5"),
                   by_field=sorted(by_field.items(), key=lambda x: -x[1]), by_status=by_status, months=sorted(months.items())[-6:],
                   default_pw=check_password_hash(one("SELECT password_hash FROM admins WHERE id=?", session["aid"])["password_hash"], "bixtech26"))
    elif tab == "students":
        like = f"%{q.lower()}%"
        ctx["rows"] = many("SELECT id,first_name,last_name,email,phone,photo,created_at FROM users WHERE LOWER(first_name||' '||COALESCE(last_name,'')||' '||email) LIKE ? ORDER BY created_at DESC LIMIT 200", like)
    elif tab == "apps":
        st = request.args.get("status", ""); like = f"%{q.lower()}%"
        sql = f"SELECT {APP_COLS} FROM applications a JOIN users u ON u.id=a.user_id WHERE LOWER(u.first_name||' '||COALESCE(u.last_name,'')||' '||u.email||' '||a.ref||' '||a.field||' '||a.school) LIKE ?"
        args = [like]
        if st in STATUSES: sql += " AND a.status=?"; args.append(st)
        ctx.update(rows=many(sql + " ORDER BY a.created_at DESC LIMIT 200", *args), st=st)
    elif tab == "news": ctx["rows"] = many("SELECT * FROM announcements ORDER BY pinned DESC, created_at DESC")
    elif tab == "inbox": ctx["rows"] = many("SELECT * FROM messages ORDER BY created_at DESC LIMIT 200")
    elif tab == "settings":
        dflt = check_password_hash(one("SELECT password_hash FROM admins WHERE id=?", session["aid"])["password_hash"], "bixtech26")
        ctx["logs"] = many("SELECT * FROM activity ORDER BY created_at DESC, id DESC LIMIT 30")
        ctx["checks"] = [("Database (Neon)", USE_PG, "Connected to Postgres." if USE_PG else "Not set: add DATABASE_URL, or accounts are lost on restart."),
            ("Email sending (Brevo)", bool(BREVO_API_KEY), "Key found. Use the test button below." if BREVO_API_KEY else "Not set: add BREVO_API_KEY. Students will not receive emails."),
            ("Google sign-in", bool(google), "Active." if google else "Not set: add GOOGLE_CLIENT_ID and GOOGLE_CLIENT_SECRET."),
            ("Google Search Console tag", bool(GSV), "Set." if GSV else "Optional: add GOOGLE_SITE_VERIFICATION."),
            ("Secret key", bool(os.environ.get("SECRET_KEY")), "Set." if os.environ.get("SECRET_KEY") else "Not set: add SECRET_KEY, or logins reset on every restart."),
            ("Admin password changed", not dflt, "Changed." if not dflt else "Still the default: change it below.")]
    return render_template("admin.html", **ctx)
@app.route("/admin/apps/<int:i>/status", methods=["POST"])
@admin_required
def admin_status(i):
    a = one("SELECT id,user_id,ref,status FROM applications WHERE id=?", i); new = request.form.get("status")
    if not a or new not in STATUSES: abort(400)
    fb = request.form.get("feedback", "").strip()[:1000]
    run("UPDATE applications SET status=?,feedback=?,updated_at=? WHERE id=?", new, fb, now(), i)
    run("INSERT INTO status_history(app_id,old,new,admin,created_at) VALUES(?,?,?,?,?)", i, a["status"], new, session["aname"], now())
    if new != a["status"] or fb:
        notify(a["user_id"], "Application update", f"Your application {a['ref']} is now {new}")
        u = one("SELECT email,lang FROM users WHERE id=?", a["user_id"])
        ul = u["lang"] or "en"; mail_to(u["email"], "BIXTECH application update", "Application update", ["Your application {ref} is now: {status}."] + (["Message from the team: {fb}"] if fb else []), ("Open my dashboard", url_for("dashboard", _external=True)), ul, ref=a["ref"], status=t(new, ul), fb=fb)
    log("Application status", f"{a['ref']}: {a['status']} -> {new}"); flash("Application updated and the student was notified.")
    return redirect(request.referrer or url_for("admin", tab="apps"))
@app.route("/admin/apps/<int:i>/delete", methods=["POST"])
@admin_required
def admin_app_delete(i):
    run("DELETE FROM applications WHERE id=?", i); log("Application deleted", str(i)); return redirect(url_for("admin", tab="apps"))
@app.route("/admin/students/<int:i>/delete", methods=["POST"])
@admin_required
def admin_student_delete(i):
    for t in ("applications", "notifications"): run(f"DELETE FROM {t} WHERE user_id=?", i)
    run("DELETE FROM users WHERE id=?", i); log("Student removed", str(i)); return redirect(url_for("admin", tab="students"))
@app.route("/admin/news", methods=["POST"])
@admin_required
def admin_news_add():
    f = request.form; t, b = f.get("title", "").strip()[:120], f.get("body", "").strip()[:2000]   # note: t is the title here
    cat = f.get("category") if f.get("category") in CATS else "Other"; link = f.get("link", "").strip()[:300]
    if link and not link.startswith(("http://", "https://")): link = ""
    if not (t and b): flash("Add a title and a message."); return redirect(url_for("admin", tab="news"))
    nid = db().execute("INSERT INTO announcements(title,body,pinned,created_at,category,deadline,link) VALUES(?,?,?,?,?,?,?) RETURNING id",
                       (t, b, 1 if f.get("pinned") else 0, now(), cat, f.get("deadline", "")[:10], link)).fetchone()["id"]; db().commit()
    run("INSERT INTO notifications(user_id,kind,title,created_at,is_read) SELECT id,'Announcement',?,?,0 FROM users", t, now())
    log("News published", t); msg = "Published. Students can see it now."
    if f.get("email_all"):
        people = [(r["email"], r["lang"] or "en") for r in many("SELECT email,lang FROM users ORDER BY id")][:250]   # free Brevo plan: 300 emails per day
        lines = [t, b[:300]] + ([f"Deadline: {f['deadline']}"] if f.get("deadline") else [])
        pack = {}
        for lg in ("en", "fr"):
            ls = [t, b[:300]] + ([f"{t_('Deadline', lg)}: {f['deadline']}"] if f.get("deadline") else [])
            pack[lg] = (t_("New at BIXTECH: {title}", lg).format(title=t), "\n".join(ls), mail_html(t, ls, (t_("Read more", lg), url_for("news_item", i=nid, _external=True)), lg))
        def blast():
            for em, lg in people: send_email(em, pack[lg][0], pack[lg][1], pack[lg][2]); time.sleep(0.3)
        threading.Thread(target=blast, daemon=True).start(); msg += f" Emails are being sent to {len(people)} students."
    flash(msg); return redirect(url_for("admin", tab="news"))
@app.route("/admin/test-email", methods=["POST"])
@admin_required
def admin_test_email():
    to = settings()["email"]
    ok, why = send_email(to, "BIXTECH test email", "This is a test email from your BIXTECH website. If you can read it, student emails work.", mail_html("Test email", ["This is a test email from your BIXTECH website.", "If you can read it, student emails work."]))
    flash(f"Test email accepted by Brevo and sent to {to}. Check the inbox and the spam folder." if ok else f"Email failed: {why}"); return redirect(url_for("admin", tab="settings"))
@app.route("/admin/news/<int:i>/<act>", methods=["POST"])
@admin_required
def admin_news_act(i, act):
    if act == "delete": run("DELETE FROM announcements WHERE id=?", i)
    elif act == "pin": run("UPDATE announcements SET pinned=1-COALESCE(pinned,0) WHERE id=?", i)
    else: abort(404)
    log("News " + act, str(i)); return redirect(url_for("admin", tab="news"))
@app.route("/admin/inbox/<int:i>/<act>", methods=["POST"])
@admin_required
def admin_inbox_act(i, act):
    if act == "read": run("UPDATE messages SET is_read=1 WHERE id=?", i)
    elif act == "delete": run("DELETE FROM messages WHERE id=?", i)
    else: abort(404)
    return redirect(url_for("admin", tab="inbox"))
@app.route("/admin/settings", methods=["POST"])
@admin_required
def admin_settings():
    f = request.form; wa = re.sub(r"\D", "", f.get("wa", "")) or DEFAULTS["wa"]; em = f.get("email", "").strip()
    if not valid_email(em): flash("Enter a valid support email."); return redirect(url_for("admin", tab="settings"))
    for k, v in {"open": "1" if f.get("open") else "0", "deadline": f.get("deadline", "")[:10], "banner_on": "1" if f.get("banner_on") else "0",
                 "banner": f.get("banner", "").strip()[:200], "wa": wa, "email": em}.items():
        run("INSERT INTO settings(k,v) VALUES(?,?) ON CONFLICT(k) DO UPDATE SET v=excluded.v", k, v)
    log("Settings saved"); flash("Settings saved."); return redirect(url_for("admin", tab="settings"))
@app.route("/admin/password", methods=["POST"])
@admin_required
def admin_password():
    f = request.form; a = one("SELECT * FROM admins WHERE id=?", session["aid"])
    if not check_password_hash(a["password_hash"], f.get("current", "")): flash("Current password is incorrect.")
    elif len(f.get("new", "")) < 8 or f.get("new") != f.get("again"): flash("Use at least 8 characters, and type the same password twice.")
    else: run("UPDATE admins SET password_hash=? WHERE id=?", generate_password_hash(f["new"]), a["id"]); log("Admin password changed"); flash("Password changed.")
    return redirect(url_for("admin", tab="settings"))
@app.route("/admin/export/<kind>.csv")
@admin_required
def admin_export(kind):
    if kind == "apps": rows = many(f"SELECT {APP_COLS} FROM applications a JOIN users u ON u.id=a.user_id ORDER BY a.created_at DESC"); cols = ["ref", "first_name", "last_name", "email", "phone", "school", "level", "field", "duration", "status", "created_at"]
    elif kind == "students": rows = many("SELECT first_name,last_name,email,phone,created_at FROM users ORDER BY created_at DESC"); cols = ["first_name", "last_name", "email", "phone", "created_at"]
    else: abort(404)
    out = io.StringIO(); w = csv.writer(out); w.writerow(cols)
    for r in rows: w.writerow([("'" + str(r[c]) if str(r[c] or "")[:1] in "=+-@" else (r[c] if c != "created_at" else _dt(r[c]))) if r[c] is not None else "" for c in cols])
    log("Export", kind); return Response(out.getvalue(), mimetype="text/csv", headers={"Content-Disposition": f"attachment; filename=bixtech-{kind}.csv"})

init_db()
if __name__ == "__main__":
    app.run(debug=not PRODUCTION, port=int(os.environ.get("PORT", 5000)))
