"""Login system: hashed admin credential, signed sessions, brute-force lockout."""
import json, os, re, secrets, threading, time
import requests
from flask import jsonify, redirect, request, session, send_from_directory
from werkzeug.security import check_password_hash, generate_password_hash

BASE = os.environ.get("DATA_DIR") or os.path.dirname(os.path.abspath(__file__))
os.makedirs(BASE, exist_ok=True)
DATA = os.path.join(BASE, "auth_data.json")
CRED_FILE = os.path.join(BASE, "admin_credentials.txt")
PUBLIC = {"/login", "/api/login", "/favicon.ico"}

def load():
    env_pw = os.environ.get("ADMIN_PASSWORD")
    if os.path.exists(DATA):
        d = json.load(open(DATA, encoding="utf8"))
    else:
        pw = env_pw or secrets.token_urlsafe(12)
        d = {"secret": secrets.token_hex(32), "users": {"admin": {"hash": generate_password_hash(pw), "role": "admin", "created": time.time()}}}
        if not env_pw:
            msg = "Live Stock Analyzer - admin credentials (generated %s)" % time.strftime("%Y-%m-%d %H:%M")
            msg += chr(10) * 2 + "Username: admin" + chr(10) + "Password: " + pw + chr(10) * 2
            msg += "Change the password after first login (top bar > Password), then delete this file." + chr(10)
            open(CRED_FILE, "w", encoding="utf8").write(msg)
            print("=" * 50); print("ADMIN CREDENTIALS GENERATED"); print("  username: admin"); print("  password:", pw); print("=" * 50)
    if os.environ.get("SECRET_KEY"): d["secret"] = os.environ["SECRET_KEY"]
    if os.environ.get("USERS_JSON"):  # persistent users: restored from an environment variable on every boot
        try:
            for n, u in json.loads(os.environ["USERS_JSON"]).items():
                if n != "admin" and isinstance(u, dict) and u.get("hash"): d["users"][n] = {"hash": u["hash"], "role": u.get("role", "user"), "created": u.get("created", time.time())}
        except Exception as e: print("USERS_JSON ignored:", e)
    if env_pw:  # deployment: the ADMIN_PASSWORD secret always defines the admin login
        d["users"]["admin"] = {**d["users"].get("admin", {}), "hash": generate_password_hash(env_pw), "role": "admin", "created": d["users"].get("admin", {}).get("created", time.time())}
    json.dump(d, open(DATA, "w", encoding="utf8"), indent=1)
    return d

def register(app):
    from werkzeug.middleware.proxy_fix import ProxyFix
    app.wsgi_app = ProxyFix(app.wsgi_app, x_for=1, x_proto=1, x_host=1)  # real client IP / https behind the host's proxy
    d = load(); app.secret_key = d["secret"]
    app.config.update(SESSION_COOKIE_HTTPONLY=True, SESSION_COOKIE_SAMESITE="Lax", SESSION_COOKIE_SECURE=bool(os.environ.get("HTTPS_ONLY")), PERMANENT_SESSION_LIFETIME=12 * 3600)
    fails = {}
    timer = {"t": None}
    def persist():
        """On Render's free plan files vanish on restart, so users are also written to the USERS_JSON env var
        through Render's API (needs RENDER_API_KEY + RENDER_SERVICE_ID). Debounced; Render restarts the service to apply it."""
        key, sid = os.environ.get("RENDER_API_KEY"), os.environ.get("RENDER_SERVICE_ID")
        if not (key and sid): return False
        def push():
            try:
                val = json.dumps({n: {"hash": u["hash"], "role": u["role"], "created": u.get("created")} for n, u in d["users"].items() if n != "admin"})
                r = requests.put(f"https://api.render.com/v1/services/{sid}/env-vars/USERS_JSON", headers={"Authorization": "Bearer " + key, "Content-Type": "application/json"}, json={"value": val}, timeout=20)
                print("persist users:", r.status_code)
            except Exception as e: print("persist users failed:", e)
        if timer["t"]: timer["t"].cancel()
        timer["t"] = threading.Timer(8, push); timer["t"].daemon = True; timer["t"].start(); return True
    def save():
        json.dump(d, open(DATA, "w", encoding="utf8"), indent=1); return persist()
    for n, u in d["users"].items(): u.setdefault("role", "admin" if n == "admin" else "user")
    role = lambda: d["users"].get(session.get("user"), {}).get("role")
    app.config["IS_ADMIN"] = lambda: role() == "admin"
    def admin_only():
        if role() != "admin": return jsonify(error="Admin access required"), 403

    @app.before_request
    def guard():
        if request.path in PUBLIC or session.get("user"): return
        if request.path.startswith("/api/"): return jsonify(error="Not authenticated"), 401
        return redirect("/login")

    @app.route("/login")
    def login_page(): return send_from_directory("static", "login.html")

    @app.route("/api/login", methods=["POST"])
    def login():
        ip = request.remote_addr; rec = fails.get(ip, [0, 0])
        if rec[0] >= 5 and time.time() < rec[1]:
            return jsonify(error=f"Too many attempts. Try again in {int(rec[1]-time.time())}s."), 429
        j = request.get_json(silent=True) or {}; u = d["users"].get(str(j.get("username", "")).strip().lower())
        if u and check_password_hash(u["hash"], str(j.get("password", ""))):
            fails.pop(ip, None); session.clear(); session.permanent = True; session["user"] = str(j["username"]).strip().lower()
            return jsonify(ok=True)
        rec[0] += 1; rec[1] = time.time() + 60; fails[ip] = rec
        return jsonify(error="Invalid username or password"), 401

    @app.route("/api/logout", methods=["POST"])
    def logout(): session.clear(); return jsonify(ok=True)

    @app.route("/api/me")
    def me(): return jsonify(user=session["user"], role=role())

    @app.route("/api/change-password", methods=["POST"])
    def chpw():
        j = request.get_json(silent=True) or {}; u = d["users"][session["user"]]
        if not check_password_hash(u["hash"], str(j.get("old", ""))): return jsonify(error="Current password is wrong"), 403
        new = str(j.get("new", ""))
        if len(new) < 8: return jsonify(error="New password must be at least 8 characters"), 400
        u["hash"] = generate_password_hash(new); save()
        if os.path.exists(CRED_FILE): os.remove(CRED_FILE)
        return jsonify(ok=True)

    @app.route("/api/users", methods=["GET"])
    def users_list():
        if (e := admin_only()): return e
        return jsonify([{"username": n, "role": u["role"], "created": u.get("created")} for n, u in d["users"].items()])

    @app.route("/api/users", methods=["POST"])
    def users_create():
        if (e := admin_only()): return e
        j = request.get_json(silent=True) or {}; n = str(j.get("username", "")).strip().lower(); pw = str(j.get("password", ""))
        r = j.get("role", "user")
        if not re.fullmatch(r"[a-z0-9_.@+-]{3,64}", n): return jsonify(error="Username must be 3-64 characters: letters, digits and . _ - @ + only (no spaces)"), 400
        if n in d["users"]: return jsonify(error="User already exists"), 409
        if len(pw) < 8: return jsonify(error="Password must be at least 8 characters"), 400
        if r not in ("admin", "user"): return jsonify(error="Invalid role"), 400
        d["users"][n] = {"hash": generate_password_hash(pw), "role": r, "created": time.time()}; p = save()
        return jsonify(ok=True, persisted=p)

    @app.route("/api/users/<name>", methods=["DELETE"])
    def users_delete(name):
        if (e := admin_only()): return e
        if name == session["user"]: return jsonify(error="You cannot delete your own account"), 400
        if name not in d["users"]: return jsonify(error="No such user"), 404
        del d["users"][name]; return jsonify(ok=True, persisted=save())

    @app.route("/api/users/<name>/password", methods=["POST"])
    def users_reset(name):
        if (e := admin_only()): return e
        pw = str((request.get_json(silent=True) or {}).get("password", ""))
        if name not in d["users"]: return jsonify(error="No such user"), 404
        if len(pw) < 8: return jsonify(error="Password must be at least 8 characters"), 400
        d["users"][name]["hash"] = generate_password_hash(pw); return jsonify(ok=True, persisted=save())
