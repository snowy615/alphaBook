from __future__ import annotations
import asyncio, os, datetime as dt, hashlib, hmac, html, logging, re, secrets, time
from typing import Dict, List, Optional

from fastapi import APIRouter, Depends, Request, Form, HTTPException, status
from fastapi.responses import RedirectResponse, JSONResponse
from fastapi.templating import Jinja2Templates
from fastapi.security import HTTPBearer, HTTPAuthorizationCredentials
from jose import jwt, JWTError
from firebase_admin import auth as fb_auth

# Import Firestore module
from app import db as db_module
from app import mailer
from app.models import User

# ----- config -----
log = logging.getLogger("auth")
SECRET_KEY = os.getenv("SECRET_KEY", "devsecret_change_me")
# The fallback is in this public repo: anyone could sign a session for any
# account with it. Cloud Run (K_SERVICE set) refuses to start without a real key.
if os.getenv("K_SERVICE") and SECRET_KEY in ("", "devsecret_change_me"):
    raise RuntimeError("SECRET_KEY must be set to a private value in production")
ALGORITHM = "HS256"
COOKIE_NAME = "__session"  # Firebase Hosting ONLY forwards cookies named __session
COOKIE_MAX_AGE = 60 * 60 * 24 * 7  # 7 days
BASE_URL = os.getenv("APP_BASE_URL", "https://alphabook.uk").rstrip("/")

# Cookie + Bearer support
http_bearer = HTTPBearer(auto_error=False)

# ----- exports for main.py -----
router = APIRouter()
templates = Jinja2Templates(directory="app/templates")

@router.get("/auth/config")
def auth_config():
    return {
        "apiKey": os.getenv("FIREBASE_API_KEY", ""),
        "authDomain": os.getenv("FIREBASE_AUTH_DOMAIN", ""),
        "projectId": os.getenv("FIREBASE_PROJECT_ID", ""),
        "storageBucket": os.getenv("FIREBASE_STORAGE_BUCKET", ""),
        "messagingSenderId": os.getenv("FIREBASE_MESSAGING_SENDER_ID", ""),
        "appId": os.getenv("FIREBASE_APP_ID", ""),
    }

# ----- helpers -----
# Removed hash_pw / verify_pw as we use Firebase Auth


async def _send_branded_verification_email(email: str, username: str) -> None:
    """
    A verification email that actually looks like it's from AlphaBook,
    instead of Firebase's default template (sender "project-<numbers>",
    a raw firebaseapp.com address) — which is exactly why it was landing
    in Junk. The link itself is still a Firebase-issued action link (that
    part isn't ours to restyle), but the email around it now carries our
    own logo, subject and copy, sent from the same SMTP account as every
    other AlphaBook email.

    Never raises — a failure here should not block account creation, the
    same reasoning as every other email in this app.
    """
    try:
        link = await asyncio.to_thread(
            fb_auth.generate_email_verification_link,
            email,
            fb_auth.ActionCodeSettings(url=f"{BASE_URL}/login?verified=1", handle_code_in_app=False),
        )
    except Exception:
        log.exception("auth: failed to generate a verification link for %s", email)
        return
    # Firebase issues the link on <project>.firebaseapp.com, a domain phishing
    # filters watch closely. Its action page is served on our own domain too
    # (Firebase Hosting answers /__/auth/action on every hosted domain), so
    # the link points there instead.
    link = re.sub(r"^https://[a-z0-9-]+\.(?:firebaseapp\.com|web\.app)/__/auth/action",
                  f"{BASE_URL}/__/auth/action", link)
    await mailer.send_email(
        to=email,
        subject="Confirm your email address for AlphaBook",
        title="Welcome to AlphaBook",
        body_html=(
            f"<p>Hi {html.escape(username)},</p>"
            f"<p>One last step: confirm this is your email address so we know where to reach you.</p>"
        ),
        cta_label="Verify my email",
        cta_url=link,
    )

def create_token(user_id: str, max_age: int = COOKIE_MAX_AGE, scope: Optional[str] = None) -> str:
    # user_id is the Firestore Document ID string
    exp = dt.datetime.utcnow() + dt.timedelta(seconds=max_age)
    claims = {"sub": user_id, "exp": exp}
    if scope:
        claims["scope"] = scope
    return jwt.encode(claims, SECRET_KEY, algorithm=ALGORITHM)


# Tokens pasted into a trading bot get shared and committed far more than
# cookies do, so they're not sign-ins: a "bot" token only works on the order
# and market endpoints a bot uses (current_bot_user), for a day.
BOT_SCOPE = "bot"
BOT_TOKEN_SECONDS = 24 * 60 * 60


def create_bot_token(user_id: str) -> str:
    return create_token(user_id, BOT_TOKEN_SECONDS, scope=BOT_SCOPE)

# One person, one account: when someone ended up with two (a Gmail and an
# Oxford sign-up, say), an admin merges them. The extra account's user doc
# gets ``merged_into`` = the main account's id, and every way in (a session,
# a password or Google sign-in, an emailed link) lands in the main account.
# Both logins keep working; nothing is deleted.
MAX_MERGE_HOPS = 3


async def resolve_account(uid: str):
    """The main account behind ``uid`` (itself unless it was merged into
    another) and its user data, or (uid, None) if there's no such user."""
    data = None
    for _ in range(MAX_MERGE_HOPS + 1):
        doc = await db_module.db.collection("users").document(uid).get()
        if not doc.exists:
            return uid, None
        data = doc.to_dict() or {}
        target = data.get("merged_into")
        if not target or target == uid:
            return uid, data
        uid = target
    return uid, data


async def get_user_from_token(token: str, scopes: tuple = ()) -> Optional[User]:
    """The account a token signs in as. A scoped token (a bot's) only counts
    where that scope is allowed."""
    try:
        data = jwt.decode(token, SECRET_KEY, algorithms=[ALGORITHM])
        uid = data.get("sub")
        if not uid: return None
    except JWTError as e:
        log.warning("JWT decode failed: %s", e)
        return None
    if data.get("scope") and data["scope"] not in scopes:
        return None
    
    uid, u_data = await resolve_account(uid)
    if u_data is not None:
        return User(id=uid, **u_data)
    return None

def _is_https(request: Request) -> bool:
    """Check if the original client connection is HTTPS (handles proxies)."""
    # Cloud Run/Firebase Hosting sets X-Forwarded-Proto
    proto = request.headers.get("x-forwarded-proto", request.url.scheme)
    return proto == "https"

def _make_redirect_with_cookie(request: Request, token: str, url: str = "/") -> RedirectResponse:
    # Use 303 for POST -> GET redirect
    resp = RedirectResponse(url=url, status_code=303)
    secure = _is_https(request)
    resp.set_cookie(
        COOKIE_NAME,
        token,
        httponly=True,
        secure=secure,
        samesite="lax",
        max_age=COOKIE_MAX_AGE,
        path="/",
    )
    return resp

# Who a token belongs to is remembered for USER_CACHE_SECONDS, so a request
# doesn't start by re-reading the account from the database (a round trip
# before anything else happens, on every click and every poll). One process
# serves the site and it makes every change to an account's standing
# (suspended, made admin, merged, deleted): each of those calls
# forget_users(), so the remembered copy is never behind on anything that
# matters. Only an edit made straight in the database waits out the timer.
USER_CACHE_SECONDS = 30
_user_cache: Dict[tuple, tuple] = {}
_poll_users = _user_cache            # older name, still used by tests


def forget_users() -> None:
    """Drop every remembered sign-in: the next request re-reads its account."""
    _user_cache.clear()


async def _user_from_request(request: Request, creds: Optional[HTTPAuthorizationCredentials],
                             scopes: tuple = ()) -> User:
    # 1) Cookie
    token = request.cookies.get(COOKIE_NAME)
    # 2) Bearer
    if not token and creds and creds.scheme.lower() == "bearer":
        token = creds.credentials
    if not token:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED)

    key = (token, scopes)
    now = time.monotonic()
    hit = _user_cache.get(key)
    if hit and now - hit[0] < USER_CACHE_SECONDS:
        return hit[1]

    user = await get_user_from_token(token, scopes)
    if not user:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED)

    # Check if user is blacklisted
    if user.is_blacklisted:
        raise HTTPException(status_code=403, detail="Account has been suspended")

    if len(_user_cache) > 5000:
        _user_cache.clear()
    _user_cache[key] = (now, user)
    return user


async def current_user(
    request: Request,
    creds: HTTPAuthorizationCredentials = Depends(http_bearer),
) -> User:
    """The signed-in account (a session cookie or a full sign-in token)."""
    return await _user_from_request(request, creds)


async def current_bot_user(
    request: Request,
    creds: HTTPAuthorizationCredentials = Depends(http_bearer),
) -> User:
    """Like current_user, and a bot's token works too: only for the
    endpoints a trading bot calls."""
    return await _user_from_request(request, creds, (BOT_SCOPE,))


POLL_USER_SECONDS = USER_CACHE_SECONDS


async def current_user_for_polling(
    request: Request,
    creds: HTTPAuthorizationCredentials = Depends(http_bearer),
) -> User:
    """The same as current_user (every sign-in is remembered briefly now);
    kept as its own name for the endpoints that are polled."""
    return await _user_from_request(request, creds)


current_user_cached = current_user_for_polling


# ----- one person, one account, one application -----
# The same student can reach us at a Gmail, a college address and a central
# abcd1234@ox.ac.uk one, and has more than once made a second account and
# started a second application. An Oxford email already on an application
# belongs to that application's account: it can't be used to sign up again or
# to apply again from another account. The refusal names the existing account
# only masked, since at that point nobody has proven they own the Oxford email,
# and points to the emailed sign-in link, which goes to that inbox.

def mask_email(addr: str) -> str:
    """"s***********8@gmail.com": enough to recognise your own address,
    not enough to learn someone else's."""
    local, _, domain = (addr or "").partition("@")
    if not domain:
        return "another address"
    shown = local[0] + "*" * max(len(local) - 2, 1) + (local[-1] if len(local) > 1 else "")
    return f"{shown}@{domain}"


async def account_hint(uid: str) -> str:
    """How that account signs in, e.g. "Google sign-in, s***8@gmail.com"."""
    try:
        fb_user = await asyncio.to_thread(fb_auth.get_user, uid)
        email = fb_user.email or ""
        google = any(p.provider_id == "google.com" for p in (fb_user.provider_data or []))
    except Exception:
        doc = await db_module.db.collection("users").document(uid).get()
        email, google = ((doc.to_dict() or {}).get("email") or "") if doc.exists else "", False
    return f"{'Google sign-in' if google else 'email and password'}, {mask_email(email)}"


async def application_using_email(email: str, exclude_uid: Optional[str] = None) -> Optional[str]:
    """The user id of another account whose application has ``email`` as
    its Oxford email, if there is one."""
    email = (email or "").strip()
    if not email:
        return None
    for v in {email, email.lower()}:
        for d in await db_module.db.collection("applications").where("oxford_email", "==", v).get():
            # An address nobody has proven (the code was never entered) holds
            # nothing: otherwise typing a classmate's email would lock them out.
            if d.id != exclude_uid and (d.to_dict() or {}).get("oxford_email_verified") is not False:
                return d.id
    return None


def already_linked_message(hint: str) -> str:
    return (f"This email is already linked to an AlphaBook account that has an application "
            f"({hint}). Sign in with that account instead. If you're not sure how, use "
            f"\"Email me a sign-in link\" on the sign-in page with this email.")


# ----- HTML forms -----
@router.get("/signup", include_in_schema=False)
def signup_form(request: Request):
    return templates.TemplateResponse("signup.html", {"request": request, "error": None})

async def _discard_fresh_firebase_user(uid: str) -> None:
    """Remove a Firebase login made moments ago that we're refusing, so the
    email isn't left half-registered. Older logins are left alone: an
    account that has existed a while isn't ours to delete here."""
    try:
        fb_user = await asyncio.to_thread(fb_auth.get_user, uid)
        created = dt.datetime.fromtimestamp(fb_user.user_metadata.creation_timestamp / 1000, dt.timezone.utc)
        if dt.datetime.now(dt.timezone.utc) - created < dt.timedelta(minutes=15):
            await asyncio.to_thread(fb_auth.delete_user, uid)
    except Exception:
        log.warning("auth: couldn't discard refused sign-up %s", uid)


USERNAME_MAX = 30


def clean_username(raw: Optional[str]) -> str:
    """A username with anything but letters, digits, spaces and _ . - taken
    out, spaces collapsed, at most USERNAME_MAX characters."""
    kept = re.sub(r"[^\w .-]", "", raw or "")
    return " ".join(kept.split())[:USERNAME_MAX].strip()


@router.post("/auth/firebase", include_in_schema=False)
async def auth_firebase(request: Request, id_token: str = Form(...), username: str = Form(None)):
    """
    Unified endpoint to handle Firebase login/signup.
    Receives an ID Token from the client.
    Verifies it with Firebase Admin.
    Finds or creates a User in Firestore.
    Sets a session cookie.
    """
    # Only our own sign-in pages post here: another site can't sign a
    # visitor into the attacker's account (login CSRF).
    if not _from_own_page(request):
        return JSONResponse({"status": "error", "message": "Sign in from alphabook.uk."}, status_code=403)
    try:
        # check_revoked: a disabled or signed-out-everywhere Firebase account doesn't get in.
        decoded_token = fb_auth.verify_id_token(id_token, check_revoked=True)
        firebase_uid = decoded_token['uid']
        email = decoded_token.get('email', '')
        email_verified = bool(decoded_token.get('email_verified'))
        
        # Check if user exists by firebase_uid
        # We need to query because we don't know the internal ID yet (unless we use firebase_uid as internal ID)
        # Using firebase_uid as Document ID is simpler and cleaner.
        
        doc_ref = db_module.db.collection("users").document(firebase_uid)
        doc = await doc_ref.get()
        
        user = None

        if doc.exists and (doc.to_dict() or {}).get("merged_into"):
            main_uid, main_data = await resolve_account(firebase_uid)
            user = User(id=main_uid, **(main_data or {}))
        elif doc.exists:
            data = doc.to_dict()
            user = User(id=doc.id, **data)
            # Accounts created before the recruiter directory have no email
            # stored; backfill it from the verified token on next sign-in.
            if email and not data.get("email"):
                await doc_ref.update({"email": email})
                user.email = email
        else:
            # First time logic (Signup). An email that's already the Oxford
            # email on someone's application is that person's: send them to
            # the account they applied with rather than starting a second.
            taken_by = await application_using_email(email) if email else None
            if taken_by and taken_by != firebase_uid:
                await _discard_fresh_firebase_user(firebase_uid)
                return JSONResponse({"status": "linked", "message": already_linked_message(
                    await account_hint(taken_by))}, status_code=409)

            if not username:
                # Fallback: use email part or random
                username = email.split('@')[0] if email else f"user_{firebase_uid[:6]}"
            # Usernames are shown to other players all over the site: letters,
            # digits, spaces and _ . - only, so a name can never carry markup.
            username = clean_username(username) or f"user_{firebase_uid[:6]}"
            
            # Check username uniqueness
            # Firestore query for username
            q = db_module.db.collection("users").where("username", "==", username).limit(1)
            existing_docs = await q.get()
            if existing_docs:
                 return JSONResponse({"status": "error", "message": "Username already taken"}, status_code=400)

            user = User(
                id=firebase_uid, # Use firebase_uid as Firestore ID
                username=username,
                firebase_uid=firebase_uid, # explicit field too
                email=email or None,
                balance=10000.0,
                is_admin=False,
                is_blacklisted=False
            )
            # Create user
            # exclude id from dump if we rely on doc id, but pydantic model includes it.
            # to_dict helper?
            user_dict = user.model_dump(exclude={"id"})
            # convert datetime to simple timestamp/server timestamp if needed, but firestore handles datetime ok-ish
            # Explicitly set document ID to firebase_uid
            await db_module.db.collection("users").document(firebase_uid).set(user_dict)
            log.info(f"Created new user: {username} ({firebase_uid})")
            # User created successfully

            # Only for accounts that actually need it — a Google sign-in
            # arrives with email_verified already true, so this only fires
            # for a fresh email/password signup.
            if email and not email_verified:
                await _send_branded_verification_email(email, username)
                await _note_verification_sent(firebase_uid)

        # The account exists (and, for a fresh signup, its verification email
        # has just gone out) — but nobody gets a session until Firebase
        # reports the address as verified. Signing in again later with a
        # freshly-issued token (post-verification) picks up email_verified
        # true and sails through this check normally.
        if not email or not email_verified:
            # How long until "Resend" may be pressed: a minute after the last
            # verification email, and straight away if there's been none lately.
            sent_doc = await db_module.db.collection("users").document(firebase_uid).get()
            sent_at = (sent_doc.to_dict() or {}).get("verification_sent_at") if sent_doc.exists else None
            return JSONResponse({
                "status": "unverified",
                "message": "Check your inbox (and your spam/junk folder) to verify your email before continuing.",
                "resend_wait": _verification_wait(sent_at),
            }, status_code=403)

        # Create session
        token = create_token(user.id) # user.id is firebase_uid
        
        response = JSONResponse({"status": "ok", "redirect": "/"})
        secure = _is_https(request)
        response.set_cookie(
            COOKIE_NAME,
            token,
            httponly=True,
            secure=secure,
            samesite="lax",
            max_age=COOKIE_MAX_AGE,
            path="/",
        )
        return response

    except Exception:
        log.exception("Firebase auth failed")
        return JSONResponse({"status": "error", "message": "Sign-in failed. Please try again."}, status_code=401)


FIREBASE_PASSWORD_URL = "https://identitytoolkit.googleapis.com/v1/accounts:signInWithPassword"


async def _firebase_password_ok(email: str, password: str) -> bool:
    """Whether Firebase accepts this email and password (nothing is kept)."""
    key = os.getenv("FIREBASE_API_KEY", "")
    if not key or not password:
        return False
    import httpx
    try:
        async with httpx.AsyncClient(timeout=10) as client:
            r = await client.post(FIREBASE_PASSWORD_URL, params={"key": key},
                                  json={"email": email, "password": password, "returnSecureToken": False})
        return r.status_code == 200
    except httpx.HTTPError:
        log.warning("auth: couldn't reach Firebase to check a username sign-in")
        return False


@router.post("/auth/resolve-username", include_in_schema=False)
async def resolve_username(request: Request, username: str = Form(...), password: str = Form("")):
    """
    Firebase signs in by email, not username — this looks up the email
    behind a username so the login page can run a username-typed login
    through the exact same Firebase flow as an email-typed one, instead of
    the separate (admin-only) direct-login path.

    The email is only handed back once the password for that username checks
    out with Firebase, so usernames (public on the leaderboard) can't be
    turned into email addresses. Wrong guesses are throttled. Not found,
    no email and a wrong password all get the same answer.
    """
    who = _client_ip(request)
    async with _limit_lock("username_login"):
        await _throttle("username_login", who, per_person=10, overall=300)
        q = db_module.db.collection("users").where("username", "==", username).limit(1)
        docs = await q.get()
        email = (docs[0].to_dict() or {}).get("email") if docs else None
        if not email or not await _firebase_password_ok(email, password):
            await _record_failure("username_login", who)
            return JSONResponse({"status": "error", "message": "Invalid credentials"}, status_code=404)
    return JSONResponse({"status": "ok", "email": email})


# One verification email a minute: resending in a burst doesn't make the
# first one arrive sooner, and a burst of identical emails is what gets a
# sender filtered.
VERIFICATION_RESEND_SECONDS = 60


def _verification_wait(sent_at) -> int:
    """Seconds left before another verification email may go out (0 = now)."""
    if not sent_at:
        return 0
    if isinstance(sent_at, dt.datetime) and sent_at.tzinfo is None:
        sent_at = sent_at.replace(tzinfo=dt.timezone.utc)
    left = VERIFICATION_RESEND_SECONDS - (dt.datetime.now(dt.timezone.utc) - sent_at).total_seconds()
    return int(left) + 1 if left > 0 else 0


async def _note_verification_sent(uid: str) -> None:
    try:
        await db_module.db.collection("users").document(uid).update(
            {"verification_sent_at": dt.datetime.now(dt.timezone.utc)})
    except Exception:
        log.warning("auth: couldn't record the verification email time for %s", uid)


@router.post("/auth/resend-verification", include_in_schema=False)
async def resend_verification(id_token: str = Form(...)):
    """Re-sends the branded verification email — the account itself proves
    who's asking, via the same Firebase ID token used everywhere else,
    since a stuck-in-junk email is exactly the situation this exists for."""
    try:
        decoded_token = fb_auth.verify_id_token(id_token)
    except Exception:
        return JSONResponse({"status": "error", "message": "Invalid session — please sign in again"}, status_code=401)

    email = decoded_token.get("email")
    if not email:
        return JSONResponse({"status": "error", "message": "This account has no email on file"}, status_code=400)
    if decoded_token.get("email_verified"):
        return JSONResponse({"status": "ok", "message": "Already verified"})

    doc = await db_module.db.collection("users").document(decoded_token["uid"]).get()
    data = (doc.to_dict() or {}) if doc.exists else {}
    wait = _verification_wait(data.get("verification_sent_at"))
    if wait:
        return JSONResponse({"status": "wait", "wait": wait,
                             "message": f"Wait {wait}s before asking for another email"}, status_code=429)
    username = data.get("username") or email.split("@")[0]
    await _send_branded_verification_email(email, username)
    await _note_verification_sent(decoded_token["uid"])
    return JSONResponse({"status": "ok", "message": "Verification email sent", "wait": VERIFICATION_RESEND_SECONDS})


# ----- Direct admin login (no Firebase) -----
ADMIN_USERNAME = os.getenv("ADMIN_USERNAME", "admin")
# No default: this repo is public, so any fallback here is a password anyone
# can read. Unset means direct admin login is simply off.
ADMIN_PASSWORD = os.getenv("ADMIN_PASSWORD", "")
ADMIN_UID = "admin_user_id"  # Must match the UID used in main.py startup

@router.post("/auth/direct", include_in_schema=False)
async def direct_login(request: Request, username: str = Form(...), password: str = Form(...)):
    """Direct username/password login – used for admin access from the normal login page."""
    try:
        ok = await check_password("admin", _client_ip(request), password, ADMIN_PASSWORD,
                                  per_person=5, overall=20)
    except HTTPException as e:
        return JSONResponse({"status": "error", "message": e.detail}, status_code=e.status_code)
    if not ok or not hmac.compare_digest(username.encode(), ADMIN_USERNAME.encode()):
        return JSONResponse({"status": "error", "message": "Invalid credentials"}, status_code=401)

    # Ensure admin user doc exists in Firestore
    doc_ref = db_module.db.collection("users").document(ADMIN_UID)
    doc = await doc_ref.get()
    if not doc.exists:
        from app.models import User as UserModel
        admin_user = UserModel(
            id=ADMIN_UID,
            username="admin",
            balance=10000.0,
            is_admin=True,
            is_blacklisted=False,
            firebase_uid=ADMIN_UID,
        )
        await doc_ref.set(admin_user.model_dump(exclude={"id"}))

    token = create_token(ADMIN_UID)
    response = JSONResponse({"status": "ok", "redirect": "/"})
    secure = _is_https(request)
    response.set_cookie(
        COOKIE_NAME,
        token,
        httponly=True,
        secure=secure,
        samesite="lax",
        max_age=COOKIE_MAX_AGE,
        path="/",
    )
    return response


@router.get("/login", include_in_schema=False)
def login_form(request: Request):
    return templates.TemplateResponse("login.html", {"request": request, "error": None})


# ----- emailed sign-in links -----
# A way in that doesn't depend on how the account was made or which browser
# it's opened in: Google sign-in fails inside some mail apps' browsers, and
# people often try the Oxford address their emails arrive at when the account
# itself is a Gmail. Typing either address emails a one-time link to it, and
# being able to open that inbox is the proof. Only addresses we already trust
# get one: an account's own sign-in email, or an Oxford email on an
# application that wasn't left unconfirmed (confirmed with an emailed code,
# or from before that check existed).
#
# It is a way back in, never a way past the checks: only accounts that have
# already passed verification (Google, or a verified password sign-up) get a
# link, and signing in by link verifies nothing. A fresh or throwaway account
# still has to verify its email the normal way, and an application still can't
# move past the CV step until its Oxford email is confirmed by code.
LOGIN_LINKS = "login_links"
LOGIN_LINK_REQUESTS = "login_link_requests"
LOGIN_LINK_TTL = dt.timedelta(minutes=30)
LOGIN_LINK_COOLDOWN = dt.timedelta(seconds=60)
LOGIN_LINKS_PER_DAY = 5         # per address
LOGIN_LINK_REQUESTS_PER_HOUR = 20   # per connection (IP), across all addresses
LOGIN_LINK_SENT = ("If that email belongs to an AlphaBook account, a sign-in link is on its way. "
                   "Check your inbox (and junk folder); the link works once, for 30 minutes.")


def _now() -> dt.datetime:
    return dt.datetime.now(dt.timezone.utc)


def _as_utc(value) -> Optional[dt.datetime]:
    if not isinstance(value, dt.datetime):
        return None
    return value if value.tzinfo else value.replace(tzinfo=dt.timezone.utc)


def safe_next(path: Optional[str]) -> str:
    """A same-site path to land on after signing in, or "/". Anything that
    could point off-site ("//evil.com", "https://...", backslashes) is refused."""
    path = (path or "").strip()
    if not path.startswith("/") or path.startswith("//") or "\\" in path:
        return "/"
    return path


def _hash(value: str) -> str:
    return hashlib.sha256(value.encode()).hexdigest()


async def _verified_firebase_user(uid: str) -> bool:
    """Whether this account has passed verification: a Firebase user that
    isn't disabled and whose sign-in email is verified (always so for Google)."""
    try:
        fb_user = await asyncio.to_thread(fb_auth.get_user, uid)
    except Exception:
        return False
    return bool(fb_user.email_verified) and not fb_user.disabled


async def _accounts_for_email(email: str) -> Dict[str, Dict]:
    """Every account this address may sign in to, by user id: accounts whose
    sign-in email it is, and accounts whose application has it as a
    code-confirmed Oxford email. Suspended accounts, disabled ones and any
    that haven't verified their sign-in email are left out."""
    variants = {email, email.lower()}
    found: Dict[str, Dict] = {}
    for v in variants:
        for d in await db_module.db.collection("users").where("email", "==", v).get():
            found[d.id] = {**(d.to_dict() or {}), "_via": "account"}
    for v in variants:
        for d in await db_module.db.collection("applications").where("oxford_email", "==", v).get():
            a = d.to_dict() or {}
            # Applications from before the code check have no flag either way and
            # were reviewed as they are; only one explicitly unconfirmed is out.
            if a.get("oxford_email_verified") is False or d.id in found:
                continue
            udoc = await db_module.db.collection("users").document(d.id).get()
            if udoc.exists:
                found[d.id] = {**(udoc.to_dict() or {}), "_via": "oxford"}
    out: Dict[str, Dict] = {}
    for uid, u in found.items():
        main_uid, main = await resolve_account(uid)
        if main_uid in out or main is None or main.get("is_blacklisted"):
            continue
        # The session it leads to is the main account's, so that's the one
        # that has to have passed verification.
        if await _verified_firebase_user(main_uid):
            out[main_uid] = {**main, "_via": u["_via"]}
    return out


def _client_ip(request: Request) -> str:
    """The visitor's address: Firebase Hosting and Cloud Run put the original
    client first in X-Forwarded-For."""
    forwarded = request.headers.get("x-forwarded-for", "")
    client = getattr(request, "client", None)
    return forwarded.split(",")[0].strip() or (client.host if client else "") or "unknown"


async def _within_limit(doc_id: str, window: dt.timedelta, limit: int, min_gap: Optional[dt.timedelta] = None) -> bool:
    """Record one use against ``doc_id`` if it's under ``limit`` uses in the
    last ``window`` (and at least ``min_gap`` after the previous one)."""
    async with _limit_lock("link_" + doc_id):
        ref = db_module.db.collection(LOGIN_LINK_REQUESTS).document(doc_id)
        doc = await ref.get()
        now = _now()
        times = [t for t in ((doc.to_dict() or {}).get("times") or []) if _as_utc(t) and now - _as_utc(t) < window] \
            if doc.exists else []
        if len(times) >= limit or (min_gap and times and now - max(_as_utc(t) for t in times) < min_gap):
            return False
        await ref.set({"times": times + [now], "expire_at": now + window})   # expire_at: Firestore TTL
        return True


# ── Shared passwords: throttled ─────────────────────────────────────────────
# The admin login, the Analyst/Bootcamp membership passwords and the
# interview assessment's access code are short shared secrets. Wrong guesses
# are counted per person (or per connection, before sign-in) and across
# everyone, so they can't be brute-forced however many accounts or addresses
# are used: past either limit, every guess is refused until the window passes.
PASSWORD_ATTEMPTS = "password_attempts"
PASSWORD_WINDOW = dt.timedelta(minutes=15)


# Counting is check-then-write, so parallel requests could all read "under
# the limit" before any is counted. One process serves the site (Cloud Run
# max-instances 1), so a lock per kind of check makes every guess count.
_limit_locks: Dict[str, asyncio.Lock] = {}


def _limit_lock(key: str) -> asyncio.Lock:
    if len(_limit_locks) > 5000:
        for k in [k for k, lock in _limit_locks.items() if not lock.locked()]:
            del _limit_locks[k]
    return _limit_locks.setdefault(key, asyncio.Lock())


async def _recent_failures(doc_id: str) -> List[dt.datetime]:
    doc = await db_module.db.collection(PASSWORD_ATTEMPTS).document(doc_id).get()
    now = _now()
    return [t for t in ((doc.to_dict() or {}).get("times") or [])
            if _as_utc(t) and now - _as_utc(t) < PASSWORD_WINDOW] if doc.exists else []


def _attempt_keys(kind: str, who: str, per_person: int, overall: int) -> List[tuple]:
    return [(f"{kind}__all", overall)] + ([(f"{kind}_{_hash(who)}", per_person)] if who else [])


async def _throttle(kind: str, who: str, *, per_person: int = 5, overall: int = 30) -> None:
    """Raise 429 if ``who``, or everyone together, has had too many wrong
    guesses at ``kind`` in the last PASSWORD_WINDOW."""
    for key, limit in _attempt_keys(kind, who, per_person, overall):
        if len(await _recent_failures(key)) >= limit:
            raise HTTPException(429, "Too many wrong attempts. Try again in 15 minutes.")


async def _record_failure(kind: str, who: str) -> None:
    for key, _ in _attempt_keys(kind, who, 0, 0):
        recent = await _recent_failures(key)
        await db_module.db.collection(PASSWORD_ATTEMPTS).document(key).set(
            {"times": recent + [_now()], "expire_at": _now() + PASSWORD_WINDOW})   # expire_at: Firestore TTL


async def check_password(kind: str, who: str, given: Optional[str], expected: str, *,
                         per_person: int = 5, overall: int = 30) -> bool:
    """Whether ``given`` is the shared password ``expected``, compared in
    constant time. Raises 429 once there have been too many wrong guesses
    from ``who`` or from everyone for this ``kind``; an unset password
    never matches."""
    async with _limit_lock(kind):
        await _throttle(kind, who, per_person=per_person, overall=overall)
        if expected and hmac.compare_digest((given or "").strip().encode(), expected.encode()):
            return True
        await _record_failure(kind, who)
        return False


@router.post("/auth/email-link", include_in_schema=False)
async def request_email_link(request: Request, email: str = Form(...), next: str = Form("/")):
    """Email a one-time sign-in link to ``email``, if it's an address on file.

    The reply is the same whether or not anything was sent, so this can't be
    used to find out who has an account. Limits: one send per address per
    minute and LOGIN_LINKS_PER_DAY a day, and LOGIN_LINK_REQUESTS_PER_HOUR
    requests an hour from one connection, so it can't be used to flood inboxes."""
    email = (email or "").strip()
    if "@" not in email or len(email) > 254:
        return JSONResponse({"status": "error", "message": "Enter the email address you use with AlphaBook."},
                            status_code=400)
    if not await _within_limit("ip_" + _hash(_client_ip(request)), dt.timedelta(hours=1),
                               LOGIN_LINK_REQUESTS_PER_HOUR):
        return JSONResponse({"status": "error", "message": "Too many sign-in link requests. Try again later."},
                            status_code=429)

    accounts = await _accounts_for_email(email)
    if not accounts:
        return JSONResponse({"status": "ok", "message": LOGIN_LINK_SENT})
    if not await _within_limit("email_" + _hash(email.lower()), dt.timedelta(days=1),
                               LOGIN_LINKS_PER_DAY, min_gap=LOGIN_LINK_COOLDOWN):
        return JSONResponse({"status": "ok", "message": LOGIN_LINK_SENT})

    nxt = safe_next(next)
    links: List[tuple] = []
    for uid, u in accounts.items():
        url = await _store_link(uid, email, nxt, LOGIN_LINK_TTL, u["_via"])
        label = u.get("username") or u.get("email") or "your account"
        links.append((url, label, u.get("email") or ""))

    if len(links) == 1:
        body = ("<p>Use the button below to sign in to AlphaBook. The link works once and expires in "
                "30 minutes.</p><p>If you didn't ask for this, you can ignore this email.</p>")
        cta_label, cta_url = "Sign in to AlphaBook", links[0][0]
    else:
        items = "".join(
            f'<li><a href="{html.escape(url)}">Sign in as {html.escape(label)}</a>'
            f'{f" ({html.escape(acct)})" if acct else ""}</li>' for url, label, acct in links)
        body = ("<p>This email is linked to more than one AlphaBook account. Choose the one to sign in "
                f"to:</p><ul>{items}</ul><p>Each link works once and expires in 30 minutes. If you "
                "didn't ask for this, you can ignore this email.</p>")
        cta_label = cta_url = None
    await mailer.send_email(to=email, subject="Your AlphaBook sign-in link", title="Sign in to AlphaBook",
                            body_html=body, cta_label=cta_label, cta_url=cta_url)
    return JSONResponse({"status": "ok", "message": LOGIN_LINK_SENT})


# Buttons in our emails ("Enter your availability") carry their own sign-in:
# they sign straight into the account the application belongs to, whichever
# inbox (Oxford or personal) they're clicked from and whichever account the
# browser was signed into before. They only ever sign into that existing
# account; nothing here creates one. A week to use, once; clicking an old one
# offers a fresh link by email instead.
ACCOUNT_LINK_TTL = dt.timedelta(days=7)
RENEWABLE_FOR = dt.timedelta(days=60)


async def _store_link(uid: str, address: str, nxt: str, ttl: dt.timedelta, via: str) -> str:
    token = secrets.token_urlsafe(32)
    await db_module.db.collection(LOGIN_LINKS).document(_hash(token)).set({
        "uid": uid, "email": (address or "").lower(), "via": via, "next": safe_next(nxt),
        "created_at": _now(), "expires_at": _now() + ttl, "used_at": None,
        # Firestore TTL deletes the record (and the email in it) once it can't
        # even be renewed any more.
        "delete_at": _now() + RENEWABLE_FOR,
    })
    return f"{BASE_URL}/auth/email-link?t={token}"


async def account_link(uid: str, address: str, next: str = "/apply") -> Optional[str]:
    """A button URL that signs into ``uid``'s own account and opens ``next``,
    or None if that account can't use one (unverified, disabled, suspended),
    in which case the caller falls back to the plain page."""
    udoc = await db_module.db.collection("users").document(uid).get()
    if not udoc.exists or (udoc.to_dict() or {}).get("is_blacklisted") or not await _verified_firebase_user(uid):
        return None
    return await _store_link(uid, address, next, ACCOUNT_LINK_TTL, "email-button")


async def _live_link(token: str):
    """The stored link for ``token`` if it's unused and unexpired, else None."""
    if not token:
        return None, None
    ref = db_module.db.collection(LOGIN_LINKS).document(_hash(token))
    doc = await ref.get()
    if not doc.exists:
        return None, None
    link = doc.to_dict() or {}
    expires = _as_utc(link.get("expires_at"))
    if link.get("used_at") or not expires or expires < _now():
        return None, None
    return ref, link


@router.get("/auth/email-link", include_in_schema=False)
async def email_link_page(request: Request, t: str = ""):
    """The page the emailed link opens: a button that signs in, rather than
    signing in on arrival. Mail scanners (Microsoft's Safe Links on Oxford
    mail) open every link before the person does, and a link used up on
    arrival would be spent by the scanner."""
    _, link = await _live_link(t)
    if not link and (back := await _already_signed_in_by(request, t)):
        return RedirectResponse(back, status_code=303)     # Back or refresh after signing in with it
    account = None
    if link:
        udoc = await db_module.db.collection("users").document(link["uid"]).get()
        account = (udoc.to_dict() or {}) if udoc.exists else None
    return templates.TemplateResponse("login_link.html", {
        "request": request, "token": t if account else "",
        "who": (account or {}).get("username") or (account or {}).get("email") or "",
        "renew_token": t if not account and await _renewable(t) else "",
    })


async def _session_uid(request: Request) -> Optional[str]:
    """The (main) account this browser is already signed in to, if any."""
    token = request.cookies.get(COOKIE_NAME)
    user = await get_user_from_token(token) if token else None
    return str(user.id) if user and not user.is_blacklisted else None


async def _already_signed_in_by(request: Request, token: str) -> Optional[str]:
    """Where to send someone opening a spent link while signed in to the very
    account it was for (Back, or a refresh, after using it): the page it
    opens. None otherwise, and they see the usual expired-link page."""
    if not token:
        return None
    doc = await db_module.db.collection(LOGIN_LINKS).document(_hash(token)).get()
    link = (doc.to_dict() or {}) if doc.exists else {}
    uid = await _session_uid(request) if link.get("uid") else None
    if not uid or uid != (await resolve_account(link["uid"]))[0]:
        return None
    return safe_next(link.get("next"))


# Pages on our own domains that a sign-in button may be pressed from. The site
# is served at alphabook.uk and on Firebase Hosting's own two domains, and
# reaches this service on its run.app address.
_OWN_ORIGINS = {BASE_URL, "https://alphabook-5ef4e.web.app", "https://alphabook-5ef4e.firebaseapp.com"}


def _from_own_page(request: Request) -> bool:
    """Whether a form POST came from one of our pages. No Origin, or the
    opaque "null" some browsers send (Safari, privacy settings, a page opened
    from a mail app), isn't evidence of anything and is let through: the
    one-time token in the form is what proves the link."""
    origin = (request.headers.get("origin") or "").rstrip("/")
    if not origin or origin == "null":
        return True
    own = {*_OWN_ORIGINS, f"{request.url.scheme}://{request.url.netloc}"}
    if host := request.headers.get("x-forwarded-host"):
        own.add(f"https://{host.split(',')[0].strip()}")
    return origin in own


@router.get("/auth/email-link/confirm", include_in_schema=False)
@router.get("/auth/email-link/renew", include_in_schema=False)
async def email_link_form_reloaded(request: Request):
    """Refreshing, or going Back to, the page a sign-in form posted to: the
    form's token isn't in the address, so there's nothing to redo. Signed in,
    carry on; otherwise the sign-in page."""
    return RedirectResponse("/" if await _session_uid(request) else "/login", status_code=303)


async def _renewable(token: str) -> Optional[dict]:
    """A spent or expired link that can be swapped for a fresh one: recent
    enough, and for an account that may still use links."""
    if not token:
        return None
    doc = await db_module.db.collection(LOGIN_LINKS).document(_hash(token)).get()
    if not doc.exists:
        return None
    link = doc.to_dict() or {}
    created = _as_utc(link.get("created_at"))
    if not created or _now() - created > RENEWABLE_FOR or not link.get("email"):
        return None
    udoc = await db_module.db.collection("users").document(link["uid"]).get()
    if not udoc.exists or (udoc.to_dict() or {}).get("is_blacklisted") or not await _verified_firebase_user(link["uid"]):
        return None
    return link


@router.post("/auth/email-link/renew", include_in_schema=False)
async def renew_email_link(request: Request, t: str = Form("")):
    """Email a fresh 30-minute link to the same address the old one went to,
    for the same account. Never to an address the visitor chooses."""
    link = await _renewable(t)
    # Within the daily limit a fresh link goes out; past it, one went out
    # recently anyway, so either way the inbox is where to look.
    sent_to = mask_email(link["email"]) if link else ""
    if link and await _within_limit("email_" + _hash(link["email"]), dt.timedelta(days=1),
                                    LOGIN_LINKS_PER_DAY, min_gap=LOGIN_LINK_COOLDOWN):
        url = await _store_link(link["uid"], link["email"], link.get("next") or "/", LOGIN_LINK_TTL, "renewed")
        await mailer.send_email(
            to=link["email"], subject="Your AlphaBook sign-in link", title="Sign in to AlphaBook",
            body_html=("<p>Here's a fresh link to sign in to AlphaBook. It works once and expires in "
                       "30 minutes.</p><p>If you didn't ask for this, you can ignore this email.</p>"),
            cta_label="Sign in to AlphaBook", cta_url=url)
    return templates.TemplateResponse("login_link.html", {
        "request": request, "token": "", "who": "", "renew_token": "", "renewed_to": sent_to,
    }, status_code=200 if sent_to else 400)


@router.post("/auth/email-link/confirm", include_in_schema=False)
async def confirm_email_link(request: Request, t: str = Form("")):
    ref, link = await _live_link(t)
    if link and not _from_own_page(request):
        # Posted from somebody else's page: show our own button instead of
        # signing in, so the person still gets in with one more click.
        return RedirectResponse(f"/auth/email-link?t={t}", status_code=303)
    if not link:
        return templates.TemplateResponse("login_link.html", {"request": request, "token": "", "who": ""},
                                          status_code=400)
    # Re-checked at sign-in, not just when the link was sent: an account
    # suspended or disabled in the meantime doesn't get in.
    udoc = await db_module.db.collection("users").document(link["uid"]).get()
    if (not udoc.exists or (udoc.to_dict() or {}).get("is_blacklisted")
            or not await _verified_firebase_user(link["uid"])):
        return templates.TemplateResponse("login_link.html", {"request": request, "token": "", "who": ""},
                                          status_code=400)
    await ref.update({"used_at": _now()})
    main_uid, _ = await resolve_account(link["uid"])
    return _make_redirect_with_cookie(request, create_token(main_uid), safe_next(link.get("next")))



@router.post("/logout", include_in_schema=False)
def logout_post():
    resp = RedirectResponse(url="/", status_code=303)
    resp.delete_cookie(COOKIE_NAME, path="/")
    return resp

# Convenience GET for logout
@router.get("/logout", include_in_schema=False)
def logout_get():
    resp = RedirectResponse(url="/", status_code=303)
    resp.delete_cookie(COOKIE_NAME, path="/")
    return resp

# ----- JSON helpers -----
@router.get("/session/token")
async def session_token(user: User = Depends(current_user)):
    return {"access_token": create_bot_token(str(user.id)), "token_type": "bearer"}

@router.get("/whoami", include_in_schema=False)
async def whoami(user: User = Depends(current_user)):
    return JSONResponse({"id": str(user.id), "username": user.username})

@router.get("/me", include_in_schema=False)
async def me(user: User = Depends(current_user)):
    return JSONResponse({
        "username": user.username,
        "is_admin": user.is_admin
    })