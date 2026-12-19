
import os
import asyncio
import hmac
import hashlib
import json
import time
import secrets
import threading
import random
import re
import html
import base64
import io
import math
from datetime import date, datetime, timedelta, timezone
from urllib.parse import parse_qsl

from flask import Flask, request, jsonify, send_from_directory
from flask_cors import CORS
from supabase import create_client

from telegram import (
    Update,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    WebAppInfo,
)
from telegram.ext import (
    Application,
    CommandHandler,
    ContextTypes,
    MessageHandler,
    filters,
)

# =========================================================
# CONFIGURATION
# =========================================================

BOT_TOKEN = os.environ["BOT_TOKEN"]
SUPABASE_URL = os.environ["SUPABASE_URL"]
SUPABASE_SECRET_KEY = os.environ["SUPABASE_SECRET_KEY"]

ADSGRAM_CALLBACK_SECRET = os.environ.get(
    "ADSGRAM_CALLBACK_SECRET", ""
)

BASE_DIR = os.path.dirname(os.path.abspath(__file__))

MINI_APP_URL = "https://captcha-earning-bot.onrender.com/"
CHANNEL_URL = "https://t.me/CaptchaEarnIndiaOfficial"
BOT_USERNAME = "CaptchaEarnIndiaBot"

# Referral commission: 10% of a referred user's coin earnings,
# capped per referrer per IST day (abuse guard).
REFERRAL_RATE = 0.10
REFERRAL_DAILY_CAP_COINS = 200
# Referrals OFF for this deploy (owner decision Dec 19, 2026).
# Code stays dormant: no commission queries, no referred_by
# writes, stats endpoint disabled. Enable later only together
# with referrals.sql + frontend card: REFERRALS_ENABLED=true
REFERRALS_ENABLED = os.environ.get(
    "REFERRALS_ENABLED", "false"
).strip().lower() in ("1", "true", "yes")

# Auto-bot plan config (Dec 18 spec). PRO payment is NOT built
# yet; these hooks read users.pro_until so PRO can switch on
# later without another config change. Missing pro_until column
# or value = free plan, never a crash.
#   free: 5-minute session, 6s timer, no daily auto-bot cap
#   pro:  60-minute session, 3s timer, 750 auto-bot coins/day cap
PLAN_CONFIG = {
    "free": {
        "session_seconds": 5 * 60,
        "solve_seconds": 6,
        "daily_auto_cap": None,
    },
    "pro": {
        "session_seconds": 60 * 60,
        "solve_seconds": 3,
        "daily_auto_cap": 750,
    },
}


def user_plan(user):
    """'pro' while pro_until is in the future, else 'free'."""
    if not user:
        return "free"
    raw = user.get("pro_until")
    if not raw:
        return "free"
    try:
        until = datetime.fromisoformat(str(raw).replace("Z", "+00:00"))
    except ValueError:
        return "free"
    if until.tzinfo is None:
        until = until.replace(tzinfo=timezone.utc)
    return "pro" if until > datetime.now(timezone.utc) else "free"


def plan_config(user):
    return PLAN_CONFIG[user_plan(user)]


def auto_solve_seconds(user):
    return plan_config(user)["solve_seconds"]

print("Starting Captcha Earn Bot...", flush=True)

supabase = create_client(
    SUPABASE_URL,
    SUPABASE_SECRET_KEY
)

# Temporary CAPTCHA storage
challenges = {}
challenge_lock = threading.Lock()

app = Flask(__name__)
CORS(app, resources={r"/api/*": {"origins": "https://himanshu02000.github.io"}})

# =========================================================
# LIVE STATS (real data only; no estimated or inflated counts)
# =========================================================
# Owner-reported all-time captcha total as of 2026-12-19.
# Existing schema has no historical solve ledger, so the DB
# counter starts at zero when stats.sql is deployed and this
# documented seed is added for display: 6,479 + later solves.
CAPTCHAS_SOLVED_SEED = 6479
# Owner-reported total paid to users as of 2026-12-19 (INR).
# Historical paid withdrawal rows are represented by this seed;
# stats.sql stamps paid_at only on future paid transitions, and
# the RPC sums amount_inr for those rows to avoid double-counting.
PAID_TO_USERS_SEED_INR = 3796
LIVE_STATS_ONLINE_WINDOW_SECONDS = 10 * 60
LIVE_STATS_CACHE_SECONDS = 10
activity_lock = threading.Lock()
last_seen_memory = {}
last_seen_persisted = {}
live_stats_cache = {"at": 0.0, "data": None}


def touch_activity(telegram_id, persist=False):
    """Record a real authenticated API call. Memory is updated on
    every call; last_seen_at is persisted at most once a minute
    (from the stats poll) so online presence survives restarts
    without a DB write on every solve. Fails open pre-stats.sql."""
    now = time.time()
    telegram_id = int(telegram_id)
    should_persist = False
    with activity_lock:
        last_seen_memory[telegram_id] = now
        if persist and now - last_seen_persisted.get(telegram_id, 0) >= 60:
            last_seen_persisted[telegram_id] = now
            should_persist = True
    if should_persist:
        try:
            (
                supabase
                .table("users")
                .update({
                    "last_seen_at": datetime.now(timezone.utc).isoformat()
                })
                .eq("telegram_id", telegram_id)
                .execute()
            )
        except Exception as exc:
            print("LAST SEEN UPDATE ERROR:", repr(exc), flush=True)


def online_user_ids_memory(now=None):
    now = time.time() if now is None else now
    cutoff = now - LIVE_STATS_ONLINE_WINDOW_SECONDS
    with activity_lock:
        stale = [uid for uid, seen in last_seen_memory.items()
                 if seen < cutoff]
        for uid in stale:
            last_seen_memory.pop(uid, None)
        return set(last_seen_memory.keys())


def record_captcha_solved(telegram_id):
    """Increment the post-seed solve counter. Fails open if
    stats.sql has not been run; never blocks earning."""
    try:
        user = get_user(telegram_id)
        if not user or "captchas_solved_total" not in user:
            return False
        current = int(user.get("captchas_solved_total") or 0)
        (
            supabase
            .table("users")
            .update({"captchas_solved_total": current + 1})
            .eq("telegram_id", telegram_id)
            .execute()
        )
        return True
    except Exception as exc:
        print("CAPTCHA COUNTER ERROR:", repr(exc), flush=True)
        return False


# =========================================================
# TELEGRAM MINI APP AUTHENTICATION
# =========================================================

def verify_telegram_init_data(init_data):

    if not init_data or not isinstance(init_data, str):
        return None

    try:
        parsed = dict(
            parse_qsl(
                init_data,
                keep_blank_values=True
            )
        )

        received_hash = parsed.pop("hash", None)

        if not received_hash:
            return None

        data_check_string = "\n".join(
            f"{key}={value}"
            for key, value in sorted(parsed.items())
        )

        secret_key = hmac.new(
            b"WebAppData",
            BOT_TOKEN.encode("utf-8"),
            hashlib.sha256
        ).digest()

        calculated_hash = hmac.new(
            secret_key,
            data_check_string.encode("utf-8"),
            hashlib.sha256
        ).hexdigest()

        if not hmac.compare_digest(
            calculated_hash,
            received_hash
        ):
            return None

        auth_date = int(
            parsed.get("auth_date", "0")
        )

        now = int(time.time())

        if (
            auth_date <= 0
            or now - auth_date > 86400
            or auth_date > now + 60
        ):
            return None

        user_data = json.loads(
            parsed.get("user", "{}")
        )

        if (
            not isinstance(user_data, dict)
            or not user_data.get("id")
        ):
            return None

        return user_data

    except (
        ValueError,
        TypeError,
        json.JSONDecodeError
    ):
        return None


def authenticated_user():

    body = request.get_json(silent=True) or {}

    init_data = body.get("initData", "")

    user_data = verify_telegram_init_data(init_data)

    if not user_data:
        return None, None

    telegram_id = int(user_data["id"])
    touch_activity(telegram_id)
    return user_data, telegram_id


# =========================================================
# DATABASE
# =========================================================

def get_user(telegram_id):

    try:
        result = (
            supabase
            .table("users")
            .select("*")
            .eq("telegram_id", telegram_id)
            .limit(1)
            .execute()
        )

        return result.data[0] if result.data else None

    except Exception as exc:
        print("GET USER ERROR:", repr(exc), flush=True)
        return None


def ensure_user(telegram_id, username=None, referred_by=None):

    # Referral attribution is first-touch only: a valid referrer is
    # recorded once and never changed afterwards. Self-referral and
    # unknown referrers are ignored.
    valid_referrer = None
    if REFERRALS_ENABLED and referred_by is not None:
        try:
            candidate = int(referred_by)
        except (TypeError, ValueError):
            candidate = None
        if candidate and candidate != telegram_id:
            if get_user(candidate) is not None:
                valid_referrer = candidate

    user = get_user(telegram_id)

    if user:

        if valid_referrer and not user.get("referred_by"):
            try:
                (
                    supabase
                    .table("users")
                    .update({"referred_by": valid_referrer})
                    .eq("telegram_id", telegram_id)
                    .is_("referred_by", "null")
                    .execute()
                )
                user["referred_by"] = valid_referrer
            except Exception as exc:
                # referrals.sql not run yet: never break signup.
                print("REFERRAL ATTRIBUTION ERROR:", repr(exc), flush=True)

        if username and user.get("username") != username:

            try:
                (
                    supabase
                    .table("users")
                    .update({"username": username})
                    .eq("telegram_id", telegram_id)
                    .execute()
                )

                user["username"] = username

            except Exception as exc:
                print(
                    "USERNAME UPDATE ERROR:",
                    repr(exc),
                    flush=True
                )

        return user

    new_user = {
        "telegram_id": telegram_id,
        "username": username,
        "balance": 0,
    }
    if REFERRALS_ENABLED:
        new_user["referred_by"] = valid_referrer
    try:
        result = (
            supabase
            .table("users")
            .insert(new_user)
            .execute()
        )

        if result.data:
            return result.data[0]

    except Exception as exc:
        print("CREATE USER ERROR:", repr(exc), flush=True)
        # If referrals.sql has not been run yet, the referred_by
        # column does not exist; retry without it so signup works.
        if True:  # always retry without referred_by column
            try:
                result = (
                    supabase
                    .table("users")
                    .insert({
                        "telegram_id": telegram_id,
                        "username": username,
                        "balance": 0
                    })
                    .execute()
                )
                if result.data:
                    return result.data[0]
            except Exception as exc2:
                print("CREATE USER RETRY ERROR:", repr(exc2), flush=True)

    return get_user(telegram_id)


def create_user(update):

    telegram_user = update.effective_user

    if telegram_user is None:
        return None

    return ensure_user(
        telegram_user.id,
        telegram_user.username or telegram_user.first_name
    )


def add_one_coin(telegram_id):

    user = get_user(telegram_id)

    if user is None:
        return None

    try:
        old_balance = float(user.get("balance", 0) or 0)
        new_balance = old_balance + 1

        result = (
            supabase
            .table("users")
            .update({"balance": new_balance})
            .eq("telegram_id", telegram_id)
            .select("telegram_id, balance")
            .execute()
        )

        if not result.data:
            return None

        return result.data[0].get("balance", new_balance)

    except Exception as exc:
        print("BALANCE UPDATE ERROR:", repr(exc), flush=True)
        return None


# =========================================================
# VISUAL CAPTCHA
# =========================================================

CAPTCHA_CHARS = "ABCDEFGHJKLMNPQRSTUVWXYZ23456789"


def make_captcha_text(length=5):

    return "".join(
        secrets.choice(CAPTCHA_CHARS)
        for _ in range(length)
    )


def make_captcha_svg(text):

    width = 560
    height = 180

    parts = [
        f'<svg xmlns="http://www.w3.org/2000/svg" '
        f'viewBox="0 0 {width} {height}" '
        f'width="{width}" height="{height}">',
        '<rect width="100%" height="100%" '
        'rx="18" fill="#f7fafc"/>'
    ]

    # Background noise
    for _ in range(90):

        x = secrets.randbelow(width)
        y = secrets.randbelow(height)
        r = 1 + secrets.randbelow(3)
        opacity = 0.15 + secrets.randbelow(45) / 100

        parts.append(
            f'<circle cx="{x}" cy="{y}" '
            f'r="{r}" fill="#334155" '
            f'opacity="{opacity:.2f}"/>'
        )

    # Random lines
    for _ in range(8):

        x1 = secrets.randbelow(width)
        y1 = secrets.randbelow(height)
        x2 = secrets.randbelow(width)
        y2 = secrets.randbelow(height)
        stroke_width = 1 + secrets.randbelow(3)

        parts.append(
            f'<line x1="{x1}" y1="{y1}" '
            f'x2="{x2}" y2="{y2}" '
            f'stroke="#64748b" '
            f'stroke-width="{stroke_width}" '
            f'opacity="0.45"/>'
        )

    # CAPTCHA characters
    start_x = 58
    spacing = 92

    for index, char in enumerate(text):

        x = start_x + index * spacing
        y = 118 + secrets.randbelow(20) - 10
        rotation = secrets.randbelow(31) - 15
        skew = secrets.randbelow(15) - 7
        font_size = 74 + secrets.randbelow(13)

        parts.append(
            f'<text x="{x}" y="{y}" '
            f'font-family="Arial, sans-serif" '
            f'font-size="{font_size}px" '
            f'font-weight="900" '
            f'fill="#111827" '
            f'transform="rotate({rotation} {x} {y}) '
            f'skewX({skew})">'
            f'{html.escape(char)}'
            f'</text>'
        )

    # Foreground curves
    parts.append(
        '<path d="M10 40 C120 100, 190 5, '
        '290 55 S450 125, 550 35" '
        'fill="none" stroke="#1f2937" '
        'stroke-width="3" opacity="0.35"/>'
    )

    parts.append(
        '<path d="M5 145 C110 90, 190 165, '
        '310 120 S450 55, 555 135" '
        'fill="none" stroke="#475569" '
        'stroke-width="2" opacity="0.35"/>'
    )

    parts.append("</svg>")

    return "".join(parts)


# Classic genuine-style PNG CAPTCHA (style A, picked Dec 18):
# light background, distorted multi-colour letters, noise dots,
# crossing lines, slight warp. Rendered server-side with Pillow.
# If Pillow is unavailable the SVG above remains the fallback, so
# the challenge endpoint never breaks.

CAPTCHA_FONT_PATHS = (
    "/usr/share/fonts/truetype/dejavu/DejaVuSerif-Bold.ttf",
    "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf",
    "/usr/share/fonts/truetype/dejavu/DejaVuSansMono-Bold.ttf",
    "/usr/share/fonts/truetype/liberation/LiberationSerif-Bold.ttf",
    "/usr/share/fonts/truetype/liberation/LiberationSans-Bold.ttf",
)

CAPTCHA_LETTER_COLORS = (
    (30, 40, 60),
    (20, 60, 110),
    (120, 35, 35),
    (25, 90, 50),
    (90, 45, 120),
)


def _captcha_font(size):
    from PIL import ImageFont

    paths = [p for p in CAPTCHA_FONT_PATHS if os.path.exists(p)]
    if paths:
        return ImageFont.truetype(secrets.choice(paths), size)
    # Pillow >= 10.1 ships a scalable default font; older Pillow
    # falls back to the small bitmap font (still readable, uglier).
    try:
        return ImageFont.load_default(size=size)
    except TypeError:
        return ImageFont.load_default()


def make_captcha_png(text):
    """Return PNG bytes for the captcha text, or None if Pillow
    is unavailable/fails (caller falls back to SVG)."""
    try:
        from PIL import Image, ImageDraw, ImageFilter
    except Exception:
        return None

    try:
        width, height = 560, 180
        img = Image.new("RGB", (width, height), (245, 246, 248))
        draw = ImageDraw.Draw(img)

        # Noise dots
        for _ in range(1400):
            shade = 150 + secrets.randbelow(60)
            draw.point(
                (secrets.randbelow(width), secrets.randbelow(height)),
                fill=(shade, shade, shade),
            )

        # Distorted letters, one layer each so they can rotate
        x = 42
        for char in text:
            size = 78 + secrets.randbelow(14)
            layer = Image.new("RGBA", (110, 130), (0, 0, 0, 0))
            layer_draw = ImageDraw.Draw(layer)
            layer_draw.text(
                (10, 10),
                char,
                font=_captcha_font(size),
                fill=secrets.choice(CAPTCHA_LETTER_COLORS) + (255,),
            )
            layer = layer.rotate(
                secrets.randbelow(41) - 20,
                expand=True,
                resample=Image.BICUBIC,
            )
            img.paste(layer, (x, 18 + secrets.randbelow(22)), layer)
            x += 96

        # Crossing lines over the letters
        draw = ImageDraw.Draw(img)
        for _ in range(5):
            points = [
                (secrets.randbelow(width), secrets.randbelow(height))
                for _ in range(4)
            ]
            shade = 120 + secrets.randbelow(70)
            draw.line(points, fill=(shade, shade, shade), width=2)

        # Slight sine warp, like classic captchas
        warped = Image.new("RGB", (width, height), (245, 246, 248))
        src = img.load()
        dst = warped.load()
        for yy in range(height):
            for xx in range(width):
                sx = xx + int(3 * math.sin(yy / 14.0))
                sy = yy + int(3 * math.cos(xx / 18.0))
                sx = max(0, min(width - 1, sx))
                sy = max(0, min(height - 1, sy))
                dst[xx, yy] = src[sx, sy]

        warped = warped.filter(ImageFilter.GaussianBlur(0.6))
        # Palette-quantize: ~54KB -> ~18KB, matters on slow
        # networks (auto-bot fetches a challenge every cycle).
        warped = warped.quantize(colors=64)
        buffer = io.BytesIO()
        warped.save(buffer, format="PNG", optimize=True)
        return buffer.getvalue()

    except Exception as exc:
        print("CAPTCHA PNG ERROR:", repr(exc), flush=True)
        return None


def make_captcha_image_data_uri(text):
    png = make_captcha_png(text)
    if not png:
        return None
    return "data:image/png;base64," + base64.b64encode(png).decode("ascii")


# =========================================================
# TELEGRAM BOT HANDLERS
# =========================================================

async def start_command(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE
):
    """Handle /start command."""

    telegram_user = update.effective_user

    if telegram_user is None or update.message is None:
        return

    referred_by = None
    if context.args:
        arg = str(context.args[0]).strip()
        if arg.startswith("ref_"):
            try:
                referred_by = int(arg[4:])
            except ValueError:
                referred_by = None

    user = ensure_user(
        telegram_user.id,
        telegram_user.username or telegram_user.first_name,
        referred_by=referred_by
    )

    if user is None:
        await update.message.reply_text(
            "❌ Could not create your account. "
            "Please try again later."
        )
        return

    balance = user.get("balance", 0) or 0

    keyboard = [
        [
            InlineKeyboardButton(
                "🎮 Open App",
                web_app=WebAppInfo(url=MINI_APP_URL)
            )
        ],
        [
            InlineKeyboardButton(
                "📢 Updates",
                url=CHANNEL_URL
            )
        ]
    ]

    reply_markup = InlineKeyboardMarkup(keyboard)

    welcome_text = (
        "💰 Welcome to Captcha Earn India!\n\n"
        "Earn coins in your free time by solving CAPTCHAs "
        "and watching available ads.\n\n"
        "✅ Complete tasks and earn coins\n"
        "⏰ Work at your own pace\n"
        "💸 Submit withdrawal requests through UPI, PayPal or USDT when eligible\n\n"
        "📢 Payment updates and verified withdrawal proofs:\n"
        f"{CHANNEL_URL}\n\n"
        "⏳ The app may take 30–60 seconds to load after inactivity. "
        "Please wait patiently.\n\n"
        "🚀 Tap below to get started!\n\n"
        f"💰 Your balance: {balance} coins\n\n"
        "⚠️ Withdrawals are subject to eligibility and approval."
    )

    await update.message.reply_text(
        welcome_text,
        reply_markup=reply_markup
    )


async def help_command(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE
):
    """Handle /help command."""

    help_text = (
        "🎯 *Captcha Earn India - Help*\n\n"
        "/start - Open the main menu\n"
        "/balance - Check your balance\n"
        "/help - Show this help message\n\n"
        "*How it works:*\n"
        "1. Tap 🎮 Open App\n"
        "2. Solve CAPTCHAs to earn coins\n"
        "3. Watch ads for extra rewards\n"
        "4. Request withdrawal when eligible\n\n"
        "Minimum withdrawal: UPI — 100 coins ($0.02) on your first withdrawal, "
        "then 500 coins ($0.10), then 1,000 coins ($0.20). "
        "PayPal — 25,000 coins ($5.00), for users outside India. "
        "USDT — 5,000 coins ($1.00) on BSC, 50,000 coins ($10.00) on Tron."
    )

    if update.message:
        await update.message.reply_text(
            help_text,
            parse_mode="Markdown"
        )


async def balance_command(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE
):
    """Handle /balance command."""

    telegram_user = update.effective_user

    if telegram_user is None or update.message is None:
        return

    user = get_user(telegram_user.id)

    if user is None:
        await update.message.reply_text(
            "❌ User not found. Use /start first."
        )
        return

    balance = user.get("balance", 0) or 0

    await update.message.reply_text(
        f"💰 Your balance: *{balance} coins*",
        parse_mode="Markdown"
    )


# =========================================================
# WEBSITE
# =========================================================

@app.route("/")
def home():

    return send_from_directory(
        BASE_DIR,
        "index.html"
    )


@app.route("/telegram-web-app.js")
def telegram_webapp_js():
    # Self-hosted Telegram WebApp bridge: the app loads this locally instead
    # of https://telegram.org/js/telegram-web-app.js, so it works on networks
    # that block telegram.org.
    return send_from_directory(
        BASE_DIR,
        "telegram-web-app.js",
        mimetype="application/javascript"
    )


@app.route("/landing.html")
def landing_page():
    # Public landing page (white/blue mockup design). Served as a static
    # file, same as the app itself.
    return send_from_directory(
        BASE_DIR,
        "landing.html"
    )


@app.route("/health")
def health():

    return jsonify({"status": "ok"}), 200


# =========================================================
# LOOTABLY SURVEYS — offerwall postback (Nov 16)
# =========================================================
# Lootably sends a GET here when a user completes a survey/offer.
# Docs: https://documentation.lootably.com/docs/postbacks
# Verify: sha256(userID + ip + revenue + currencyReward + secret).
# Credit currencyReward coins via add_coins(). Dedupe on
# transactionID (Lootably retries on any non-"1" reply). Return
# body "1" ONLY after a successful credit (or a known duplicate);
# anything else makes Lootably retry. Chargeback (status "0"):
# reverse a previously credited reward. Secret lives in the
# LOOTABLY_POSTBACK_SECRET Render env var — fail closed if unset.
# Table: lootably_conversions (run lootably_conversions.sql once).

LOOTABLY_POSTBACK_SECRET = os.environ.get("LOOTABLY_POSTBACK_SECRET", "")


@app.route("/api/lootably/postback", methods=["GET"])
def lootably_postback():
    user_id = request.args.get("userID", "")
    txn_id = request.args.get("transactionID", "")
    ip = request.args.get("ip", "")
    revenue = request.args.get("revenue", "")
    reward = request.args.get("currencyReward", "")
    status = request.args.get("status", "1")
    recv_hash = request.args.get("hash", "")
    offer_name = request.args.get("offerName", "")
    offer_id = request.args.get("offerID", "")
    if not LOOTABLY_POSTBACK_SECRET:
        print("lootably: postback secret not set", flush=True)
        return "postback secret not configured", 500
    if not user_id or not txn_id or not reward:
        return "missing parameters", 400
    expect = hashlib.sha256(
        (user_id + ip + revenue + reward
         + LOOTABLY_POSTBACK_SECRET).encode("utf-8")
    ).hexdigest()
    if not hmac.compare_digest(expect, recv_hash or ""):
        print("lootably: bad hash for txn %s" % txn_id, flush=True)
        return "invalid hash", 403
    try:
        telegram_id = int(user_id)
        reward_coins = round(float(reward), 2)
    except (TypeError, ValueError):
        return "invalid user or reward", 400
    try:
        existing = (
            supabase.table("lootably_conversions")
            .select("*")
            .eq("transaction_id", txn_id)
            .limit(1)
            .execute().data or []
        )
    except Exception as exc:
        print("LOOTABLY READ ERROR:", repr(exc), flush=True)
        return "database error", 500
    if existing:
        row = existing[0]
        if status == "0" and row.get("credited"):
            # Chargeback: take the reward back.
            add_coins(telegram_id, -float(row.get("reward_coins") or 0))
            try:
                (supabase.table("lootably_conversions")
                 .update({"credited": False, "status": "0"})
                 .eq("transaction_id", txn_id).execute())
            except Exception as exc:
                print("LOOTABLY REVERSAL ERROR:", repr(exc), flush=True)
        return "1", 200
    if status != "1":
        # Chargeback for a conversion we never recorded: nothing to do.
        return "1", 200
    if get_user(telegram_id) is None:
        return "unknown user", 400
    try:
        revenue_usd = float(revenue) if revenue else None
    except (TypeError, ValueError):
        revenue_usd = None
    try:
        (supabase.table("lootably_conversions")
         .insert({
             "transaction_id": txn_id,
             "user_id": telegram_id,
             "offer_name": offer_name or None,
             "offer_id": offer_id or None,
             "revenue_usd": revenue_usd,
             "reward_coins": reward_coins,
             "status": "1",
             "credited": False,
         }).execute())
    except Exception as exc:
        # Likely a concurrent duplicate — re-read before giving up.
        print("LOOTABLY INSERT ERROR:", repr(exc), flush=True)
        try:
            again = (
                supabase.table("lootably_conversions")
                .select("*")
                .eq("transaction_id", txn_id)
                .limit(1)
                .execute().data or []
            )
        except Exception:
            again = []
        if again:
            return "1", 200
        return "database error", 500
    new_balance = add_coins(telegram_id, reward_coins)
    if new_balance is None:
        return "credit failed", 500
    try:
        (supabase.table("lootably_conversions")
         .update({"credited": True})
         .eq("transaction_id", txn_id).execute())
    except Exception as exc:
        print("LOOTABLY MARK ERROR:", repr(exc), flush=True)
        return "database error", 500
    print("lootably: credited %s coins to %s for txn %s"
          % (reward_coins, telegram_id, txn_id), flush=True)
    return "1", 200


# =========================================================
# SESSION
# =========================================================

@app.route("/api/session", methods=["POST"])
def mini_app_session():

    user_data, telegram_id = authenticated_user()

    if not user_data:
        return jsonify({
            "ok": False,
            "error":
                "Telegram authentication failed. "
                "Reopen the app from Telegram."
        }), 401

    user = ensure_user(
        telegram_id,
        user_data.get("username") or user_data.get("first_name")
    )

    if user is None:
        return jsonify({
            "ok": False,
            "error": "Could not load your account."
        }), 500

    return jsonify({
        "ok": True,
        "name": user_data.get("first_name", "User"),
        "balance": user.get("balance", 0) or 0,
        "plan": user_plan(user),
        "session_seconds": plan_config(user)["session_seconds"],
        "auto_solve_seconds": auto_solve_seconds(user),
        "daily_auto_cap": plan_config(user)["daily_auto_cap"],
        "sessions_today": count_sessions_completed_today(telegram_id),
        "streak_required": STREAK_SESSIONS_REQUIRED,
        "streak_bonus_coins": STREAK_BONUS_COINS
    })


# =========================================================
# VISUAL CAPTCHA CHALLENGE
# =========================================================

@app.route("/api/challenge", methods=["POST"])
def mini_app_challenge():

    user_data, telegram_id = authenticated_user()

    if not user_data:
        return jsonify({
            "ok": False,
            "error": "Telegram authentication failed."
        }), 401

    user = ensure_user(
        telegram_id,
        user_data.get("username") or user_data.get("first_name")
    )

    if user is None:
        return jsonify({
            "ok": False,
            "error": "Could not load your account."
        }), 500

    captcha_text = make_captcha_text(5)
    challenge_id = secrets.token_urlsafe(24)

    with challenge_lock:
        # Drop expired challenges so the in-memory store
        # does not grow without bound.
        now = time.time()
        expired = [
            cid for cid, entry in challenges.items()
            if entry.get("expires", 0) <= now
        ]

        for cid in expired:
            challenges.pop(cid, None)

        challenges[challenge_id] = {
            "telegram_id": telegram_id,
            "answer": captcha_text,
            "expires": time.time() + 180,
            "attempts": 0
        }

    return jsonify({
        "ok": True,
        "challenge_id": challenge_id,
        # New frontend renders the PNG; captcha_svg stays for
        # older cached frontends until they refresh.
        "captcha_image": make_captcha_image_data_uri(captcha_text),
        "captcha_svg": make_captcha_svg(captcha_text),
        "instruction":
            "Enter the 5 characters shown in the CAPTCHA.",
        "balance": user.get("balance", 0) or 0
    })


# =========================================================
# CAPTCHA ANSWER
# =========================================================

# Coins earned by manual CAPTCHA solves are held here until the
# rewarded ad shown after the solve completes. Every credited
# manual-solve coin is therefore backed by a shown ad.
pending_lock = threading.Lock()
pending_solve_coins = {}


@app.route("/api/answer", methods=["POST"])
def mini_app_answer():

    user_data, telegram_id = authenticated_user()

    if not user_data:
        return jsonify({
            "ok": False,
            "error": "Telegram authentication failed."
        }), 401

    body = request.get_json(silent=True) or {}

    challenge_id = body.get("challenge_id")
    submitted_answer = body.get("answer", "")

    if not isinstance(challenge_id, str):
        return jsonify({
            "ok": False,
            "error": "Invalid challenge."
        }), 400

    if not isinstance(submitted_answer, str):
        submitted_answer = str(submitted_answer)

    submitted_answer = submitted_answer.strip().upper()

    with challenge_lock:

        challenge = challenges.get(challenge_id)

        if (
            not challenge
            or challenge["telegram_id"] != telegram_id
        ):
            return jsonify({
                "ok": False,
                "error":
                    "Challenge not found. Start a new CAPTCHA."
            }), 400

        if time.time() > challenge["expires"]:

            challenges.pop(challenge_id, None)

            return jsonify({
                "ok": False,
                "error": "CAPTCHA expired. Get a new CAPTCHA."
            }), 400

        challenge["attempts"] += 1

        if challenge["attempts"] > 3:

            challenges.pop(challenge_id, None)

            return jsonify({
                "ok": False,
                "error": "Too many attempts. Get a new CAPTCHA."
            }), 429

        if submitted_answer != challenge["answer"]:

            if challenge["attempts"] >= 3:
                challenges.pop(challenge_id, None)

            return jsonify({
                "ok": False,
                "error": "❌ Incorrect CAPTCHA. Try again."
            }), 400

        # Consume CAPTCHA before awarding the reward.
        challenges.pop(challenge_id, None)

    record_captcha_solved(telegram_id)

    # Hold the coin as pending: it is only credited when the
    # rewarded ad shown after this solve completes.
    with pending_lock:
        pending = pending_solve_coins.get(telegram_id, 0) + 1
        pending_solve_coins[telegram_id] = pending

    user = get_user(telegram_id)
    balance = (user.get("balance", 0) or 0) if user else 0

    return jsonify({
        "ok": True,
        "correct": True,
        "pending": pending,
        "message":
            "✅ Correct! Your coin is waiting — "
            "it lands when the ad finishes.",
        "balance": balance
    })


# =========================================================
# CLAIM SOLVE COIN (releases one pending manual-solve coin)
# =========================================================


@app.route("/api/claim-solve", methods=["POST"])
def mini_app_claim_solve():

    user_data, telegram_id = authenticated_user()

    if not user_data:
        return jsonify({
            "ok": False,
            "error": "Telegram authentication failed."
        }), 401

    with pending_lock:

        pending = pending_solve_coins.get(telegram_id, 0)

        if pending <= 0:
            return jsonify({
                "ok": False,
                "error":
                    "No pending coin to claim. "
                    "Solve a CAPTCHA first."
            }), 400

        pending_solve_coins[telegram_id] = pending - 1

    balance = earn_coins(telegram_id, 1, "solve")

    if balance is None:

        # Refund the pending coin if the credit failed.
        with pending_lock:
            pending_solve_coins[telegram_id] = \
                pending_solve_coins.get(telegram_id, 0) + 1

        return jsonify({
            "ok": False,
            "error":
                "Could not save your reward. "
                "Please check your balance."
        }), 500

    return jsonify({
        "ok": True,
        "message": "🎬 Ad completed! +1 coin earned.",
        "pending": pending - 1,
        "balance": balance
    })


# =========================================================
# AD REWARD (1 coin per fully watched rewarded ad)
# =========================================================

ad_reward_lock = threading.Lock()
last_ad_reward_at = {}


@app.route("/api/ad-reward", methods=["POST"])
def mini_app_ad_reward():

    user_data, telegram_id = authenticated_user()

    if not user_data:
        return jsonify({
            "ok": False,
            "error": "Telegram authentication failed."
        }), 401

    # One rewarded ad per user per 60 seconds, to slow down
    # anyone calling this endpoint without watching an ad.
    now = time.time()

    with ad_reward_lock:

        last = last_ad_reward_at.get(telegram_id, 0)

        if now - last < 60:
            return jsonify({
                "ok": False,
                "error":
                    "You just claimed an ad reward. "
                    "Please wait a little before the next one."
            }), 429

        last_ad_reward_at[telegram_id] = now

    balance = earn_coins(telegram_id, 1, "ad_reward")

    if balance is None:
        return jsonify({
            "ok": False,
            "error":
                "Could not save your reward. "
                "Please check your balance."
        }), 500

    return jsonify({
        "ok": True,
        "message": "🎬 Ad reward: 1 coin earned.",
        "balance": balance
    })


# =========================================================
# AUTO-BOT SOLVE (bot auto-solves a real challenge)
# =========================================================

auto_solve_lock = threading.Lock()
last_auto_solve_at = {}


def check_and_count_auto_coin(telegram_id):
    """Enforce the PRO daily auto-bot cap. Returns an error
    string when capped, else None. Counter lives on the users
    row (auto_coins_date / auto_coins_today, autobot_upgrades.sql);
    if those columns do not exist yet, fail open (no cap) rather
    than breaking earning."""
    user = get_user(telegram_id)
    cap = plan_config(user)["daily_auto_cap"]
    if cap is None:
        return None
    today = india_today().isoformat()
    try:
        counted_today = (
            int(user.get("auto_coins_today") or 0)
            if str(user.get("auto_coins_date")) == today else 0
        )
    except (TypeError, ValueError):
        counted_today = 0
    if counted_today >= cap:
        return (
            "Daily auto-bot limit reached ({} coins). "
            "Come back tomorrow.".format(cap)
        )
    try:
        (
            supabase
            .table("users")
            .update({
                "auto_coins_date": today,
                "auto_coins_today": counted_today + 1,
            })
            .eq("telegram_id", telegram_id)
            .execute()
        )
    except Exception as exc:
        print("AUTO CAP COUNT ERROR:", repr(exc), flush=True)
    return None


@app.route("/api/auto-solve", methods=["POST"])
def mini_app_auto_solve():

    user_data, telegram_id = authenticated_user()

    if not user_data:
        return jsonify({
            "ok": False,
            "error": "Telegram authentication failed."
        }), 401

    body = request.get_json(silent=True) or {}

    challenge_id = body.get("challenge_id")

    if not isinstance(challenge_id, str):
        return jsonify({
            "ok": False,
            "error": "Invalid challenge."
        }), 400

    now = time.time()

    # Lock ordering is fixed (auto_solve_lock -> challenge_lock)
    # so this cannot deadlock with /api/answer.
    with auto_solve_lock:

        last = last_auto_solve_at.get(telegram_id, 0)

        if now - last < 12:
            return jsonify({
                "ok": False,
                "error":
                    "Auto-bot is solving too fast. "
                    "Please wait a few seconds."
            }), 429

        with challenge_lock:

            challenge = challenges.get(challenge_id)

            if (
                not challenge
                or challenge["telegram_id"] != telegram_id
            ):
                return jsonify({
                    "ok": False,
                    "error":
                        "Challenge not found. "
                        "Start a new auto-bot cycle."
                }), 400

            if time.time() > challenge["expires"]:

                challenges.pop(challenge_id, None)

                return jsonify({
                    "ok": False,
                    "error":
                        "CAPTCHA expired. "
                        "Start a new auto-bot cycle."
                }), 400

            # The bot solves the challenge on the server side:
            # consume it so it cannot be solved twice.
            challenges.pop(challenge_id, None)

        last_auto_solve_at[telegram_id] = now

    record_captcha_solved(telegram_id)

    # PRO daily auto-bot coin cap (750/day). Free plan: no cap.
    cap_error = check_and_count_auto_coin(telegram_id)
    if cap_error:
        return jsonify({"ok": False, "error": cap_error,
                        "daily_cap_reached": True}), 429

    balance = earn_coins(telegram_id, 1, "auto_solve")

    if balance is None:
        return jsonify({
            "ok": False,
            "error":
                "Could not save your reward. "
                "Please check your balance."
        }), 500

    return jsonify({
        "ok": True,
        "message": "🤖 Auto-solved! 1 coin earned.",
        "balance": balance
    })


# =========================================================
# DAILY CHECK-IN BONUS
# A full auto-bot session (free 5 min / PRO 60 min) unlocks one claim per day.
# Rewards: day 1 = 5 coins, day 2 = 7 coins, ... (2 * day + 3).
# A 14-day streak pays 252 coins; missing a day restarts it.
# =========================================================

IST = timezone(timedelta(hours=5, minutes=30))

CHECKIN_MAX_DAYS = 14

# A session only counts if it ran (almost) its full plan length:
# free 5 minutes / PRO 60 minutes, minus 30s clock tolerance.
AUTO_SESSION_TOLERANCE_SECONDS = 30


def auto_session_required_seconds(user):
    return (
        plan_config(user)["session_seconds"]
        - AUTO_SESSION_TOLERANCE_SECONDS
    )

checkin_lock = threading.Lock()


def india_today():

    return datetime.now(IST).date()


def add_coins(telegram_id, amount):

    user = get_user(telegram_id)

    if user is None:
        return None

    try:
        old_balance = float(user.get("balance", 0) or 0)
        new_balance = old_balance + amount
        updates = {"balance": new_balance}
        # Gross positive credits only. This counter starts when
        # stats.sql is deployed; chargebacks do not rewrite the
        # historical credited total. Missing column = pre-SQL,
        # so update balance only and fail open.
        if amount and float(amount) > 0 and "coins_credited_total" in user:
            updates["coins_credited_total"] = (
                float(user.get("coins_credited_total") or 0)
                + float(amount)
            )

        result = (
            supabase
            .table("users")
            .update(updates)
            .eq("telegram_id", telegram_id)
            .select("telegram_id, balance")
            .execute()
        )

        if not result.data:
            return None

        return result.data[0].get("balance", new_balance)

    except Exception as exc:
        print("BALANCE UPDATE ERROR:", repr(exc), flush=True)
        return None


# =========================================================
# REFERRALS — 10% commission, capped per referrer per day
# =========================================================
# earn_coins() is the single entry point for user earnings
# (solve claim, auto-solve, ad reward, check-in). It credits the
# earner, then pays their referrer 10% as bonus coins. Lootably
# postback, streak bonus and referral commission itself do NOT
# go through earn_coins, so commission never recurses.

referral_lock = threading.Lock()


def referral_commission_today(referrer_id):
    try:
        rows = (
            supabase
            .table("referral_earnings")
            .select("commission")
            .eq("referrer_id", referrer_id)
            .eq("earned_date", india_today().isoformat())
            .execute()
        ).data or []
        return sum(float(r.get("commission") or 0) for r in rows)
    except Exception as exc:
        print("REFERRAL TODAY ERROR:", repr(exc), flush=True)
        return None


def pay_referral_commission(earner_id, base_coins, source):
    """Pay 10% of base_coins to the earner's referrer.
    Returns commission paid (0 when none/capped/unknown)."""
    try:
        earner = get_user(earner_id)
        if not earner:
            return 0
        referrer_id = earner.get("referred_by")
        if not referrer_id or int(referrer_id) == int(earner_id):
            return 0
        referrer_id = int(referrer_id)

        with referral_lock:
            already = referral_commission_today(referrer_id)
            if already is None:
                return 0
            remaining = REFERRAL_DAILY_CAP_COINS - already
            if remaining <= 0:
                return 0
            commission = round(
                min(float(base_coins) * REFERRAL_RATE, remaining), 2
            )
            if commission <= 0:
                return 0
            # Record first (cap accounting), then credit. If the
            # credit fails, remove the record so cap is not eaten.
            inserted = (
                supabase
                .table("referral_earnings")
                .insert({
                    "referrer_id": referrer_id,
                    "earner_id": int(earner_id),
                    "source": source,
                    "base_coins": float(base_coins),
                    "commission": commission,
                    "earned_date": india_today().isoformat(),
                })
                .execute()
            )
            row_id = None
            if inserted.data:
                row_id = inserted.data[0].get("id")
            if add_coins(referrer_id, commission) is None:
                if row_id:
                    try:
                        (
                            supabase
                            .table("referral_earnings")
                            .delete()
                            .eq("id", row_id)
                            .execute()
                        )
                    except Exception:
                        pass
                return 0
            return commission
    except Exception as exc:
        # referrals.sql not run yet etc: earnings must never break.
        print("REFERRAL COMMISSION ERROR:", repr(exc), flush=True)
        return 0


def earn_coins(telegram_id, amount, source):
    """Credit earnings + referral commission. Returns new balance
    of the earner, or None if the credit failed."""
    balance = add_coins(telegram_id, amount)
    if balance is None:
        return None
    if REFERRALS_ENABLED and amount and float(amount) > 0:
        pay_referral_commission(telegram_id, amount, source)
    return balance


def get_latest_checkin(telegram_id):

    try:
        result = (
            supabase
            .table("checkins")
            .select("*")
            .eq("user_id", telegram_id)
            .order("claim_date", desc=True)
            .limit(1)
            .execute()
        )

        return result.data[0] if result.data else None

    except Exception as exc:
        print("CHECKIN READ ERROR:", repr(exc), flush=True)
        return None


def session_completed_on(telegram_id, day):

    try:
        day_start = datetime.combine(
            day,
            datetime.min.time()
        ).replace(tzinfo=IST)

        rows = (
            supabase
            .table("auto_sessions")
            .select("id")
            .eq("user_id", telegram_id)
            .gte("completed_at", day_start.isoformat())
            .execute()
        ).data or []

        return len(rows) > 0

    except Exception as exc:
        print("SESSION CHECK ERROR:", repr(exc), flush=True)
        return False


def checkin_reward(day_number):

    # Day 1 = 5, Day 2 = 7, Day 3 = 9, ...
    return 2 * day_number + 3


def checkin_state(telegram_id):

    today = india_today()
    yesterday = today - timedelta(days=1)

    latest = get_latest_checkin(telegram_id)

    claimed_today = False
    show_congrats = False
    streak_day = 0
    next_day = 1

    if latest:

        try:
            claim_date = date.fromisoformat(
                str(latest.get("claim_date"))
            )
            claimed_day = int(latest.get("day_number", 0))
        except (TypeError, ValueError):
            claim_date = None
            claimed_day = 0

        if claim_date == today:
            claimed_today = True
            streak_day = claimed_day
            next_day = claimed_day
            show_congrats = claimed_day >= CHECKIN_MAX_DAYS

        elif claim_date == yesterday:

            if claimed_day >= CHECKIN_MAX_DAYS:
                # Run finished yesterday: keep the congrats message
                # until a fresh run starts.
                show_congrats = True
                next_day = 1
            else:
                streak_day = claimed_day
                next_day = claimed_day + 1

    return {
        "claimed_today": claimed_today,
        "streak_day": streak_day,
        "next_day": next_day,
        "next_reward": checkin_reward(next_day),
        "session_completed_today": session_completed_on(
            telegram_id,
            today
        ),
        "show_congrats": show_congrats,
        "max_days": CHECKIN_MAX_DAYS
    }


# Streak bonus: 3 full auto-bot sessions in one IST day pays
# +20 bonus coins, once per day (autobot_streak_bonuses table,
# see autobot_upgrades.sql).
STREAK_SESSIONS_REQUIRED = 3
STREAK_BONUS_COINS = 20


def count_sessions_completed_today(telegram_id):
    try:
        day_start = datetime.combine(
            india_today(), datetime.min.time()
        ).replace(tzinfo=IST)
        rows = (
            supabase
            .table("auto_sessions")
            .select("id")
            .eq("user_id", telegram_id)
            .gte("completed_at", day_start.isoformat())
            .execute()
        ).data or []
        return len(rows)
    except Exception as exc:
        print("SESSION COUNT ERROR:", repr(exc), flush=True)
        return 0


def claim_streak_bonus(telegram_id):
    """Credit the daily streak bonus once. Returns coins paid."""
    today = india_today().isoformat()
    try:
        inserted = (
            supabase
            .table("autobot_streak_bonuses")
            .insert({
                "user_id": telegram_id,
                "bonus_date": today,
                "coins": STREAK_BONUS_COINS,
            })
            .execute()
        )
    except Exception as exc:
        # Unique violation = already paid today. Missing table =
        # autobot_upgrades.sql not run yet. Either way: no bonus,
        # session completion itself must not fail.
        print("STREAK BONUS INSERT:", repr(exc), flush=True)
        return 0
    if add_coins(telegram_id, STREAK_BONUS_COINS) is None:
        try:
            (
                supabase
                .table("autobot_streak_bonuses")
                .delete()
                .eq("user_id", telegram_id)
                .eq("bonus_date", today)
                .execute()
            )
        except Exception:
            pass
        return 0
    return STREAK_BONUS_COINS


@app.route("/api/autobot/start", methods=["POST"])
def autobot_start_session():

    user_data, telegram_id = authenticated_user()

    if not user_data:
        return jsonify({
            "ok": False,
            "error": "Telegram authentication failed."
        }), 401

    try:
        result = (
            supabase
            .table("auto_sessions")
            .insert({"user_id": telegram_id})
            .execute()
        )

        if not result.data:
            raise ValueError("No session row created")

        session_id = result.data[0].get("id")

    except Exception as exc:
        print("AUTOBOT START ERROR:", repr(exc), flush=True)

        return jsonify({
            "ok": False,
            "error":
                "Could not start a tracked session. "
                "Try again."
        }), 500

    return jsonify({
        "ok": True,
        "session_id": session_id,
        "plan": user_plan(get_user(telegram_id)),
        "session_seconds": plan_config(
            get_user(telegram_id)
        )["session_seconds"],
        "auto_solve_seconds": auto_solve_seconds(
            get_user(telegram_id)
        ),
        "daily_auto_cap": plan_config(
            get_user(telegram_id)
        )["daily_auto_cap"]
    })


@app.route("/api/autobot/complete", methods=["POST"])
def autobot_complete_session():

    user_data, telegram_id = authenticated_user()

    if not user_data:
        return jsonify({
            "ok": False,
            "error": "Telegram authentication failed."
        }), 401

    body = request.get_json(silent=True) or {}
    session_id = body.get("session_id")

    # Coins the frontend counted this session (display/notification
    # only; actual coins were credited per auto-solve).
    try:
        coins_earned = int(body.get("coins_earned") or 0)
    except (TypeError, ValueError):
        coins_earned = 0
    coins_earned = max(0, min(coins_earned, 1000))

    if not isinstance(session_id, str) or not session_id:
        return jsonify({
            "ok": False,
            "error": "Invalid session."
        }), 400

    try:
        result = (
            supabase
            .table("auto_sessions")
            .select("*")
            .eq("id", session_id)
            .eq("user_id", telegram_id)
            .limit(1)
            .execute()
        )

        row = result.data[0] if result.data else None

    except Exception as exc:
        print("AUTOBOT COMPLETE READ ERROR:", repr(exc), flush=True)
        row = None

    if not row:
        return jsonify({
            "ok": False,
            "error": "Session not found."
        }), 400

    if row.get("completed_at"):
        return jsonify({
            "ok": False,
            "error": "Session already completed."
        }), 400

    try:
        started_at = datetime.fromisoformat(
            str(row["started_at"])
        )

        if started_at.tzinfo is None:
            started_at = started_at.replace(tzinfo=timezone.utc)

    except (TypeError, ValueError):
        return jsonify({
            "ok": False,
            "error": "Session time is invalid."
        }), 400

    elapsed = (
        datetime.now(timezone.utc) - started_at
    ).total_seconds()

    if elapsed < auto_session_required_seconds(get_user(telegram_id)):
        return jsonify({
            "ok": False,
            "error":
                "Only full sessions count. "
                "Stopping early does not qualify."
        }), 400

    try:
        (
            supabase
            .table("auto_sessions")
            .update({
                "completed_at": datetime.now(
                    timezone.utc
                ).isoformat(),
                "coins_earned": coins_earned
            })
            .eq("id", session_id)
            .eq("user_id", telegram_id)
            .execute()
        )

    except Exception as exc:
        print("AUTOBOT COMPLETE ERROR:", repr(exc), flush=True)

        return jsonify({
            "ok": False,
            "error":
                "Could not record the session. "
                "Try again."
        }), 500

    # Streak bonus: 3 completed sessions in one IST day = +20
    # coins, once per day, server-enforced by the unique
    # (user_id, bonus_date) row in autobot_streak_bonuses.
    streak_bonus = 0
    sessions_today = count_sessions_completed_today(telegram_id)
    if sessions_today >= STREAK_SESSIONS_REQUIRED:
        streak_bonus = claim_streak_bonus(telegram_id)

    # Session-complete Telegram notification. Duplicate guard:
    # completed_at was already checked above (second call gets
    # "already completed"), plus notified_at is stamped when the
    # column exists (autobot_upgrades.sql).
    notified = False
    if not row.get("notified_at"):
        text = (
            "✅ Auto-bot session complete! "
            "+{} coins earned this session.".format(coins_earned)
        )
        if streak_bonus:
            text += (
                " 🎉 Streak bonus: +{} coins for {} sessions today!"
                .format(streak_bonus, sessions_today)
            )
        text += " Open the app to start another session."
        try:
            ok, _blocked = _idle_send(telegram_id, text)
            notified = bool(ok)
        except Exception as exc:
            print("SESSION NOTIFY ERROR:", repr(exc), flush=True)
        if notified:
            try:
                (
                    supabase
                    .table("auto_sessions")
                    .update({
                        "notified_at": datetime.now(
                            timezone.utc
                        ).isoformat()
                    })
                    .eq("id", session_id)
                    .execute()
                )
            except Exception:
                pass  # column may not exist yet; completed_at guard holds

    return jsonify({
        "ok": True,
        "message":
            "Session complete. You can claim "
            "your daily check-in bonus.",
        "coins_earned": coins_earned,
        "sessions_today": sessions_today,
        "streak_bonus": streak_bonus,
        "streak_required": STREAK_SESSIONS_REQUIRED,
        "notified": notified
    })


@app.route("/api/checkin/status", methods=["POST"])
def checkin_status():

    user_data, telegram_id = authenticated_user()

    if not user_data:
        return jsonify({
            "ok": False,
            "error": "Telegram authentication failed."
        }), 401

    state = checkin_state(telegram_id)
    state["ok"] = True

    return jsonify(state)


@app.route("/api/checkin/claim", methods=["POST"])
def checkin_claim():

    user_data, telegram_id = authenticated_user()

    if not user_data:
        return jsonify({
            "ok": False,
            "error": "Telegram authentication failed."
        }), 401

    with checkin_lock:

        state = checkin_state(telegram_id)

        if not state["session_completed_today"]:
            return jsonify({
                "ok": False,
                "error":
                    "Finish one full auto-bot session "
                    "first, then claim your bonus."
            }), 400

        if state["claimed_today"]:
            return jsonify({
                "ok": False,
                "error":
                    "Already claimed today. "
                    "Come back tomorrow."
            }), 400

        day_number = state["next_day"]
        coins = checkin_reward(day_number)
        today = india_today().isoformat()

        balance = earn_coins(telegram_id, coins, "checkin")

        if balance is None:
            return jsonify({
                "ok": False,
                "error":
                    "Could not save your reward. "
                    "Please check your balance."
            }), 500

        try:
            (
                supabase
                .table("checkins")
                .insert({
                    "user_id": telegram_id,
                    "day_number": day_number,
                    "claim_date": today,
                    "coins": coins
                })
                .execute()
            )

        except Exception as exc:
            print("CHECKIN CLAIM ERROR:", repr(exc), flush=True)

            return jsonify({
                "ok": False,
                "error":
                    "Already claimed today. "
                    "Come back tomorrow."
            }), 400

    return jsonify({
        "ok": True,
        "day_number": day_number,
        "coins": coins,
        "balance": balance,
        "congrats": day_number >= CHECKIN_MAX_DAYS,
        "message":
            "Day {} claimed: +{} coins!".format(
                day_number,
                coins
            )
    })


# =========================================================
# WITHDRAWAL PROGRESS API — balance vs unlock threshold
# =========================================================

WITHDRAW_FAST_TRACK_THRESHOLD = 100
WITHDRAW_FIRST_THRESHOLD = 500
WITHDRAW_LATER_THRESHOLD = 1000

# Payout methods (Nov 22): UPI keeps the 100/500/1000 ladder.
# PayPal and USDT are flat minimums (fee-driven, not laddered).
# $ display only: 50 coins = $0.01 (COINS_PER_USD = 5000 in index.html).
WITHDRAW_PAYPAL_MINIMUM = 25000   # $5.00
WITHDRAW_USDT_BSC_MINIMUM = 5000  # $1.00
WITHDRAW_USDT_TRC20_MINIMUM = 50000  # $10.00

PAYOUT_METHODS = ("UPI", "PayPal", "USDT")
USDT_NETWORKS = ("BSC", "TRC20")


def withdrawal_threshold(telegram_id):
    """100 coins for the first withdrawal, 500 for the second,
    1,000 for the third and later ones."""

    for column in ("telegram_id", "user_id"):
        try:
            result = (
                supabase
                .table("withdrawals")
                .select("id")
                .eq(column, telegram_id)
                .execute()
            )

            count = len(result.data or [])

            if count == 0:
                return WITHDRAW_FAST_TRACK_THRESHOLD

            if count == 1:
                return WITHDRAW_FIRST_THRESHOLD

            return WITHDRAW_LATER_THRESHOLD

        except Exception:
            continue

    return WITHDRAW_FAST_TRACK_THRESHOLD


@app.route("/api/withdraw/progress", methods=["POST"])
def withdraw_progress():

    user_data, telegram_id = authenticated_user()

    if not user_data:
        return jsonify({
            "ok": False,
            "error": "Telegram authentication failed."
        }), 401

    user = get_user(telegram_id)
    balance = int(float((user or {}).get("balance", 0) or 0))
    threshold = withdrawal_threshold(telegram_id)
    percent = min(100, int(balance * 100 / threshold)) if threshold else 0

    return jsonify({
        "ok": True,
        "balance": balance,
        "threshold": threshold,
        "percent": percent,
        "remaining": max(0, threshold - balance),
        "unlocked": balance >= threshold
    })


def payout_minimum(method, network, telegram_id):
    """Minimum coins for a withdrawal, by payout method.

    UPI follows the 100/500/1000 ladder; PayPal and USDT are flat
    minimums because their payout fees are fixed per transfer.
    """

    if method == "PayPal":
        return WITHDRAW_PAYPAL_MINIMUM

    if method == "USDT":
        if network == "TRC20":
            return WITHDRAW_USDT_TRC20_MINIMUM
        return WITHDRAW_USDT_BSC_MINIMUM

    return withdrawal_threshold(telegram_id)


def payout_minimum_message(method, network, telegram_id):
    """Human-readable minimum message for one method ($ display only)."""

    if method == "PayPal":
        return (
            "PayPal withdrawals need at least 25,000 coins ($5.00). "
            "PayPal is for users outside India."
        )

    if method == "USDT":
        if network == "TRC20":
            return "USDT (Tron) withdrawals need at least 50,000 coins ($10.00)."
        return "USDT (BSC) withdrawals need at least 5,000 coins ($1.00)."

    threshold = withdrawal_threshold(telegram_id)
    if threshold <= WITHDRAW_FAST_TRACK_THRESHOLD:
        return (
            "Your minimum withdrawal is "
            "100 coins ($0.02) for your first "
            "withdrawal, then 500 coins ($0.10), "
            "then 1,000 coins ($0.20)."
        )
    if threshold <= WITHDRAW_FIRST_THRESHOLD:
        return "Your minimum withdrawal is 500 coins ($0.10) for this withdrawal."
    return "Your minimum withdrawal is 1,000 coins ($0.20) for this withdrawal."


def validate_payout_details(method, details, network):
    """Return an error string, or None when the details look valid."""

    if method == "UPI":
        if (
            len(details) < 3
            or len(details) > 200
            or any(character.isspace() for character in details)
        ):
            return "Enter a valid UPI ID without spaces."
        return None

    if method == "PayPal":
        if (
            len(details) > 254
            or " " in details
            or not re.match(r"^[^@\s]+@[^@\s]+\.[^@\s]+$", details)
        ):
            return "Enter a valid PayPal email address."
        return None

    if method == "USDT":
        if network == "BSC":
            if not re.match(r"^0x[0-9a-fA-F]{40}$", details):
                return (
                    "Enter a valid BSC (BEP20) USDT address "
                    "(starts with 0x, 42 characters)."
                )
            return None
        if network == "TRC20":
            if not re.match(r"^T[1-9A-HJ-NP-Za-km-z]{33}$", details):
                return (
                    "Enter a valid Tron (TRC20) USDT address "
                    "(starts with T, 34 characters)."
                )
            return None
        return "Choose a network: BSC or Tron."

    return "Choose a payout method: UPI, PayPal or USDT."


# =========================================================
# WITHDRAWAL API
# =========================================================

@app.route("/api/withdraw", methods=["POST"])
def request_withdrawal():

    user_data, telegram_id = authenticated_user()

    if not user_data:
        return jsonify({
            "ok": False,
            "error":
                "Telegram authentication failed. "
                "Reopen the app from Telegram."
        }), 401

    body = request.get_json(silent=True) or {}

    raw_coins = body.get("coins")

    # Payout method: UPI, PayPal or USDT. A body with no method at
    # all is the legacy frontend (it only sent "upi"), so UPI.
    raw_method = body.get("payout_method")
    method = None
    if raw_method is None:
        method = "UPI"
    elif isinstance(raw_method, str):
        method_lookup = {
            "upi": "UPI",
            "paypal": "PayPal",
            "usdt": "USDT",
        }
        method = method_lookup.get(raw_method.strip().lower())

    if method is None:
        return jsonify({
            "ok": False,
            "error": "Choose a payout method: UPI, PayPal or USDT."
        }), 400

    # Network matters only for USDT (BSC or Tron). It is ignored
    # for UPI and PayPal.
    network = None
    if method == "USDT":
        raw_network = body.get("network")
        if isinstance(raw_network, str):
            network_lookup = {
                "bsc": "BSC",
                "bep20": "BSC",
                "trc20": "TRC20",
                "tron": "TRC20",
            }
            network = network_lookup.get(raw_network.strip().lower())

        if network is None:
            return jsonify({
                "ok": False,
                "error": "Choose a network: BSC or Tron."
            }), 400

    # Details field: "payout_details" from the new frontend,
    # falling back to the legacy "upi" key.
    raw_details = body.get("payout_details")
    if raw_details is None:
        raw_details = body.get("upi")

    if not isinstance(raw_details, str):
        return jsonify({
            "ok": False,
            "error": "Enter your payout details."
        }), 400

    details = raw_details.strip()

    if isinstance(raw_coins, bool):
        return jsonify({
            "ok": False,
            "error": "Enter a valid coin amount."
        }), 400

    try:
        coins = int(raw_coins)

    except (TypeError, ValueError, OverflowError):
        return jsonify({
            "ok": False,
            "error": "Enter a valid whole number of coins."
        }), 400

    if (
        isinstance(raw_coins, float)
        and not raw_coins.is_integer()
    ):
        return jsonify({
            "ok": False,
            "error": "Enter a whole number of coins."
        }), 400

    if (
        isinstance(raw_coins, str)
        and str(coins) != raw_coins.strip()
    ):
        return jsonify({
            "ok": False,
            "error": "Enter a valid whole number of coins."
        }), 400

    if coins <= 0 or coins > 1000000000:
        return jsonify({
            "ok": False,
            "error": "Invalid withdrawal amount."
        }), 400

    if coins % 50 != 0:
        return jsonify({
            "ok": False,
            "error":
                "The amount must be a multiple of 50 coins."
        }), 400

    details_error = validate_payout_details(method, details, network)
    if details_error is not None:
        return jsonify({
            "ok": False,
            "error": details_error
        }), 400

    # Per-method minimum, checked here before the RPC so the user
    # gets the right message for the method they picked. The RPC
    # enforces the same rule again as the final guard.
    minimum = payout_minimum(method, network, telegram_id)
    if coins < minimum:
        return jsonify({
            "ok": False,
            "error": payout_minimum_message(method, network, telegram_id)
        }), 400

    try:
        result = supabase.rpc(
            "create_withdrawal",
            {
                "p_telegram_id": telegram_id,
                "p_coins": coins,
                "p_payout_details": details,
                "p_payout_method": method,
                "p_network": network,
            }
        ).execute()

        withdrawal_id = result.data

        if isinstance(withdrawal_id, list) and withdrawal_id:
            withdrawal_id = withdrawal_id[0]

        return jsonify({
            "ok": True,
            "message": "Withdrawal request submitted successfully!",
            "withdrawal_id": withdrawal_id,
            "coins": coins,
            "amount_inr": coins / 50,
            "amount_usd": coins / 5000,
            "payout_method": method,
            "network": network,
            "status": "pending"
        }), 200

    except Exception as exc:

        print("WITHDRAWAL ERROR:", repr(exc), flush=True)

        error_text = str(exc)

        if "Minimum withdrawal is" in error_text:
            return jsonify({
                "ok": False,
                "error": payout_minimum_message(method, network, telegram_id)
            }), 400

        if "Insufficient balance" in error_text:
            return jsonify({
                "ok": False,
                "error":
                    "You don't have enough coins "
                    "for this withdrawal."
            }), 400

        if "multiple of 50" in error_text:
            return jsonify({
                "ok": False,
                "error":
                    "The amount must be a multiple "
                    "of 50 coins."
            }), 400

        if "Invalid UPI details" in error_text:
            return jsonify({
                "ok": False,
                "error": "Please enter valid UPI details."
            }), 400

        if "Invalid PayPal email" in error_text:
            return jsonify({
                "ok": False,
                "error": "Please enter a valid PayPal email address."
            }), 400

        if "Invalid USDT address" in error_text:
            return jsonify({
                "ok": False,
                "error": "Please enter a valid USDT wallet address."
            }), 400

        if "Invalid payout method" in error_text:
            return jsonify({
                "ok": False,
                "error": "Choose a payout method: UPI, PayPal or USDT."
            }), 400

        if "Invalid network" in error_text:
            return jsonify({
                "ok": False,
                "error": "Choose a network: BSC or Tron."
            }), 400

        if "User account not found" in error_text:
            return jsonify({
                "ok": False,
                "error": "User account not found."
            }), 500

        return jsonify({
            "ok": False,
            "error": "Withdrawal failed. Please try again."
        }), 500


# =========================================================
# REFERRAL STATS API
# =========================================================

@app.route("/api/referral/stats", methods=["POST"])
def referral_stats():

    if not REFERRALS_ENABLED:
        return jsonify({"ok": False, "error": "Referrals are not enabled."}), 404

    user_data, telegram_id = authenticated_user()

    if not user_data:
        return jsonify({
            "ok": False,
            "error": "Telegram authentication failed."
        }), 401

    friends = 0
    earned_total = 0.0
    try:
        rows = (
            supabase
            .table("users")
            .select("telegram_id")
            .eq("referred_by", telegram_id)
            .execute()
        ).data or []
        friends = len(rows)
    except Exception as exc:
        print("REFERRAL FRIENDS ERROR:", repr(exc), flush=True)

    try:
        rows = (
            supabase
            .table("referral_earnings")
            .select("commission")
            .eq("referrer_id", telegram_id)
            .execute()
        ).data or []
        earned_total = round(
            sum(float(r.get("commission") or 0) for r in rows), 2
        )
    except Exception as exc:
        print("REFERRAL TOTAL ERROR:", repr(exc), flush=True)

    return jsonify({
        "ok": True,
        "referral_link":
            "https://t.me/{}?start=ref_{}".format(
                BOT_USERNAME, telegram_id
            ),
        "friends": friends,
        "earned_total": earned_total,
        "commission_rate_percent": int(REFERRAL_RATE * 100),
        "daily_cap_coins": REFERRAL_DAILY_CAP_COINS
    })


# =========================================================
# RECENT WITHDRAWALS FEED (privacy-safe, paid only)
# =========================================================
# Status semantics from withdrawals_*.sql: rows are inserted as
# 'pending'; 'paid' is the completed state (pending/paid counting
# rule in v2/v3). Only 'paid' rows are shown. Usernames are
# masked; payout_details (UPI id / wallet) is never selected.

def mask_username(name):
    text = str(name or "").strip()
    if len(text) <= 2:
        return (text[:1] + "***") if text else "***"
    return text[:2] + "***"


@app.route("/api/withdrawals/recent", methods=["POST"])
def recent_withdrawals():

    user_data, telegram_id = authenticated_user()

    if not user_data:
        return jsonify({
            "ok": False,
            "error": "Telegram authentication failed."
        }), 401

    rows = []
    try:
        rows = (
            supabase
            .table("withdrawals")
            .select(
                "telegram_id, coins_requested, "
                "payout_method, status, created_at"
            )
            .eq("status", "paid")
            .order("created_at", desc=True)
            .limit(20)
            .execute()
        ).data or []
    except Exception as exc:
        print("RECENT WITHDRAWALS ERROR:", repr(exc), flush=True)
        try:
            rows = (
                supabase
                .table("withdrawals")
                .select(
                    "telegram_id, coins_requested, "
                    "payout_method, status"
                )
                .eq("status", "paid")
                .order("id", desc=True)
                .limit(20)
                .execute()
            ).data or []
        except Exception as exc2:
            print("RECENT WITHDRAWALS FALLBACK ERROR:",
                  repr(exc2), flush=True)
            rows = []

    # Resolve usernames in one query; never expose full names.
    names = {}
    ids = []
    for row in rows:
        try:
            ids.append(int(row.get("telegram_id")))
        except (TypeError, ValueError):
            continue
    if ids:
        try:
            user_rows = (
                supabase
                .table("users")
                .select("telegram_id, username")
                .in_("telegram_id", ids)
                .execute()
            ).data or []
            for user_row in user_rows:
                names[int(user_row["telegram_id"])] = \
                    user_row.get("username")
        except Exception as exc:
            print("RECENT WITHDRAWALS NAMES ERROR:",
                  repr(exc), flush=True)

    now = datetime.now(timezone.utc)
    items = []
    for row in rows:
        try:
            coins = float(row.get("coins_requested") or 0)
        except (TypeError, ValueError):
            continue
        minutes_ago = None
        created = _idle_parse_ts(row.get("created_at"))
        if created:
            minutes_ago = max(
                0, int((now - created).total_seconds() // 60)
            )
        items.append({
            "user": mask_username(
                names.get(int(row["telegram_id"]))
                if str(row.get("telegram_id", "")).isdigit()
                else None
            ),
            "amount_usd": round(coins / 5000, 2),
            "coins": int(coins),
            "method": row.get("payout_method") or "UPI",
            "minutes_ago": minutes_ago
        })

    return jsonify({"ok": True, "withdrawals": items})


# =========================================================
# LIVE STATS API (real backend data only)
# =========================================================

def _live_stats_fallback():
    """Pre-stats.sql fallback: exact member count + in-memory
    online users. Counter totals are omitted, never estimated."""
    stats = {"online_now": len(online_user_ids_memory())}
    try:
        result = (
            supabase
            .table("users")
            .select("telegram_id", count="exact")
            .limit(1)
            .execute()
        )
        if result.count is not None:
            stats["total_members"] = int(result.count)
    except Exception as exc:
        print("LIVE STATS FALLBACK ERROR:", repr(exc), flush=True)
    return stats


def get_live_stats():
    now = time.time()
    with activity_lock:
        cached = live_stats_cache.get("data")
        if cached is not None and now - live_stats_cache.get("at", 0) < LIVE_STATS_CACHE_SECONDS:
            # Online presence can change inside the cache window;
            # refresh that one real number from memory/DB union
            # stored in the cached payload.
            data = dict(cached)
            db_ids = set(data.pop("_online_ids", []))
            data["online_now"] = len(db_ids | online_user_ids_memory(now))
            return data
    try:
        result = supabase.rpc("get_live_stats", {}).execute()
        row = result.data
        if isinstance(row, list):
            row = row[0] if row else {}
        if not isinstance(row, dict) or not row:
            raise ValueError("Empty live stats RPC result")
        db_online_ids = set()
        for uid in row.get("online_ids") or []:
            try:
                db_online_ids.add(int(uid))
            except (TypeError, ValueError):
                continue
        stats = {
            "online_now": len(db_online_ids | online_user_ids_memory(now)),
            "total_members": int(row.get("total_members") or 0),
            # Documented owner-reported seed + real post-deploy solves.
            "total_captchas_solved": CAPTCHAS_SOLVED_SEED + int(
                row.get("captchas_solved_after_seed") or 0
            ),
            # Counter starts at stats.sql deploy; frontend labels
            # this as live credited coins, not all-time paid out.
            "total_coins_credited": float(
                row.get("coins_credited_after_counter_start") or 0
            ),
            "total_paid_inr": PAID_TO_USERS_SEED_INR + float(
                row.get("paid_inr_after_seed") or 0
            ),
            "_online_ids": sorted(db_online_ids),
        }
    except Exception as exc:
        print("LIVE STATS RPC ERROR:", repr(exc), flush=True)
        stats = _live_stats_fallback()
        stats["_online_ids"] = sorted(online_user_ids_memory(now))
    with activity_lock:
        live_stats_cache["at"] = now
        live_stats_cache["data"] = dict(stats)
    stats.pop("_online_ids", None)
    return stats


@app.route("/api/stats/live", methods=["POST"])
def live_stats():
    user_data, telegram_id = authenticated_user()
    if not user_data:
        return jsonify({
            "ok": False,
            "error": "Telegram authentication failed."
        }), 401
    touch_activity(telegram_id, persist=True)
    stats = get_live_stats()
    # The caller is definitionally active now, even if a cached
    # aggregate predates their first call in this process.
    stats["online_now"] = max(1, int(stats.get("online_now") or 0))
    return jsonify({"ok": True, **stats})


# =========================================================
# BOT SETUP & MAIN
# =========================================================

async def setup_telegram_bot():
    """Create the Telegram bot and register its commands."""

    bot_app = Application.builder().token(BOT_TOKEN).build()

    bot_app.add_handler(
        CommandHandler("start", start_command)
    )
    bot_app.add_handler(
        CommandHandler("help", help_command)
    )
    bot_app.add_handler(
        CommandHandler("balance", balance_command)
    )

    return bot_app


async def main():
    """Initialize the bot and start receiving Telegram updates."""

    bot_app = await setup_telegram_bot()

    async with bot_app:

        await bot_app.start()

        if bot_app.updater is None:
            raise RuntimeError(
                "Telegram updater is not available."
            )

        await bot_app.updater.start_polling()

        print(
            "Telegram bot started successfully; "
            "polling for updates.",
            flush=True
        )

        try:
            await asyncio.Event().wait()

        finally:
            if bot_app.updater.running:
                await bot_app.updater.stop()

            if bot_app.running:
                await bot_app.stop()


# =========================================================
# DAILY REMINDER — every user, once a day (owner rule, Oct 22)
# =========================================================
# A background thread scans every 4 hours and messages EVERY registered
# user who has not been reminded in the last 24 hours — whether or not
# they ever ran the auto-bot. Max 1 message per user per 24h; users who
# blocked the bot are skipped forever. State lives in the
# `idle_reminders` Supabase table (durable across restarts/sleeps).
# First scan after deploy messages everyone once (launch wave).

IDLE_REMINDER_MESSAGE = (
    "\u23f8\ufe0f You're not earning right now. "
    "Open the app and tap Start Bot to keep earning."
)
IDLE_COOLDOWN_HOURS = 24
IDLE_SCAN_EVERY_SECS = 4 * 3600


def _idle_send(chat_id, text):
    import urllib.request
    import urllib.error
    payload = json.dumps({"chat_id": chat_id, "text": text}).encode("utf-8")
    req = urllib.request.Request(
        "https://api.telegram.org/bot%s/sendMessage" % BOT_TOKEN,
        data=payload,
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=30) as resp:
            data = json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        try:
            data = json.loads(exc.read().decode("utf-8", "replace"))
        except Exception:
            return (False, False)
    except Exception:
        return (False, False)
    if data.get("ok"):
        return (True, False)
    desc = str(data.get("description", ""))
    if data.get("error_code") == 403 or "blocked" in desc.lower():
        return (False, True)
    return (False, False)


def _idle_parse_ts(raw):
    if not raw:
        return None
    try:
        dt = datetime.fromisoformat(str(raw).replace("Z", "+00:00"))
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def idle_reminder_scan():
    now = datetime.now(timezone.utc)
    cool_cutoff = now - timedelta(hours=IDLE_COOLDOWN_HOURS)
    try:
        rows = supabase.table("users") \
            .select("telegram_id") \
            .limit(100000).execute().data or []
    except Exception as exc:
        print("daily reminder: users read failed:", exc, flush=True)
        return
    user_ids = []
    for row in rows:
        try:
            user_ids.append(int(row.get("telegram_id")))
        except (TypeError, ValueError):
            continue
    try:
        state_rows = supabase.table("idle_reminders") \
            .select("user_id,last_reminded_at,blocked") \
            .execute().data or []
    except Exception as exc:
        # Table not created yet (owner runs idle_reminders.sql once) — skip
        # quietly until then; the scan activates on the next cycle.
        print("daily reminder: state table unavailable:", exc, flush=True)
        return
    state = {}
    for row in state_rows:
        try:
            state[int(row["user_id"])] = row
        except (TypeError, ValueError, KeyError):
            continue
    sent = 0
    for uid in user_ids:
        st = state.get(uid) or {}
        if st.get("blocked"):
            continue
        last = _idle_parse_ts(st.get("last_reminded_at"))
        if last and last > cool_cutoff:
            continue
        ok, blocked = _idle_send(uid, IDLE_REMINDER_MESSAGE)
        try:
            if blocked:
                supabase.table("idle_reminders").upsert(
                    {"user_id": uid, "blocked": True},
                    on_conflict="user_id").execute()
            elif ok:
                supabase.table("idle_reminders").upsert(
                    {"user_id": uid,
                     "last_reminded_at": now.isoformat(),
                     "streak_count": 0,
                     "blocked": False},
                    on_conflict="user_id").execute()
                sent += 1
        except Exception as exc:
            print("daily reminder: state write failed:", exc, flush=True)
    print("daily reminder done: %d users checked, %d reminded"
          % (len(user_ids), sent), flush=True)


# =========================================================
# STOPPED-EARNING ALERT — 3 hours after the auto-bot stops
# (owner pick, Nov 16)
# =========================================================
# Same 4-hour scan cycle as the daily reminder. Only users who
# actually ran the auto-bot: if their latest session ended 3+ hours
# ago and no new session started since, send one alert. Max 1 per
# user per 24h, sharing the `idle_reminders.last_reminded_at`
# cooldown with the daily reminder, so nobody ever gets both
# messages on the same day. Blocked users are skipped forever.
# A session that was never completed counts as ended 60 minutes
# after it started (longest plan; user closed the app mid-session).

STOPPED_ALERT_AFTER_HOURS = 3
STOPPED_EARNING_MESSAGE = (
    "\u23f8\ufe0f Your auto-bot stopped \u2014 you're not earning "
    "right now. Open the app and tap Start Bot to start earning again."
)


def stopped_earning_scan():
    now = datetime.now(timezone.utc)
    stop_cutoff = now - timedelta(hours=STOPPED_ALERT_AFTER_HOURS)
    cool_cutoff = now - timedelta(hours=IDLE_COOLDOWN_HOURS)
    try:
        rows = supabase.table("auto_sessions") \
            .select("user_id,started_at,completed_at") \
            .limit(5000).execute().data or []
    except Exception as exc:
        print("stopped alert: sessions read failed:", exc, flush=True)
        return
    # Latest session end per user: completed_at, else started_at + 60 min.
    last_end = {}
    for row in rows:
        try:
            uid = int(row.get("user_id"))
        except (TypeError, ValueError):
            continue
        started = _idle_parse_ts(row.get("started_at"))
        if not started:
            continue
        completed = _idle_parse_ts(row.get("completed_at"))
        end = completed or (started + timedelta(minutes=60))
        if uid not in last_end or end > last_end[uid]:
            last_end[uid] = end
    if not last_end:
        print("stopped alert done: no sessions yet", flush=True)
        return
    try:
        state_rows = supabase.table("idle_reminders") \
            .select("user_id,last_reminded_at,blocked") \
            .execute().data or []
    except Exception as exc:
        print("stopped alert: state table unavailable:", exc, flush=True)
        return
    state = {}
    for row in state_rows:
        try:
            state[int(row["user_id"])] = row
        except (TypeError, ValueError, KeyError):
            continue
    stopped = 0
    sent = 0
    for uid, end in last_end.items():
        if end > stop_cutoff:
            continue  # stopped less than 3 hours ago
        stopped += 1
        st = state.get(uid) or {}
        if st.get("blocked"):
            continue
        last = _idle_parse_ts(st.get("last_reminded_at"))
        if last and last > cool_cutoff:
            continue  # already reminded in the last 24h
        ok, blocked = _idle_send(uid, STOPPED_EARNING_MESSAGE)
        try:
            if blocked:
                supabase.table("idle_reminders").upsert(
                    {"user_id": uid, "blocked": True},
                    on_conflict="user_id").execute()
            elif ok:
                supabase.table("idle_reminders").upsert(
                    {"user_id": uid,
                     "last_reminded_at": now.isoformat(),
                     "streak_count": 0,
                     "blocked": False},
                    on_conflict="user_id").execute()
                sent += 1
        except Exception as exc:
            print("stopped alert: state write failed:", exc, flush=True)
    print("stopped alert done: %d users stopped 3h+, %d alerted"
          % (stopped, sent), flush=True)


def idle_reminder_loop():
    time.sleep(5 * 60)  # let boot finish; first scan ~5 min after start
    while True:
        try:
            stopped_earning_scan()  # targeted alert first, shares 24h cooldown
        except Exception as exc:
            print("stopped alert error:", exc, flush=True)
        try:
            idle_reminder_scan()
        except Exception as exc:
            print("idle scan error:", exc, flush=True)
        time.sleep(IDLE_SCAN_EVERY_SECS)


# =========================================================
# START FLASK AND TELEGRAM
# =========================================================

if __name__ == "__main__":

    def run_flask():
        port = int(os.environ.get("PORT", "10000"))

        app.run(
            host="0.0.0.0",
            port=port,
            debug=False,
            use_reloader=False
        )

    flask_thread = threading.Thread(
        target=run_flask,
        daemon=True
    )

    flask_thread.start()

    idle_thread = threading.Thread(
        target=idle_reminder_loop,
        daemon=True
    )

    idle_thread.start()

    try:
        asyncio.run(main())

    except KeyboardInterrupt:
        print("Bot stopped.", flush=True)
