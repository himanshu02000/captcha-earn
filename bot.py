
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
from urllib.parse import parse_qsl, urlencode
import urllib.request
import urllib.error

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
# ONLINE NOW (real authenticated activity only)
# =========================================================
ONLINE_WINDOW_SECONDS = 10 * 60
activity_lock = threading.Lock()
last_seen_memory = {}
last_seen_persisted = {}


def touch_activity(telegram_id, persist=False):
    """Record a real authenticated API call.

    Memory updates on every authenticated call. last_seen_at is
    persisted at most once a minute per user, and only from the
    online-strip poll, so presence survives restarts without a
    database write on every solve. Fails open if the column is
    unavailable.
    """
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
    cutoff = now - ONLINE_WINDOW_SECONDS
    with activity_lock:
        stale = [
            uid for uid, seen in last_seen_memory.items()
            if seen < cutoff
        ]
        for uid in stale:
            last_seen_memory.pop(uid, None)
        return set(last_seen_memory.keys())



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


def ensure_user(telegram_id, username=None):

    user = get_user(telegram_id)

    if user:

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

    except Exception as exc:
        print("CREATE USER ERROR:", repr(exc), flush=True)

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


def make_captcha_svg(text, dark=False):

    width = 560
    height = 180

    parts = [
        f'<svg xmlns="http://www.w3.org/2000/svg" '
        f'viewBox="0 0 {width} {height}" '
        f'width="{width}" height="{height}">',
        '<rect width="100%" height="100%" '
        f'rx="18" fill="{"#101f38" if dark else "#f7fafc"}"/>'
    ]

    # Background noise
    for _ in range(90):

        x = secrets.randbelow(width)
        y = secrets.randbelow(height)
        r = 1 + secrets.randbelow(3)
        opacity = 0.15 + secrets.randbelow(45) / 100

        parts.append(
            f'<circle cx="{x}" cy="{y}" '
            f'r="{r}" fill="{"#7fb3f5" if dark else "#334155"}" '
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
            f'stroke="{"#5b7fa6" if dark else "#64748b"}" '
            f'stroke-width="{stroke_width}" '
            f'opacity="0.45"/>'
        )

    # CAPTCHA characters
    dark_letter_colors = (
        "#e6eef8", "#7fb3f5", "#f87171", "#4ade80", "#c084fc",
    )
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
            f'fill="{secrets.choice(dark_letter_colors) if dark else "#111827"}" '
            f'transform="rotate({rotation} {x} {y}) '
            f'skewX({skew})">'
            f'{html.escape(char)}'
            f'</text>'
        )

    # Foreground curves
    parts.append(
        '<path d="M10 40 C120 100, 190 5, '
        '290 55 S450 125, 550 35" '
        f'fill="none" stroke="{"#9db1c9" if dark else "#1f2937"}" '
        'stroke-width="3" opacity="0.35"/>'
    )

    parts.append(
        '<path d="M5 145 C110 90, 190 165, '
        '310 120 S450 55, 555 135" '
        f'fill="none" stroke="{"#7c90ab" if dark else "#475569"}" '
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

# Bright letters on dark navy (#101F38, matches dark-mode cards)
CAPTCHA_LETTER_COLORS_DARK = (
    (230, 238, 248),
    (127, 179, 245),
    (248, 113, 113),
    (74, 222, 128),
    (192, 132, 252),
    (245, 197, 81),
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


def make_captcha_png(text, dark=False):
    """Return PNG bytes for the captcha text, or None if Pillow
    is unavailable/fails (caller falls back to SVG)."""
    try:
        from PIL import Image, ImageDraw, ImageFilter
    except Exception:
        return None

    try:
        width, height = 560, 180
        bg = (16, 31, 56) if dark else (245, 246, 248)
        img = Image.new("RGB", (width, height), bg)
        draw = ImageDraw.Draw(img)

        # Noise dots
        for _ in range(1400):
            if dark:
                shade = 60 + secrets.randbelow(70)
                fill = (shade // 2, shade, shade + 40)
            else:
                shade = 150 + secrets.randbelow(60)
                fill = (shade, shade, shade)
            draw.point(
                (secrets.randbelow(width), secrets.randbelow(height)),
                fill=fill,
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
                fill=secrets.choice(
                    CAPTCHA_LETTER_COLORS_DARK if dark
                    else CAPTCHA_LETTER_COLORS
                ) + (255,),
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
            if dark:
                shade = 90 + secrets.randbelow(70)
                line_fill = (shade // 2, shade, shade + 45)
            else:
                shade = 120 + secrets.randbelow(70)
                line_fill = (shade, shade, shade)
            draw.line(points, fill=line_fill, width=2)

        # Slight sine warp, like classic captchas
        warped = Image.new("RGB", (width, height), bg)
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


def make_captcha_image_data_uri(text, dark=False):
    png = make_captcha_png(text, dark=dark)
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

    user = ensure_user(
        telegram_user.id,
        telegram_user.username or telegram_user.first_name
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
        "PayPal — 5,000 coins ($1.00), for users outside India. "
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
        "balance": user.get("balance", 0) or 0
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
    # Dark-mode clients ask for a dark captcha image; missing/
    # anything else = light, so old cached frontends are unaffected.
    body = request.get_json(silent=True) or {}
    dark_captcha = body.get("theme") == "dark"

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
        "captcha_image": make_captcha_image_data_uri(
            captcha_text, dark=dark_captcha
        ),
        "captcha_svg": make_captcha_svg(captcha_text, dark=dark_captcha),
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

    balance = add_one_coin(telegram_id)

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

    balance = add_one_coin(telegram_id)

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

    balance = add_one_coin(telegram_id)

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
# A full 25-minute auto-bot session unlocks one claim per day.
# Rewards: day 1 = 5 coins, day 2 = 7 coins, ... (2 * day + 3).
# A 14-day streak pays 252 coins; missing a day restarts it.
# =========================================================

IST = timezone(timedelta(hours=5, minutes=30))

CHECKIN_MAX_DAYS = 14

# A session only counts if it ran at least this long. 25 minutes
# with a 30-second tolerance for clock drift.
AUTO_SESSION_REQUIRED_SECONDS = 24 * 60 + 30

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
        "session_id": session_id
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

    if elapsed < AUTO_SESSION_REQUIRED_SECONDS:
        return jsonify({
            "ok": False,
            "error":
                "Only full 25-minute sessions count. "
                "Stopping early does not qualify."
        }), 400

    try:
        (
            supabase
            .table("auto_sessions")
            .update({
                "completed_at": datetime.now(
                    timezone.utc
                ).isoformat()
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

    return jsonify({
        "ok": True,
        "message":
            "Session complete. You can claim "
            "your daily check-in bonus."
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
                    "Finish one full 25-minute auto-bot session "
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

        balance = add_coins(telegram_id, coins)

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
WITHDRAW_PAYPAL_MINIMUM = 5000   # $1.00
WITHDRAW_USDT_BSC_MINIMUM = 5000  # $1.00
WITHDRAW_USDT_TRC20_MINIMUM = 50000  # $10.00
WITHDRAW_FAUCETPAY_MINIMUM = 500    # $0.10, instant micro-payout

# FaucetPay instant USDT (Dec 19, 2026). API key comes ONLY from
# the Render environment (FAUCETPAY_API_KEY), never from code/chat.
# Without it the endpoint returns 503 and nothing else changes.
FAUCETPAY_API_BASE = "https://faucetpay.io/api/v1"
# FaucetPay counts EVERY coin in 1/10^8 units (satoshi-style),
# including USDT even though the chain uses 6 decimals. So
# $0.10 = 10,000,000 units; 500 coins = $0.10 at 5,000 coins/$1.
# Verify with one tiny test payout to the owner's own FaucetPay
# account before announcing this to users.
FAUCETPAY_USDT_UNITS_PER_USDT = 100_000_000
FAUCETPAY_DAILY_LIMIT = 3  # instant withdrawals per user per IST day
faucetpay_inflight_lock = threading.Lock()
faucetpay_inflight_users = set()

PAYOUT_METHODS = ("UPI", "PayPal", "USDT", "FaucetPay")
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

    if method == "FaucetPay":
        return WITHDRAW_FAUCETPAY_MINIMUM

    if method == "USDT":
        if network == "TRC20":
            return WITHDRAW_USDT_TRC20_MINIMUM
        return WITHDRAW_USDT_BSC_MINIMUM

    return withdrawal_threshold(telegram_id)


def payout_minimum_message(method, network, telegram_id):
    """Human-readable minimum message for one method ($ display only)."""

    if method == "PayPal":
        return (
            "PayPal withdrawals need at least 5,000 coins ($1.00). "
            "PayPal is for users outside India."
        )

    if method == "USDT":
        if network == "TRC20":
            return "USDT (Tron) withdrawals need at least 50,000 coins ($10.00)."
        return "USDT (BSC) withdrawals need at least 5,000 coins ($1.00)."

    if method == "FaucetPay":
        return (
            "USDT Instant (FaucetPay) withdrawals need at least "
            "500 coins ($0.10)."
        )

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

    if method == "FaucetPay":
        # FaucetPay email or username, no spaces.
        if (
            len(details) < 3
            or len(details) > 254
            or any(character.isspace() for character in details)
            or not re.match(r"^[A-Za-z0-9._%+\-@]+$", details)
        ):
            return "Enter your FaucetPay email or username."
        return None

    return "Choose a payout method: UPI, PayPal, USDT or USDT Instant."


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
# FAUCETPAY INSTANT USDT WITHDRAWAL API
# =========================================================

class FaucetPayError(Exception):
    """FaucetPay answered with an error status (definite failure)."""

    def __init__(self, status, message):
        super().__init__(message)
        self.status = status
        self.message = message


def faucetpay_api(path, fields):
    """POST form-encoded to FaucetPay v1; return parsed JSON dict.

    Raises FaucetPayError when FaucetPay itself reports an error
    status. Transport problems (timeout/DNS) raise urllib errors,
    which callers treat as "unknown outcome" for /send.
    """
    payload = dict(fields)
    payload["api_key"] = os.environ.get("FAUCETPAY_API_KEY", "")
    data = urlencode(payload).encode("utf-8")
    req = urllib.request.Request(
        FAUCETPAY_API_BASE + path,
        data=data,
        headers={"Content-Type": "application/x-www-form-urlencoded"},
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=20) as resp:
            body = json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        # FaucetPay still returns its JSON envelope on HTTP errors.
        try:
            body = json.loads(exc.read().decode("utf-8", "replace"))
        except Exception:
            raise FaucetPayError(exc.code, "FaucetPay request failed.")
    if not isinstance(body, dict):
        raise FaucetPayError(0, "Unexpected FaucetPay response.")
    if int(body.get("status", 0) or 0) != 200:
        raise FaucetPayError(
            int(body.get("status", 0) or 0),
            str(body.get("message", "FaucetPay request failed.")),
        )
    return body


def faucetpay_refund(withdrawal_id, telegram_id, coins):
    """Refund a failed instant withdrawal and mark it failed.

    Prefers the atomic refund_withdrawal RPC (faucetpay.sql); falls
    back to crediting the balance + status update directly.
    Returns True when the coins are back.
    """
    try:
        result = supabase.rpc(
            "refund_withdrawal",
            {"p_withdrawal_id": withdrawal_id},
        ).execute()
        data = result.data
        if data is True or (isinstance(data, list) and data and data[0] is True):
            return True
    except Exception as exc:
        print("FAUCETPAY REFUND RPC ERROR:", repr(exc), flush=True)
    try:
        credited = add_coins(telegram_id, coins)
        (
            supabase.table("withdrawals")
            .update({"status": "failed"})
            .eq("id", withdrawal_id)
            .execute()
        )
        return credited is not None
    except Exception as exc:
        print("FAUCETPAY REFUND ERROR:", repr(exc), flush=True)
        return False


@app.route("/api/withdraw/faucetpay", methods=["POST"])
def request_faucetpay_withdrawal():
    user_data, telegram_id = authenticated_user()
    if not user_data:
        return jsonify({
            "ok": False,
            "error": "Telegram authentication failed. Reopen the app from Telegram."
        }), 401

    if not os.environ.get("FAUCETPAY_API_KEY"):
        return jsonify({
            "ok": False,
            "error": "Instant withdrawal is not enabled yet. Please use another method for now."
        }), 503

    body = request.get_json(silent=True) or {}
    raw_coins = body.get("coins")
    raw_details = body.get("payout_details")
    if not isinstance(raw_details, str):
        return jsonify({"ok": False, "error": "Enter your FaucetPay email or username."}), 400
    details = raw_details.strip()

    if isinstance(raw_coins, bool):
        return jsonify({"ok": False, "error": "Enter a valid coin amount."}), 400
    try:
        coins = int(raw_coins)
    except (TypeError, ValueError, OverflowError):
        return jsonify({"ok": False, "error": "Enter a valid whole number of coins."}), 400
    if isinstance(raw_coins, float) and not raw_coins.is_integer():
        return jsonify({"ok": False, "error": "Enter a whole number of coins."}), 400
    if isinstance(raw_coins, str) and str(coins) != raw_coins.strip():
        return jsonify({"ok": False, "error": "Enter a valid whole number of coins."}), 400
    if coins <= 0 or coins > 1000000000:
        return jsonify({"ok": False, "error": "Invalid withdrawal amount."}), 400
    if coins % 50 != 0:
        return jsonify({"ok": False, "error": "The amount must be a multiple of 50 coins."}), 400

    details_error = validate_payout_details("FaucetPay", details, None)
    if details_error is not None:
        return jsonify({"ok": False, "error": details_error}), 400
    if coins < WITHDRAW_FAUCETPAY_MINIMUM:
        return jsonify({
            "ok": False,
            "error": payout_minimum_message("FaucetPay", None, telegram_id),
        }), 400

    # Anti-abuse: max instant withdrawals per IST day (paid/pending).
    try:
        ist = timezone(timedelta(hours=5, minutes=30))
        day_start = datetime.now(ist).replace(
            hour=0, minute=0, second=0, microsecond=0
        ).isoformat()
        rows = (
            supabase.table("withdrawals")
            .select("id")
            .eq("telegram_id", telegram_id)
            .eq("payout_method", "FaucetPay")
            .in_("status", ["pending", "paid"])
            .gte("created_at", day_start)
            .execute()
        ).data or []
        if len(rows) >= FAUCETPAY_DAILY_LIMIT:
            return jsonify({
                "ok": False,
                "error": "Daily instant withdrawal limit reached. Please try again tomorrow."
            }), 429
    except Exception as exc:
        print("FAUCETPAY DAILY CAP ERROR:", repr(exc), flush=True)
        return jsonify({"ok": False, "error": "Withdrawal failed. Please try again."}), 500

    # One in-flight instant withdrawal per user (double-submit guard).
    with faucetpay_inflight_lock:
        if telegram_id in faucetpay_inflight_users:
            return jsonify({
                "ok": False,
                "error": "Your instant withdrawal is already processing. Please wait."
            }), 409
        faucetpay_inflight_users.add(telegram_id)

    try:
        # Recipient must be a registered FaucetPay user.
        try:
            faucetpay_api("/checkaddress", {
                "address": details,
                "currency": "USDT",
            })
        except FaucetPayError:
            return jsonify({
                "ok": False,
                "error": "This email/username is not a FaucetPay account. Create a free FaucetPay account with this email first, then withdraw."
            }), 400
        except Exception as exc:
            print("FAUCETPAY CHECKADDRESS ERROR:", repr(exc), flush=True)
            return jsonify({"ok": False, "error": "Instant withdrawal is temporarily unavailable. Please try again."}), 502

        # Deduct coins + insert pending row atomically (existing RPC).
        try:
            result = supabase.rpc(
                "create_withdrawal",
                {
                    "p_telegram_id": telegram_id,
                    "p_coins": coins,
                    "p_payout_details": details,
                    "p_payout_method": "FaucetPay",
                    "p_network": None,
                },
            ).execute()
            withdrawal_id = result.data
            if isinstance(withdrawal_id, list) and withdrawal_id:
                withdrawal_id = withdrawal_id[0]
        except Exception as exc:
            print("FAUCETPAY CREATE WITHDRAWAL ERROR:", repr(exc), flush=True)
            error_text = str(exc)
            if "Insufficient balance" in error_text:
                return jsonify({"ok": False, "error": "You don't have enough coins for this withdrawal."}), 400
            if "Minimum withdrawal is" in error_text:
                return jsonify({"ok": False, "error": payout_minimum_message("FaucetPay", None, telegram_id)}), 400
            return jsonify({"ok": False, "error": "Withdrawal failed. Please try again."}), 500

        amount_units = coins * FAUCETPAY_USDT_UNITS_PER_USDT // 5000
        client_ip = (
            request.headers.get("X-Forwarded-For", "").split(",")[0].strip()
            or request.remote_addr
            or ""
        )
        try:
            sent = faucetpay_api("/send", {
                "amount": amount_units,
                "to": details,
                "currency": "USDT",
                "ip_address": client_ip,
                "referral": "captcha-earn-withdrawal-%s" % withdrawal_id,
            })
        except FaucetPayError as exc:
            # Definite failure: refund every coin, mark failed.
            refunded = faucetpay_refund(withdrawal_id, telegram_id, coins)
            print("FAUCETPAY SEND FAILED:", exc.status, exc.message,
                  "refunded:", refunded, flush=True)
            if exc.status == 402:
                message = "Instant payout balance is low right now. Your coins were refunded — please try later or use another method."
            elif exc.status in (450, 459):
                message = "Instant withdrawal limit reached for now. Your coins were refunded — please try again later."
            else:
                message = "Instant withdrawal failed and your coins were refunded. Please check your FaucetPay email/username and try again."
            return jsonify({"ok": False, "error": message, "refunded": refunded}), 502
        except Exception as exc:
            # Transport error: payout may or may not have happened.
            # Keep the row pending for manual reconciliation; do NOT
            # refund (that could double-pay).
            print("FAUCETPAY SEND UNKNOWN OUTCOME:", repr(exc),
                  "withdrawal:", withdrawal_id, flush=True)
            return jsonify({
                "ok": True,
                "message": "Your instant withdrawal is processing. It will appear in your FaucetPay account shortly.",
                "withdrawal_id": withdrawal_id,
                "coins": coins,
                "amount_usd": coins / 5000,
                "payout_method": "FaucetPay",
                "status": "pending",
            }), 202

        payout_id = sent.get("payout_id")
        try:
            (
                supabase.table("withdrawals")
                .update({
                    "status": "paid",
                    "paid_at": datetime.now(timezone.utc).isoformat(),
                    "faucetpay_payout_id": str(payout_id) if payout_id else None,
                })
                .eq("id", withdrawal_id)
                .execute()
            )
        except Exception as exc:
            # Paid on FaucetPay; row update is bookkeeping. Retry
            # without the optional payout-id column.
            print("FAUCETPAY MARK PAID ERROR:", repr(exc), flush=True)
            try:
                (
                    supabase.table("withdrawals")
                    .update({"status": "paid"})
                    .eq("id", withdrawal_id)
                    .execute()
                )
            except Exception as exc2:
                print("FAUCETPAY MARK PAID RETRY ERROR:", repr(exc2), flush=True)

        return jsonify({
            "ok": True,
            "message": "Instant withdrawal sent to your FaucetPay account!",
            "withdrawal_id": withdrawal_id,
            "payout_id": payout_id,
            "coins": coins,
            "amount_usd": coins / 5000,
            "payout_method": "FaucetPay",
            "status": "paid",
        }), 200
    finally:
        with faucetpay_inflight_lock:
            faucetpay_inflight_users.discard(telegram_id)


# =========================================================
# ONLINE NOW API (real backend data only)
# =========================================================

def _online_stats_fallback(now):
    """Use real DB presence when the RPC is unavailable.

    If last_seen_at is unavailable too, online_now falls back to
    this process's real in-memory authenticated activity.
    """
    online_ids = online_user_ids_memory(now)
    cutoff = datetime.fromtimestamp(
        now - ONLINE_WINDOW_SECONDS, timezone.utc
    ).isoformat()
    try:
        result = (
            supabase
            .table("users")
            .select("telegram_id")
            .gte("last_seen_at", cutoff)
            .execute()
        )
        for row in result.data or []:
            try:
                online_ids.add(int(row["telegram_id"]))
            except (KeyError, TypeError, ValueError):
                continue
    except Exception as exc:
        print("ONLINE NOW DB FALLBACK ERROR:", repr(exc), flush=True)
    return online_ids


@app.route("/api/stats/live", methods=["POST"])
def live_stats():
    user_data, telegram_id = authenticated_user()
    if not user_data:
        return jsonify({
            "ok": False,
            "error": "Telegram authentication failed."
        }), 401

    touch_activity(telegram_id, persist=True)
    now = time.time()
    online_ids = online_user_ids_memory(now)
    total_members = None
    try:
        result = supabase.rpc("get_live_stats", {}).execute()
        row = result.data
        if isinstance(row, list):
            row = row[0] if row else {}
        if not isinstance(row, dict) or not row:
            raise ValueError("Empty live stats RPC result")
        for uid in row.get("online_ids") or []:
            try:
                online_ids.add(int(uid))
            except (TypeError, ValueError):
                continue
        try:
            members = int(row.get("total_members"))
            if members >= 1:
                total_members = members
        except (TypeError, ValueError):
            total_members = None
    except Exception as exc:
        print("ONLINE NOW RPC ERROR:", repr(exc), flush=True)
        online_ids = _online_stats_fallback(now)
        online_ids |= online_user_ids_memory(now)
        # Exact member count straight from the users table.
        try:
            count_result = (
                supabase
                .table("users")
                .select("telegram_id", count="exact")
                .execute()
            )
            members = int(count_result.count)
            if members >= 1:
                total_members = members
        except Exception as count_exc:
            print(
                "TOTAL MEMBERS COUNT ERROR:",
                repr(count_exc),
                flush=True,
            )
            total_members = None

    # The authenticated caller is active now by definition.
    online_ids.add(telegram_id)
    payload = {"ok": True, "online_now": len(online_ids)}
    if total_members is not None:
        payload["total_members"] = total_members
    return jsonify(payload)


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
# A session that was never completed counts as ended 25 minutes
# after it started (the user closed the app mid-session).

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
    # Latest session end per user: completed_at, else started_at + 25 min.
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
        end = completed or (started + timedelta(minutes=25))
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
