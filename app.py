import os
import re
import json
import hmac
import secrets
import sqlite3
import urllib.request
import urllib.error
import logging

from pathlib import Path
from datetime import timedelta, datetime, timezone
from functools import wraps
from urllib.parse import urlparse, quote

from flask import Flask, request, jsonify, g, session, send_from_directory 
from flask_cors import CORS
from werkzeug.security import generate_password_hash, check_password_hash

# ==========================================
# SUPABASE STORAGE
# ==========================================

SUPABASE_URL = os.getenv("SUPABASE_URL", "").strip().rstrip("/")
SUPABASE_KEY = os.getenv("SUPABASE_KEY", "").strip()

SUPABASE_TABLES = {
    "torrents",
    "users",
    "support_tickets",
    "support_messages",
}


def supabase_table_request(table, method, params="", payload=None):
    if not SUPABASE_URL or not SUPABASE_KEY:
        raise RuntimeError("Supabase environment variables are missing")

    if table not in SUPABASE_TABLES:
        raise ValueError("Unsupported Supabase table")

    url = f"{SUPABASE_URL}/rest/v1/{table}"
    if params:
        url += "?" + params

    body = None
    if payload is not None:
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")

    req = urllib.request.Request(
        url,
        data=body,
        headers={
            "apikey": SUPABASE_KEY,
            "Authorization": f"Bearer {SUPABASE_KEY}",
            "Content-Type": "application/json",
            "Accept": "application/json",
            "Prefer": "return=representation"
        },
        method=method
    )

    try:
        with urllib.request.urlopen(req, timeout=20) as response:
            result = response.read().decode("utf-8")
            return json.loads(result) if result else []

    except urllib.error.HTTPError as error:
        details = error.read().decode("utf-8", errors="replace")
        logging.error(
            "Supabase error: table=%s status=%s response=%s",
            table,
            error.code,
            details[:1000]
        )
        raise RuntimeError("Supabase database request failed") from error


def supabase_request(method, params="", payload=None):
    # Совместимость с существующими маршрутами раздач.
    return supabase_table_request(
        "torrents",
        method,
        params=params,
        payload=payload
    )


def supabase_rpc(function_name, payload=None):
    if not SUPABASE_URL or not SUPABASE_KEY:
        raise RuntimeError("Supabase environment variables are missing")

    if function_name != "ps4_store_sync_sequences":
        raise ValueError("Unsupported Supabase RPC")

    url = f"{SUPABASE_URL}/rest/v1/rpc/{function_name}"
    body = json.dumps(payload or {}, ensure_ascii=False).encode("utf-8")

    req = urllib.request.Request(
        url,
        data=body,
        headers={
            "apikey": SUPABASE_KEY,
            "Authorization": f"Bearer {SUPABASE_KEY}",
            "Content-Type": "application/json",
            "Accept": "application/json"
        },
        method="POST"
    )

    try:
        with urllib.request.urlopen(req, timeout=20) as response:
            result = response.read().decode("utf-8")
            return json.loads(result) if result else None
    except urllib.error.HTTPError as error:
        details = error.read().decode("utf-8", errors="replace")
        logging.error(
            "Supabase RPC error: function=%s status=%s response=%s",
            function_name,
            error.code,
            details[:1000]
        )
        raise RuntimeError("Supabase sequence synchronization failed") from error


def utc_timestamp():
    return datetime.now(timezone.utc).isoformat()


# ==========================================
# PS4 ULTIMATE STORE 1.0.2
# BACKEND + TORRENTS + ARTICSUPPORT
# ==========================================

BASE_DIR = Path(__file__).resolve().parent

DB_PATH = Path(
    os.getenv(
        "DATABASE_PATH",
        str(BASE_DIR / "data" / "store.db")
    )
)

DB_PATH.parent.mkdir(parents=True, exist_ok=True)

FRONTEND_ORIGIN = os.getenv(
    "FRONTEND_ORIGIN",
    "https://ps4-ultimate-store-db.onrender.com"
).strip().rstrip("/")

SECRET_KEY = os.getenv("SECRET_KEY")

if not SECRET_KEY:
    raise RuntimeError(
        "SECRET_KEY is missing. Set a permanent SECRET_KEY in Render."
    )


# ==========================================
# LOGGING
# ==========================================

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)s %(message)s"
)

diag_logger = logging.getLogger("registration_diagnostics")


# ==========================================
# FLASK
# ==========================================

app = Flask(__name__)

app.config.update(
    SECRET_KEY=SECRET_KEY,
    SESSION_COOKIE_NAME="ps4_ultimate_store_session",
    SESSION_COOKIE_HTTPONLY=True,
    SESSION_COOKIE_SECURE=True,
    SESSION_COOKIE_SAMESITE="None",
    SESSION_COOKIE_PATH="/",
    PERMANENT_SESSION_LIFETIME=timedelta(days=30),
    MAX_CONTENT_LENGTH=2 * 1024 * 1024
)

CORS(
    app,
    origins=[FRONTEND_ORIGIN],
    supports_credentials=True,
    allow_headers=[
        "Content-Type",
        "X-CSRF-Token",
        "X-Support-Key"
    ],
    methods=[
        "GET",
        "POST",
        "PATCH",
        "DELETE",
        "OPTIONS"
    ],
    expose_headers=["X-Diagnostic-ID"]
)


# ==========================================
# REQUEST DIAGNOSTICS
# ==========================================

@app.before_request
def diagnostic_request_start():
    if request.path in ("/api/register", "/api/csrf"):
        g.diag_id = secrets.token_hex(4)

        diag_logger.info(
            "REQUEST_START id=%s method=%s path=%s origin=%s cookie=%s",
            g.diag_id,
            request.method,
            request.path,
            request.headers.get("Origin", "missing"),
            bool(request.cookies)
        )


@app.after_request
def diagnostic_request_end(response):
    diag_id = getattr(g, "diag_id", None)

    if diag_id:
        response.headers["X-Diagnostic-ID"] = diag_id

        diag_logger.info(
            "REQUEST_END id=%s method=%s path=%s status=%s cors_origin=%s",
            diag_id,
            request.method,
            request.path,
            response.status_code,
            response.headers.get(
                "Access-Control-Allow-Origin",
                "missing"
            )
        )

    return response


# ==========================================
# DATABASE
# ==========================================

def db():
    if "db" not in g:
        g.db = sqlite3.connect(
            DB_PATH,
            timeout=20
        )
        g.db.row_factory = sqlite3.Row
        g.db.execute("PRAGMA foreign_keys = ON")

    return g.db


@app.teardown_appcontext
def close_db(error=None):
    connection = g.pop("db", None)

    if connection is not None:
        connection.close()


def init_db():
    connection = sqlite3.connect(DB_PATH)
    connection.execute("PRAGMA foreign_keys = ON")

    try:
        connection.executescript("""
        CREATE TABLE IF NOT EXISTS users (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            username TEXT UNIQUE NOT NULL,
            password_hash TEXT NOT NULL,
            role TEXT NOT NULL DEFAULT 'user',
            is_banned INTEGER NOT NULL DEFAULT 0,
            avatar TEXT DEFAULT '🎮',
            created_at TEXT DEFAULT CURRENT_TIMESTAMP
        );

        CREATE TABLE IF NOT EXISTS catalog (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            name TEXT NOT NULL,
            category TEXT NOT NULL,
            description TEXT DEFAULT '',
            version TEXT DEFAULT '',
            compatibility TEXT DEFAULT '',
            source TEXT DEFAULT '',
            url TEXT DEFAULT '',
            icon TEXT DEFAULT '📦',
            platforms TEXT DEFAULT '[]',
            created_at TEXT DEFAULT CURRENT_TIMESTAMP
        );

        CREATE TABLE IF NOT EXISTS support_tickets (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            user_id INTEGER NOT NULL,
            category TEXT NOT NULL,
            description TEXT NOT NULL,
            status TEXT NOT NULL DEFAULT 'open',
            created_at TEXT DEFAULT CURRENT_TIMESTAMP,
            updated_at TEXT DEFAULT CURRENT_TIMESTAMP,
            FOREIGN KEY(user_id) REFERENCES users(id)
        );

        CREATE TABLE IF NOT EXISTS support_messages (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            ticket_id INTEGER NOT NULL,
            user_id INTEGER,
            sender_type TEXT NOT NULL DEFAULT 'user',
            username TEXT NOT NULL,
            message TEXT NOT NULL,
            created_at TEXT DEFAULT CURRENT_TIMESTAMP,
            FOREIGN KEY(ticket_id)
                REFERENCES support_tickets(id)
                ON DELETE CASCADE
        );

        CREATE INDEX IF NOT EXISTS idx_ticket_user
        ON support_tickets(user_id);

        CREATE INDEX IF NOT EXISTS idx_messages_ticket
        ON support_messages(ticket_id);
        """)

        # Таблица раздач.
        connection.execute("""
        CREATE TABLE IF NOT EXISTS torrents (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            title TEXT NOT NULL,
            description TEXT DEFAULT '',
            category TEXT DEFAULT '',
            version TEXT DEFAULT '',
            size TEXT DEFAULT '',
            platform TEXT DEFAULT '',
            cover_url TEXT DEFAULT '',
            download_url TEXT DEFAULT '',
            magnet_url TEXT DEFAULT '',
            rights_confirmed INTEGER NOT NULL DEFAULT 0,
            created_at TEXT DEFAULT CURRENT_TIMESTAMP
        )
        """)

        # Миграция старой таблицы torrents.
        columns = {
            row[1]
            for row in connection.execute(
                "PRAGMA table_info(torrents)"
            ).fetchall()
        }

        migrations = {
            "title": "TEXT DEFAULT ''",
            "description": "TEXT DEFAULT ''",
            "category": "TEXT DEFAULT ''",
            "version": "TEXT DEFAULT ''",
            "size": "TEXT DEFAULT ''",
            "platform": "TEXT DEFAULT ''",
            "cover_url": "TEXT DEFAULT ''",
            "download_url": "TEXT DEFAULT ''",
            "magnet_url": "TEXT DEFAULT ''",
            "rights_confirmed": "INTEGER NOT NULL DEFAULT 0",
            "created_at": "TEXT DEFAULT CURRENT_TIMESTAMP"
        }

        for column, definition in migrations.items():
            if column not in columns:
                connection.execute(
                    f"ALTER TABLE torrents ADD COLUMN {column} {definition}"
                )

        connection.commit()

    finally:
        connection.close()


#
# ==========================================
# INITIAL CATALOG
# ==========================================

INITIAL_CATALOG = [
    {
        "name": "SHAREfactory",
        "category": "Медиа",
        "description": "Редактирование игровых клипов и скриншотов прямо на PS4.",
        "version": "PS Store",
        "compatibility": "PlayStation 4",
        "source": "PlayStation",
        "url": "https://www.playstation.com/en-us/support/hardware/ps4/",
        "icon": "🎬",
        "platforms": ["PS4"]
    },
    {
        "name": "PS Remote Play",
        "category": "Утилиты",
        "description": "Игра на PS4 через смартфон, планшет или компьютер.",
        "version": "Актуальная версия",
        "compatibility": "PS4 и совместимое устройство",
        "source": "PlayStation",
        "url": "https://remoteplay.dl.playstation.net/remoteplay/",
        "icon": "📱",
        "platforms": ["Телефоны", "ПК"]
    },
    {
        "name": "Media Player",
        "category": "Медиа",
        "description": "Воспроизведение поддерживаемых видео, музыки и фотографий.",
        "version": "PS Store",
        "compatibility": "PlayStation 4",
        "source": "PlayStation",
        "url": "https://www.playstation.com/en-us/support/hardware/ps4/",
        "icon": "▶️",
        "platforms": ["PS4"]
    },
    {
        "name": "Spotify",
        "category": "Медиа",
        "description": "Музыка и плейлисты во время игры.",
        "version": "Актуальная версия",
        "compatibility": "Зависит от региона и устройства",
        "source": "Spotify",
        "url": "https://www.spotify.com/download/",
        "icon": "🎵",
        "platforms": ["PS4", "Телефоны", "ПК"]
    },
    {
        "name": "PlayStation App",
        "category": "Утилиты",
        "description": "Официальное приложение-компаньон PlayStation.",
        "version": "Актуальная версия",
        "compatibility": "Android / iOS",
        "source": "PlayStation",
        "url": "https://www.playstation.com/en-us/playstation-app/",
        "icon": "🎮",
        "platforms": ["Телефоны"]
    },
    {
        "name": "GnmScale",
        "category": "Утилиты",
        "description": "Инструмент сообщества для PS4.",
        "version": "Последняя версия",
        "compatibility": "Зависит от сборки",
        "source": "GitHub",
        "url": "https://github.com/search?q=GnmScale&type=repositories",
        "icon": "⚙️",
        "platforms": ["PS4"]
    },
    {
        "name": "Jobee'sLair",
        "category": "Homebrew",
        "description": "Каталог homebrew-приложений и инструментов для PS4.",
        "version": "Последняя версия",
        "compatibility": "PS4 с GoldHEN",
        "source": "GitHub",
        "url": "https://github.com/JVK3R/JobeesLair-PS4",
        "icon": "🏪",
        "platforms": ["PS4"]
    },
    {
        "name": "Apollo Save Tool",
        "category": "Утилиты",
        "description": "Управление и резервное копирование сохранений игр.",
        "version": "Последняя версия",
        "compatibility": "PS4 homebrew",
        "source": "GitHub",
        "url": "https://github.com/bucanero/apollo-ps4/releases",
        "icon": "💾",
        "platforms": ["PS4"]
    },
    {
        "name": "PS4-Xplorer",
        "category": "Утилиты",
        "description": "Файловый менеджер для PS4.",
        "version": "Последняя версия",
        "compatibility": "PS4 homebrew",
        "source": "GitHub",
        "url": "https://github.com/Lapy055/PS4-Xplorer/releases",
        "icon": "📁",
        "platforms": ["PS4"]
    },
    {
        "name": "Itemzflow",
        "category": "Утилиты",
        "description": "Менеджер библиотеки приложений и игр.",
        "version": "Последняя версия",
        "compatibility": "PS4 homebrew",
        "source": "GitHub",
        "url": "https://github.com/LightningMods/Itemzflow",
        "icon": "🗂️",
        "platforms": ["PS4"]
    },
    {
        "name": "PS MTP Explorer",
        "category": "Утилиты",
        "description": "Передача файлов между Android, USB и PS4.",
        "version": "Последняя версия",
        "compatibility": "PS4 с GoldHEN",
        "source": "GitHub",
        "url": "https://github.com/nueex/ps-mtp-explorer",
        "icon": "🔌",
        "platforms": ["PS4", "Телефоны"]
    },
    {
        "name": "Homebrew Store",
        "category": "Homebrew",
        "description": "Каталог homebrew-приложений сообщества.",
        "version": "Последняя версия",
        "compatibility": "PS4 homebrew",
        "source": "ConsoleMods",
        "url": "https://consolemods.org/wiki/PS4:Recommended_Setup",
        "icon": "🏪",
        "platforms": ["PS4"]
    },
    {
        "name": "NULL Store",
        "category": "Homebrew",
        "description": "Приложение-каталог для PS4.",
        "version": "Последняя версия",
        "compatibility": "Зависит от сборки",
        "source": "GitHub",
        "url": "https://github.com/search?q=NULL+Store+PS4&type=repositories",
        "icon": "📦",
        "platforms": ["PS4"]
    },
    {
        "name": "Playtube",
        "category": "Медиа",
        "description": "Неофициальный YouTube-клиент для PS4.",
        "version": "Последняя версия",
        "compatibility": "Требования проекта",
        "source": "GitHub",
        "url": "https://github.com/LowganDev/PlaytubePS4/releases",
        "icon": "📺",
        "platforms": ["PS4"]
    },
    {
        "name": "Playfin",
        "category": "Медиа",
        "description": "Клиент Jellyfin для личной медиатеки.",
        "version": "Последняя версия",
        "compatibility": "Требуется сервер Jellyfin",
        "source": "GitHub",
        "url": "https://github.com/LowganDev/PlayfinPS4",
        "icon": "🧊",
        "platforms": ["PS4"]
    },
    {
        "name": "JoPlay",
        "category": "Медиа",
        "description": "Медиаплеер для PS4 с поддержкой дополнений Stremio.",
        "version": "Последняя версия",
        "compatibility": "PS4 с GoldHEN",
        "source": "GitHub",
        "url": "https://github.com/JVK3R/JoPlay",
        "icon": "🎞️",
        "platforms": ["PS4"]
    },
    {
        "name": "PS4 Ambilight",
        "category": "Утилиты",
        "description": "Проект подсветки Ambilight для PS4.",
        "version": "Последняя версия",
        "compatibility": "Зависит от оборудования",
        "source": "GitHub",
        "url": "https://github.com/search?q=PS4+Ambilight&type=repositories",
        "icon": "💡",
        "platforms": ["PS4"]
    },
    {
        "name": "orbisRPC",
        "category": "Утилиты",
        "description": "Инструмент интеграции PS4 с Discord Rich Presence.",
        "version": "Последняя версия",
        "compatibility": "PS4 homebrew",
        "source": "GitHub",
        "url": "https://github.com/search?q=orbisRPC&type=repositories",
        "icon": "💬",
        "platforms": ["PS4", "ПК"]
    },
    {
        "name": "RemotePad NG",
        "category": "Утилиты",
        "description": "Инструмент удалённого взаимодействия с PS4.",
        "version": "Последняя версия",
        "compatibility": "Зависит от сборки",
        "source": "GitHub",
        "url": "https://github.com/search?q=RemotePad+NG+PS4&type=repositories",
        "icon": "🎮",
        "platforms": ["PS4", "ПК"]
    },
    {
        "name": "EmuSuNi",
        "category": "Эмуляторы",
        "description": "Оболочка для классических игровых систем.",
        "version": "Последняя версия",
        "compatibility": "PS4 с GoldHEN",
        "source": "GitHub",
        "url": "https://github.com/arturofuentes1988/EmuSuNi",
        "icon": "🕹️",
        "platforms": ["PS4"]
    },
    {
        "name": "Iconit (PS4)",
        "category": "Утилиты",
        "description": "Инструмент настройки и изменения иконок PS4.",
        "version": "Последняя версия",
        "compatibility": "PS4 homebrew",
        "source": "GitHub",
        "url": "https://github.com/OfficialAhmed/Iconit-PS4",
        "icon": "🎨",
        "platforms": ["PS4"]
    },
    {
        "name": "Remote PKG Installer",
        "category": "Утилиты",
        "description": "Установка разрешённых PKG-файлов по локальной сети.",
        "version": "Последняя версия",
        "compatibility": "PS4 homebrew",
        "source": "GitHub",
        "url": "https://github.com/search?q=PS4+Remote+PKG+Installer&type=repositories",
        "icon": "📥",
        "platforms": ["PS4", "ПК"]
    },
    {
        "name": "RetroArch (PS4)",
        "category": "Эмуляторы",
        "description": "Мультисистемная оболочка для ретро-эмуляции.",
        "version": "Зависит от сборки",
        "compatibility": "Неофициальный порт PS4",
        "source": "GitHub",
        "url": "https://github.com/gen04177/rarch-ps4",
        "icon": "🕹️",
        "platforms": ["PS4"]
    },
    {
        "name": "PCSX ReARMed",
        "category": "Эмуляторы",
        "description": "Эмулятор PlayStation 1.",
        "version": "Последняя версия",
        "compatibility": "Зависит от порта",
        "source": "GitHub",
        "url": "https://github.com/search?q=PCSX+ReARMed+PS4&type=repositories",
        "icon": "🎮",
        "platforms": ["PS4", "ПК"]
    },
    {
        "name": "PPSSPP (PS4)",
        "category": "Эмуляторы",
        "description": "Эмулятор игр PSP для совместимых сборок PS4.",
        "version": "Последняя версия",
        "compatibility": "Зависит от порта",
        "source": "GitHub",
        "url": "https://github.com/search?q=PPSSPP+PS4&type=repositories",
        "icon": "🎮",
        "platforms": ["PS4"]
    },
    {
        "name": "Mupen64Plus",
        "category": "Эмуляторы",
        "description": "Эмулятор Nintendo 64.",
        "version": "Последняя версия",
        "compatibility": "Зависит от порта",
        "source": "GitHub",
        "url": "https://github.com/search?q=Mupen64Plus+PS4&type=repositories",
        "icon": "🕹️",
        "platforms": ["PS4", "ПК"]
    },
    {
        "name": "Flycast",
        "category": "Эмуляторы",
        "description": "Эмулятор Dreamcast, Naomi и Atomiswave.",
        "version": "Последняя версия",
        "compatibility": "PS4 homebrew",
        "source": "GitHub",
        "url": "https://github.com/ps4-homebrew-dev/flycast",
        "icon": "🕹️",
        "platforms": ["PS4", "ПК"]
    },
    {
        "name": "FinalBurn Neo",
        "category": "Эмуляторы",
        "description": "Эмулятор аркадных игровых систем.",
        "version": "Последняя версия",
        "compatibility": "Зависит от порта",
        "source": "GitHub",
        "url": "https://github.com/search?q=FinalBurn+Neo+PS4&type=repositories",
        "icon": "👾",
        "platforms": ["PS4", "ПК"]
    },
    {
        "name": "Snes9x",
        "category": "Эмуляторы",
        "description": "Эмулятор Super Nintendo.",
        "version": "Последняя версия",
        "compatibility": "Зависит от порта",
        "source": "GitHub",
        "url": "https://github.com/search?q=Snes9x+PS4&type=repositories",
        "icon": "🎮",
        "platforms": ["PS4", "ПК"]
    },
    {
        "name": "DobieStation",
        "category": "Эмуляторы",
        "description": "Экспериментальный эмулятор PlayStation 2.",
        "version": "Последняя версия",
        "compatibility": "Зависит от порта",
        "source": "GitHub",
        "url": "https://github.com/search?q=DobieStation+PS4&type=repositories",
        "icon": "🎮",
        "platforms": ["PS4", "ПК"]
    },
    {
        "name": "ZArchiver",
        "category": "Утилиты",
        "description": "Архиватор для Android.",
        "version": "Google Play",
        "compatibility": "Android",
        "source": "Google Play",
        "url": "https://play.google.com/store/apps/details?id=ru.zdevs.zarchiver",
        "icon": "📦",
        "platforms": ["Телефоны"]
    },
    {
        "name": "VLC",
        "category": "Медиа",
        "description": "Универсальный медиаплеер.",
        "version": "Последняя версия",
        "compatibility": "Android, iOS, Windows, macOS, Linux",
        "source": "VideoLAN",
        "url": "https://www.videolan.org/vlc/",
        "icon": "🎬",
        "platforms": ["Телефоны", "ПК"]
    },
    {
        "name": "Discord",
        "category": "Утилиты",
        "description": "Общение, голосовые каналы и сообщества.",
        "version": "Последняя версия",
        "compatibility": "Android, iOS, Windows, macOS",
        "source": "Discord",
        "url": "https://discord.com/download",
        "icon": "💬",
        "platforms": ["Телефоны", "ПК"]
    },
    {
        "name": "Telegram",
        "category": "Утилиты",
        "description": "Мессенджер для общения и передачи файлов.",
        "version": "Последняя версия",
        "compatibility": "Android, iOS, Windows, macOS, Linux",
        "source": "Telegram",
        "url": "https://telegram.org/apps",
        "icon": "✈️",
        "platforms": ["Телефоны", "ПК"]
    },
    {
        "name": "7-Zip",
        "category": "Утилиты",
        "description": "Бесплатный архиватор для Windows.",
        "version": "Последняя версия",
        "compatibility": "Windows",
        "source": "Официальный сайт",
        "url": "https://www.7-zip.org/",
        "icon": "🗜️",
        "platforms": ["ПК"]
    },
    {
        "name": "ShareX",
        "category": "Утилиты",
        "description": "Инструмент для скриншотов и записи экрана Windows.",
        "version": "Последняя версия",
        "compatibility": "Windows",
        "source": "Официальный сайт",
        "url": "https://getsharex.com/",
        "icon": "📸",
        "platforms": ["ПК"]
    },
    {
        "name": "GIMP",
        "category": "Утилиты",
        "description": "Бесплатный редактор изображений.",
        "version": "Последняя версия",
        "compatibility": "Windows, macOS, Linux",
        "source": "Официальный сайт",
        "url": "https://www.gimp.org/",
        "icon": "🎨",
        "platforms": ["ПК"]
    },
    {
        "name": "Android Studio",
        "category": "Утилиты",
        "description": "Среда разработки Android-приложений.",
        "version": "Последняя версия",
        "compatibility": "Windows, macOS, Linux",
        "source": "Официальный сайт",
        "url": "https://developer.android.com/studio",
        "icon": "🤖",
        "platforms": ["ПК"]
    }
]



def seed_catalog():
    connection = sqlite3.connect(DB_PATH)

    try:
        for item in INITIAL_CATALOG:
            exists = connection.execute(
                "SELECT id FROM catalog WHERE name = ? LIMIT 1",
                (item["name"],)
            ).fetchone()

            if exists:
                continue

            connection.execute("""
                INSERT INTO catalog (
                    name, category, description,
                    version, compatibility, source,
                    url, icon, platforms
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
            """, (
                item["name"],
                item["category"],
                item["description"],
                item["version"],
                item["compatibility"],
                item["source"],
                item["url"],
                item["icon"],
                json.dumps(
                    item["platforms"],
                    ensure_ascii=False
                )
            ))

        connection.commit()

    except Exception:
        connection.rollback()
        raise

    finally:
        connection.close()


# ==========================================
# BOOTSTRAP USERS
# ==========================================

def create_bootstrap_user(username_env, password_env, role):
    username = os.getenv(username_env, "").strip()
    password = os.getenv(password_env, "")

    if not username or not password:
        return

    if len(password) < 12:
        logging.warning(
            "%s password must be at least 12 characters.",
            username_env
        )
        return

    # Если аккаунт уже существует, не меняем его пароль или роль.
    rows = supabase_table_request(
        "users",
        "GET",
        "select=id&username=eq." + quote(username, safe="") + "&limit=1"
    )
    if rows:
        return

    supabase_table_request(
        "users",
        "POST",
        payload={
            "username": username,
            "password_hash": generate_password_hash(password),
            "role": role,
            "is_banned": 0,
            "avatar": "🎮"
        }
    )


def migrate_sqlite_accounts_and_support():
    """
    Однократный перенос старых аккаунтов и обращений из SQLite.
    Перенос выполняется только если Supabase users ещё пустая.
    Существующие записи Supabase не перезаписываются.
    """
    remote_users = supabase_table_request(
        "users",
        "GET",
        "select=id&limit=1"
    )
    if remote_users:
        logging.info(
            "Supabase users is not empty; legacy SQLite migration skipped."
        )
        return

    connection = sqlite3.connect(DB_PATH, timeout=20)
    connection.row_factory = sqlite3.Row

    try:
        local_users = [
            dict(row) for row in connection.execute(
                "SELECT id, username, password_hash, role, is_banned, "
                "avatar, created_at FROM users ORDER BY id"
            ).fetchall()
        ]
        local_tickets = [
            dict(row) for row in connection.execute(
                "SELECT id, user_id, category, description, status, "
                "created_at, updated_at FROM support_tickets ORDER BY id"
            ).fetchall()
        ]
        local_messages = [
            dict(row) for row in connection.execute(
                "SELECT id, ticket_id, user_id, sender_type, username, "
                "message, created_at FROM support_messages ORDER BY id"
            ).fetchall()
        ]
    finally:
        connection.close()

    if not local_users:
        logging.info("No legacy SQLite users found; migration not needed.")
        return

    # ID сохраняются, чтобы действующие связи обращений не потерялись.
    supabase_table_request("users", "POST", payload=local_users)

    if local_tickets:
        supabase_table_request(
            "support_tickets",
            "POST",
            payload=local_tickets
        )

    if local_messages:
        supabase_table_request(
            "support_messages",
            "POST",
            payload=local_messages
        )

    # Важно: после вставки явных ID синхронизируем identity sequences.
    supabase_rpc("ps4_store_sync_sequences")

    logging.info(
        "Legacy migration complete: users=%s tickets=%s messages=%s",
        len(local_users),
        len(local_tickets),
        len(local_messages)
    )


# ==========================================
# HELPERS
# ==========================================

def response_error(message, status=400):
    return jsonify({"error": message}), status


def public_user(user):
    return {
        "id": user["id"],
        "username": user["username"],
        "role": user["role"],
        "is_banned": bool(user["is_banned"]),
        "avatar": user["avatar"],
        "created_at": user["created_at"]
    }


def current_user():
    user_id = session.get("user_id")

    if not user_id:
        return None

    try:
        rows = supabase_table_request(
            "users",
            "GET",
            f"select=*&id=eq.{int(user_id)}&limit=1"
        )
        user = rows[0] if rows else None
    except Exception:
        logging.exception("Failed to load current user from Supabase")
        return None

    if not user or bool(user.get("is_banned")):
        session.clear()
        return None

    return user


def require_login(fn):
    @wraps(fn)
    def wrapper(*args, **kwargs):
        user = current_user()

        if not user:
            return response_error(
                "Требуется авторизация",
                401
            )

        g.current_user = user
        return fn(*args, **kwargs)

    return wrapper


def require_roles(*roles):
    def decorator(fn):
        @wraps(fn)
        @require_login
        def wrapper(*args, **kwargs):
            if g.current_user["role"] not in roles:
                return response_error(
                    "Недостаточно прав",
                    403
                )

            return fn(*args, **kwargs)

        return wrapper

    return decorator


def require_csrf(fn):
    @wraps(fn)
    def wrapper(*args, **kwargs):
        token = request.headers.get("X-CSRF-Token", "")
        expected = session.get("csrf_token", "")
        diag_id = getattr(g, "diag_id", "no-id")

        if not token or not expected:
            diag_logger.warning(
                "CSRF_FAILED id=%s header_present=%s session_token_present=%s",
                diag_id,
                bool(token),
                bool(expected)
            )

            return response_error(
                "CSRF-токен отсутствует",
                403
            )

        if not hmac.compare_digest(token, expected):
            diag_logger.warning(
                "CSRF_MISMATCH id=%s",
                diag_id
            )

            return response_error(
                "Неверный CSRF-токен",
                403
            )

        return fn(*args, **kwargs)

    return wrapper


def validate_username(username):
    return bool(
        re.fullmatch(
            r"[A-Za-z0-9_.-]{3,20}",
            username or ""
        )
    )


def valid_url(url):
    if not url:
        return True

    try:
        parsed = urlparse(url)
        return (
            parsed.scheme in ("http", "https")
            and bool(parsed.netloc)
            and not parsed.username
            and not parsed.password
        )
    except Exception:
        return False


def catalog_item(row, hide_url=False):
    platforms = []

    try:
        platforms = json.loads(row["platforms"] or "[]")
    except Exception:
        pass

    result = {
        "id": row["id"],
        "name": row["name"],
        "category": row["category"],
        "desc": row["description"],
        "description": row["description"],
        "version": row["version"],
        "compat": row["compatibility"],
        "source": row["source"],
        "icon": row["icon"],
        "platforms": platforms
    }

    if not hide_url:
        result["url"] = row["url"]

    return result


# ==========================================
# TELEGRAM NOTIFICATIONS
# ==========================================

def notify_owner(message, ticket_id=None):
    token = os.getenv("TELEGRAM_BOT_TOKEN")
    owner_id = os.getenv("OWNER_ID")

    if not token or not owner_id:
        print(
            "Telegram notification skipped: "
            "TELEGRAM_BOT_TOKEN or OWNER_ID is missing"
        )
        return

    payload = {
        "chat_id": owner_id,
        "text": message
    }

    if ticket_id is not None:
        payload["reply_markup"] = {
            "inline_keyboard": [[
                {
                    "text": f"📂 Открыть обращение #{ticket_id}",
                    "callback_data": f"ticket:{ticket_id}"
                }
            ]]
        }

    try:
        url = f"https://api.telegram.org/bot{token}/sendMessage"

        body = json.dumps(
            payload,
            ensure_ascii=False
        ).encode("utf-8")

        req = urllib.request.Request(
            url,
            data=body,
            headers={
                "Content-Type": "application/json"
            },
            method="POST"
        )

        with urllib.request.urlopen(req, timeout=10) as response:
            result = json.loads(
                response.read().decode("utf-8")
            )

            if not result.get("ok"):
                print("Telegram notification failed:", result)
            else:
                print("Telegram notification sent successfully")

    except Exception as error:
        print("Telegram notification error:", error)


# ==========================================
# CSRF
# ==========================================

@app.route("/api/csrf", methods=["GET"])
def csrf():
    session.permanent = True

    token = session.get("csrf_token")

    if not token:
        token = secrets.token_urlsafe(32)
        session["csrf_token"] = token

    response = jsonify({
        "csrf_token": token
    })

    response.headers["Cache-Control"] = "no-store"
    response.headers["Pragma"] = "no-cache"

    return response


@app.route("/api/csrf-debug", methods=["GET"])
def csrf_debug():
    cookie_name = app.config["SESSION_COOKIE_NAME"]

    return jsonify({
        "cookie_received": bool(
            request.cookies.get(cookie_name)
        ),
        "session_has_csrf": bool(
            session.get("csrf_token")
        ),
        "session_has_user": bool(
            session.get("user_id")
        ),
        "frontend_origin": FRONTEND_ORIGIN,
        "status": "ok"
    })


# ==========================================
# AUTH
# ==========================================

@app.route("/api/me", methods=["GET"])
def me():
    user = current_user()

    return jsonify({
        "user": public_user(user) if user else None
    })


@app.route("/api/register", methods=["POST"])
@require_csrf
def register():
    diag_id = getattr(g, "diag_id", "no-id")

    diag_logger.info(
        "REGISTER_ENTER id=%s content_type=%s",
        diag_id,
        request.content_type
    )

    try:
        data = request.get_json(silent=True)

        if not isinstance(data, dict):
            return response_error(
                "Некорректные данные регистрации",
                400
            )

        username = str(data.get("username", "")).strip()
        password = str(data.get("password", ""))
        avatar = str(data.get("avatar", "🎮"))[:10]

        if not validate_username(username):
            return response_error(
                "Ник должен содержать 3–20 символов: латиница, цифры, _ . -"
            )

        if len(password) < 10 or len(password) > 128:
            return response_error(
                "Пароль должен содержать от 10 до 128 символов"
            )

        exists = supabase_table_request(
            "users",
            "GET",
            "select=id&username=eq." + quote(username, safe="") + "&limit=1"
        )
        if exists:
            return response_error("Этот ник уже занят", 409)

        rows = supabase_table_request(
            "users",
            "POST",
            payload={
                "username": username,
                "password_hash": generate_password_hash(password),
                "role": "user",
                "is_banned": 0,
                "avatar": avatar
            }
        )

        user = rows[0] if rows else None
        if not user:
            return response_error(
                "Не удалось получить созданный аккаунт",
                500
            )

        session.clear()
        session.permanent = True
        session["user_id"] = user["id"]
        session["csrf_token"] = secrets.token_urlsafe(32)

        notify_owner(
            f"Новый пользователь PS4 ULTIMATE STORE: {username}"
        )

        return jsonify({
            "user": public_user(user),
            "csrf_token": session["csrf_token"],
            "diagnostic_id": diag_id
        }), 201

    except Exception:
        diag_logger.exception(
            "REGISTER_UNEXPECTED_ERROR id=%s",
            diag_id
        )
        return response_error(
            "Внутренняя ошибка регистрации",
            500
        )


@app.route("/api/login", methods=["POST"])
@require_csrf
def login():
    data = request.get_json(silent=True) or {}

    username = str(data.get("username", "")).strip()
    password = str(data.get("password", ""))

    try:
        rows = supabase_table_request(
            "users",
            "GET",
            "select=*&username=eq." + quote(username, safe="") + "&limit=1"
        )
        user = rows[0] if rows else None
    except Exception:
        logging.exception("Login lookup failed")
        return response_error("Не удалось выполнить вход", 503)

    if not user or not check_password_hash(
        user["password_hash"],
        password
    ):
        return response_error(
            "Неверный ник или пароль",
            401
        )

    if bool(user.get("is_banned")):
        return response_error(
            "Этот аккаунт заблокирован",
            403
        )

    session.clear()
    session.permanent = True
    session["user_id"] = user["id"]
    session["csrf_token"] = secrets.token_urlsafe(32)

    return jsonify({
        "user": public_user(user),
        "csrf_token": session["csrf_token"]
    })


@app.route("/api/logout", methods=["POST"])
@require_csrf
@require_login
def logout():
    session.clear()
    return jsonify({"success": True})


# ==========================================
# CATALOG
# ==========================================

@app.route("/api/catalog", methods=["GET"])
def get_catalog():
    user = current_user()

    rows = db().execute(
        "SELECT * FROM catalog ORDER BY id DESC"
    ).fetchall()

    return jsonify({
        "apps": [
            catalog_item(row, hide_url=not bool(user))
            for row in rows
        ]
    })


def catalog_payload(data):
    name = str(data.get("name", "")).strip()
    category = str(data.get("category", "")).strip()
    url = str(data.get("url", "")).strip()

    if not name or not category:
        raise ValueError("Название и категория обязательны")

    if len(name) > 100 or len(category) > 60:
        raise ValueError("Слишком длинное название или категория")

    if not valid_url(url):
        raise ValueError(
            "Ссылка должна быть корректной HTTP или HTTPS ссылкой"
        )

    platforms = data.get("platforms", [])

    if isinstance(platforms, str):
        platforms = [
            x.strip()
            for x in platforms.split(",")
            if x.strip()
        ]

    if not isinstance(platforms, list):
        platforms = []

    platforms = [
        str(x)[:30]
        for x in platforms[:10]
    ]

    return (
        name,
        category,
        str(data.get("desc", data.get("description", "")))[:3000],
        str(data.get("version", ""))[:50],
        str(data.get("compat", data.get("compatibility", "")))[:200],
        str(data.get("source", ""))[:100],
        url,
        str(data.get("icon", "📦"))[:10],
        json.dumps(platforms, ensure_ascii=False)
    )


@app.route("/api/admin/catalog", methods=["POST"])
@require_csrf
@require_roles("owner", "admin")
def add_catalog():
    data = request.get_json(silent=True) or {}

    try:
        values = catalog_payload(data)
    except ValueError as error:
        return response_error(str(error))

    db().execute("""
        INSERT INTO catalog (
            name, category, description,
            version, compatibility, source,
            url, icon, platforms
        )
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
    """, values)

    db().commit()

    return jsonify({"success": True}), 201


@app.route("/api/admin/catalog/<int:item_id>", methods=["PATCH"])
@require_csrf
@require_roles("owner", "admin")
def update_catalog(item_id):
    if not db().execute(
        "SELECT id FROM catalog WHERE id = ?",
        (item_id,)
    ).fetchone():
        return response_error("Запись не найдена", 404)

    data = request.get_json(silent=True) or {}

    try:
        values = catalog_payload(data)
    except ValueError as error:
        return response_error(str(error))

    db().execute("""
        UPDATE catalog SET
            name = ?,
            category = ?,
            description = ?,
            version = ?,
            compatibility = ?,
            source = ?,
            url = ?,
            icon = ?,
            platforms = ?
        WHERE id = ?
    """, values + (item_id,))

    db().commit()

    return jsonify({"success": True})


@app.route("/api/admin/catalog/<int:item_id>", methods=["DELETE"])
@require_csrf
@require_roles("owner", "admin")
def delete_catalog(item_id):
    db().execute(
        "DELETE FROM catalog WHERE id = ?",
        (item_id,)
    )

    db().commit()

    return jsonify({"success": True})


# ==========================================
# ADMIN USERS
# ==========================================

@app.route("/api/admin/users", methods=["GET"])
@require_roles("owner", "admin")
def admin_users():
    try:
        rows = supabase_table_request(
            "users",
            "GET",
            "select=*&order=id.desc"
        )
        return jsonify({
            "users": [public_user(row) for row in rows]
        })
    except Exception:
        logging.exception("Failed to load users from Supabase")
        return response_error("Не удалось загрузить пользователей", 503)


@app.route("/api/admin/users/<int:user_id>", methods=["PATCH"])
@require_csrf
@require_roles("owner", "admin", "torrent_manager")
def update_user(user_id):
    data = request.get_json(silent=True)

    if not isinstance(data, dict):
        return response_error("Некорректные данные")

    try:
        rows = supabase_table_request(
            "users",
            "GET",
            f"select=*&id=eq.{user_id}&limit=1"
        )
    except Exception:
        logging.exception("Failed to load target user")
        return response_error("Не удалось загрузить пользователя", 503)

    target = rows[0] if rows else None
    if not target:
        return response_error("Пользователь не найден", 404)

    actor = g.current_user

    if target["role"] == "owner":
        return response_error("Нельзя изменять владельца", 403)

    if actor["role"] == "admin" and target["role"] == "admin":
        return response_error(
            "Администратор не может изменять другого администратора",
            403
        )

    update_data = {}

    if "role" in data:
        if actor["role"] != "owner":
            return response_error(
                "Только владелец может менять роли",
                403
            )

        if data["role"] not in ("user", "admin", "torrent_manager"):
            return response_error("Недопустимая роль")

        update_data["role"] = data["role"]

    if "is_banned" in data:
        if not isinstance(data["is_banned"], bool):
            return response_error(
                "is_banned должен иметь значение true или false"
            )
        update_data["is_banned"] = int(data["is_banned"])

    if not update_data:
        return response_error("Нет данных для обновления")

    try:
        updated = supabase_table_request(
            "users",
            "PATCH",
            f"id=eq.{user_id}",
            update_data
        )
        if not updated:
            return response_error("Пользователь не найден", 404)
        return jsonify({"success": True})
    except Exception:
        logging.exception("Failed to update user in Supabase")
        return response_error("Не удалось обновить пользователя", 503)


# ==========================================
# TORRENTS / DOWNLOADS
# ==========================================

def validate_torrent_link(value):
    value = str(value or "").strip()

    if not value:
        return "empty", ""

    if len(value) > 2048:
        raise ValueError("Ссылка слишком длинная")

    if value.lower().startswith("magnet:?"):
        if not re.search(r"(?i)(?:^|&)xt=urn:btih:", value[8:]):
            raise ValueError("Некорректная magnet-ссылка")

        return "magnet", value

    parsed = urlparse(value)

    if (
        parsed.scheme != "https"
        or not parsed.netloc
        or parsed.username
        or parsed.password
    ):
        raise ValueError(
            "Обычная ссылка должна начинаться с HTTPS"
        )

    if parsed.scheme != "https":
        raise ValueError("Разрешены только HTTPS-ссылки")

    if parsed.path.lower().endswith(".torrent"):
        return "torrent", value

    return "direct", value


def torrent_payload(data):
    title = str(
        data.get("title", data.get("name", ""))
    ).strip()

    description = str(
        data.get("description", data.get("desc", ""))
    ).strip()

    category = str(data.get("category", "")).strip()
    version = str(data.get("version", "")).strip()
    size = str(data.get("size", "")).strip()
    platform = str(data.get("platform", "")).strip()
    cover_url = str(data.get("cover_url", "")).strip()

    link = str(
        data.get(
            "download_url",
            data.get("url", data.get("magnet_url", ""))
        )
    ).strip()

    if not title:
        raise ValueError("Название обязательно")

    if len(title) > 120:
        raise ValueError("Название слишком длинное")

    if len(description) > 3000:
        raise ValueError("Описание слишком длинное")

    if len(category) > 60:
        raise ValueError("Категория слишком длинная")

    if len(version) > 50 or len(size) > 50:
        raise ValueError("Версия или размер слишком длинные")

    if len(platform) > 100:
        raise ValueError("Платформа слишком длинная")

    if cover_url and not valid_url(cover_url):
        raise ValueError("Некорректная ссылка на обложку")

    if not link:
        raise ValueError("Добавь ссылку для скачивания")

    link_type, normalized_link = validate_torrent_link(link)

    if link_type == "magnet":
        download_url = ""
        magnet_url = normalized_link
    else:
        download_url = normalized_link
        magnet_url = ""

    rights_confirmed = bool(
        data.get("rights_confirmed", data.get("rights", False))
    )

    if not rights_confirmed:
        raise ValueError(
            "Подтверди, что имеешь право распространять этот материал"
        )

    return (
        title,
        description,
        category,
        version,
        size,
        platform,
        cover_url,
        download_url,
        magnet_url,
        1
    )


def torrent_item(row):
    download_url = row["download_url"] or ""
    magnet_url = row["magnet_url"] or ""

    return {
        "id": row["id"],
        "title": row["title"],
        "name": row["title"],
        "description": row["description"] or "",
        "desc": row["description"] or "",
        "category": row["category"] or "",
        "version": row["version"] or "",
        "size": row["size"] or "",
        "platform": row["platform"] or "",
        "cover_url": row["cover_url"] or "",
        "download_url": download_url,
        "url": download_url or magnet_url,
        "magnet_url": magnet_url,
        "magnet": magnet_url,
        "link_type": (
            "magnet" if magnet_url
            else "torrent" if download_url.lower().split("?")[0].endswith(".torrent")
            else "direct"
        ),
        "created_at": row["created_at"]
    }


@app.route("/api/torrents", methods=["GET"])
def get_torrents():
    try:
        rows = supabase_request(
            "GET",
            "select=*&order=id.desc"
        )

        return jsonify({
            "torrents": [
                torrent_item(row)
                for row in rows
            ]
        })

    except Exception:
        logging.exception("Failed to load torrents")
        return response_error(
            "Не удалось загрузить торренты",
            503
        )

@app.route("/api/admin/torrents", methods=["GET"])
@require_roles("owner", "admin", "torrent_manager")
def admin_torrents():
    try:
        rows = supabase_request(
            "GET",
            "select=*&order=id.desc"
        )

        return jsonify({
            "torrents": [
                torrent_item(row)
                for row in rows
            ]
        })

    except Exception:
        logging.exception("Failed to load admin torrents")
        return response_error(
            "Не удалось загрузить торренты",
            503
        )


@app.route("/api/admin/torrents", methods=["POST"])
@require_csrf
@require_roles("owner", "admin", "torrent_manager")
def add_torrent():
    data = request.get_json(silent=True) or {}

    try:
        values = torrent_payload(data)

        payload = {
            "title": values[0],
            "description": values[1],
            "category": values[2],
            "version": values[3],
            "size": values[4],
            "platform": values[5],
            "cover_url": values[6],
            "download_url": values[7],
            "magnet_url": values[8],
            "rights_confirmed": values[9]
        }

        rows = supabase_request(
            "POST",
            payload=payload
        )

        if not rows:
            raise RuntimeError("Supabase returned no inserted row")

        return jsonify({
            "success": True,
            "torrent": torrent_item(rows[0])
        }), 201

    except ValueError as error:
        return response_error(str(error))

    except Exception:
        logging.exception("Failed to add torrent")
        return response_error(
            "Не удалось добавить раздачу",
            503
        )


@app.route("/api/admin/torrents/<int:torrent_id>", methods=["PATCH"])
@require_csrf
@require_roles("owner", "admin", "torrent_manager")
def update_torrent(torrent_id):
    data = request.get_json(silent=True) or {}

    try:
        values = torrent_payload(data)

        payload = {
            "title": values[0],
            "description": values[1],
            "category": values[2],
            "version": values[3],
            "size": values[4],
            "platform": values[5],
            "cover_url": values[6],
            "download_url": values[7],
            "magnet_url": values[8],
            "rights_confirmed": values[9]
        }

        rows = supabase_request(
            "PATCH",
            f"id=eq.{torrent_id}",
            payload
        )

        if not rows:
            return response_error("Раздача не найдена", 404)

        return jsonify({
            "success": True,
            "torrent": torrent_item(rows[0])
        })

    except ValueError as error:
        return response_error(str(error))

    except Exception:
        logging.exception("Failed to update torrent")
        return response_error(
            "Не удалось обновить раздачу",
            503
        )

@app.route("/api/admin/torrents/<int:torrent_id>", methods=["DELETE"])
@require_csrf
@require_roles("owner", "admin", "torrent_manager")
def delete_torrent(torrent_id):
    try:
        rows = supabase_request(
            "DELETE",
            f"id=eq.{torrent_id}"
        )

        if not rows:
            return response_error("Раздача не найдена", 404)

        return jsonify({"success": True})

    except Exception:
        logging.exception("Failed to delete torrent")
        return response_error(
            "Не удалось удалить раздачу",
            503
        )

# ==========================================
# SUPPORT CATEGORIES
# ==========================================

SUPPORT_CATEGORIES = [
    {"value": "PS4", "label": "🎮 Проблема с PS4"},
    {"value": "Телефон", "label": "📱 Проблема с телефоном"},
    {"value": "ПК", "label": "💻 Проблема с ПК"},
    {"value": "Ссылка/скачивание", "label": "🔗 Не работает ссылка"},
    {"value": "Предложение", "label": "💡 Предложение"},
    {"value": "Другая проблема", "label": "❔ Другая проблема"}
]


@app.route("/api/support/categories", methods=["GET"])
def support_categories():
    return jsonify({
        "categories": SUPPORT_CATEGORIES
    })


# ==========================================
# SUPPORT USER API
# ==========================================

@app.route("/api/support/tickets", methods=["GET"])
@require_login
def support_tickets():
    try:
        rows = supabase_table_request(
            "support_tickets",
            "GET",
            f"select=*&user_id=eq.{g.current_user['id']}&order=id.desc"
        )
        return jsonify({"tickets": rows})
    except Exception:
        logging.exception("Failed to load user support tickets")
        return response_error("Не удалось загрузить обращения", 503)


@app.route("/api/support/tickets", methods=["POST"])
@require_csrf
@require_login
def create_ticket():
    data = request.get_json(silent=True) or {}

    category = str(data.get("category", "")).strip()
    description = str(data.get("description", "")).strip()

    allowed = [item["value"] for item in SUPPORT_CATEGORIES]
    if category not in allowed:
        return response_error("Выбери корректную категорию")

    if len(description) < 10 or len(description) > 2000:
        return response_error(
            "Описание должно содержать от 10 до 2000 символов"
        )

    try:
        created = supabase_table_request(
            "support_tickets",
            "POST",
            payload={
                "user_id": g.current_user["id"],
                "category": category,
                "description": description,
                "status": "open"
            }
        )
        if not created:
            raise RuntimeError("Supabase returned no ticket")

        ticket = created[0]
        ticket_id = ticket["id"]

        supabase_table_request(
            "support_messages",
            "POST",
            payload={
                "ticket_id": ticket_id,
                "user_id": g.current_user["id"],
                "sender_type": "user",
                "username": g.current_user["username"],
                "message": description
            }
        )

        notify_owner(
            "🔔 НОВОЕ ОБРАЩЕНИЕ ARTICSUPPORT!\n\n"
            f"👤 Пользователь: {g.current_user['username']}\n"
            f"📂 Категория: {category}\n"
            f"📝 Сообщение:\n{description[:1500]}\n\n"
            f"🎫 Обращение: #{ticket_id}",
            ticket_id=ticket_id
        )

        return jsonify({
            "success": True,
            "ticket": {
                "id": ticket_id,
                "user_id": g.current_user["id"],
                "category": category,
                "status": "open"
            }
        }), 201

    except Exception:
        logging.exception("Failed to create support ticket")
        return response_error("Не удалось создать обращение", 503)


@app.route("/api/support/tickets/<int:ticket_id>", methods=["GET"])
@require_login
def get_ticket(ticket_id):
    try:
        rows = supabase_table_request(
            "support_tickets",
            "GET",
            f"select=*&id=eq.{ticket_id}"
            f"&user_id=eq.{g.current_user['id']}&limit=1"
        )
        ticket = rows[0] if rows else None

        if not ticket:
            return response_error("Обращение не найдено", 404)

        messages = supabase_table_request(
            "support_messages",
            "GET",
            f"select=*&ticket_id=eq.{ticket_id}&order=id.asc"
        )

        ticket["messages"] = messages
        return jsonify({"ticket": ticket})

    except Exception:
        logging.exception("Failed to load support ticket")
        return response_error("Не удалось загрузить обращение", 503)


@app.route(
    "/api/support/tickets/<int:ticket_id>/messages",
    methods=["POST"]
)
@require_csrf
@require_login
def send_ticket_message(ticket_id):
    try:
        rows = supabase_table_request(
            "support_tickets",
            "GET",
            f"select=*&id=eq.{ticket_id}"
            f"&user_id=eq.{g.current_user['id']}&limit=1"
        )
        ticket = rows[0] if rows else None

        if not ticket:
            return response_error("Обращение не найдено", 404)

        if ticket["status"] == "closed":
            return response_error("Обращение закрыто", 403)

        data = request.get_json(silent=True) or {}
        message = str(data.get("message", "")).strip()

        if not message or len(message) > 2000:
            return response_error(
                "Сообщение должно содержать от 1 до 2000 символов"
            )

        supabase_table_request(
            "support_messages",
            "POST",
            payload={
                "ticket_id": ticket_id,
                "user_id": g.current_user["id"],
                "sender_type": "user",
                "username": g.current_user["username"],
                "message": message
            }
        )

        supabase_table_request(
            "support_tickets",
            "PATCH",
            f"id=eq.{ticket_id}",
            {"updated_at": utc_timestamp()}
        )

        notify_owner(
            "💬 НОВОЕ СООБЩЕНИЕ ARTICSUPPORT!\n\n"
            f"👤 Пользователь: {g.current_user['username']}\n"
            f"🎫 Обращение: #{ticket_id}\n\n"
            f"📝 Сообщение:\n{message[:1500]}",
            ticket_id=ticket_id
        )

        return jsonify({"success": True}), 201

    except Exception:
        logging.exception("Failed to send support message")
        return response_error("Не удалось отправить сообщение", 503)


# ==========================================
# PRIVATE SUPPORT BOT API
# ==========================================

def require_support_key(fn):
    @wraps(fn)
    def wrapper(*args, **kwargs):
        expected = os.getenv("SUPPORT_API_KEY", "")
        received = request.headers.get("X-Support-Key", "")

        if not expected:
            return response_error(
                "Support bot API is disabled",
                503
            )

        if not hmac.compare_digest(expected, received):
            return response_error(
                "Invalid support key",
                403
            )

        return fn(*args, **kwargs)

    return wrapper


@app.route("/api/support/bot/tickets", methods=["GET"])
@require_support_key
def bot_tickets():
    status = request.args.get("status", "open")

    if status not in ("open", "closed", "all"):
        return response_error("Invalid status")

    try:
        params = "select=*&order=updated_at.desc&limit=100"
        if status != "all":
            params += "&status=eq." + status

        rows = supabase_table_request(
            "support_tickets",
            "GET",
            params
        )

        user_ids = sorted({
            int(row["user_id"]) for row in rows if row.get("user_id") is not None
        })
        usernames = {}

        if user_ids:
            id_list = ",".join(str(value) for value in user_ids)
            users = supabase_table_request(
                "users",
                "GET",
                f"select=id,username&id=in.({id_list})"
            )
            usernames = {int(user["id"]): user["username"] for user in users}

        for row in rows:
            row["username"] = usernames.get(int(row["user_id"]), "Пользователь")

        return jsonify({"tickets": rows})

    except Exception:
        logging.exception("Support bot failed to list tickets")
        return response_error("Failed to load tickets", 503)


@app.route(
    "/api/support/bot/tickets/<int:ticket_id>",
    methods=["GET"]
)
@require_support_key
def bot_get_ticket(ticket_id):
    try:
        rows = supabase_table_request(
            "support_tickets",
            "GET",
            f"select=*&id=eq.{ticket_id}&limit=1"
        )
        ticket = rows[0] if rows else None

        if not ticket:
            return response_error("Ticket not found", 404)

        users = supabase_table_request(
            "users",
            "GET",
            f"select=id,username&id=eq.{ticket['user_id']}&limit=1"
        )
        ticket["username"] = (
            users[0]["username"] if users else "Пользователь"
        )

        messages = supabase_table_request(
            "support_messages",
            "GET",
            f"select=*&ticket_id=eq.{ticket_id}&order=id.asc"
        )

        ticket["messages"] = messages
        return jsonify({"ticket": ticket})

    except Exception:
        logging.exception("Support bot failed to load ticket")
        return response_error("Failed to load ticket", 503)


@app.route(
    "/api/support/bot/tickets/<int:ticket_id>/messages",
    methods=["POST"]
)
@require_support_key
def bot_send_message(ticket_id):
    try:
        rows = supabase_table_request(
            "support_tickets",
            "GET",
            f"select=id,status&id=eq.{ticket_id}&limit=1"
        )
        ticket = rows[0] if rows else None

        if not ticket:
            return response_error("Ticket not found", 404)

        if ticket["status"] == "closed":
            return response_error("Ticket is closed", 403)

        data = request.get_json(silent=True) or {}
        message = str(data.get("message", "")).strip()

        if not message or len(message) > 2000:
            return response_error("Invalid message")

        supabase_table_request(
            "support_messages",
            "POST",
            payload={
                "ticket_id": ticket_id,
                "user_id": None,
                "sender_type": "admin",
                "username": "Поддержка",
                "message": message
            }
        )

        supabase_table_request(
            "support_tickets",
            "PATCH",
            f"id=eq.{ticket_id}",
            {"updated_at": utc_timestamp()}
        )

        return jsonify({"success": True}), 201

    except Exception:
        logging.exception("Support bot failed to send message")
        return response_error("Failed to send message", 503)


@app.route(
    "/api/support/bot/tickets/<int:ticket_id>",
    methods=["PATCH"]
)
@require_support_key
def bot_update_ticket(ticket_id):
    data = request.get_json(silent=True) or {}
    status = data.get("status")

    if status not in ("open", "closed"):
        return response_error("Invalid status")

    try:
        rows = supabase_table_request(
            "support_tickets",
            "PATCH",
            f"id=eq.{ticket_id}",
            {
                "status": status,
                "updated_at": utc_timestamp()
            }
        )

        if not rows:
            return response_error("Ticket not found", 404)

        return jsonify({"success": True})

    except Exception:
        logging.exception("Support bot failed to update ticket")
        return response_error("Failed to update ticket", 503)


# ==========================================
# HEALTH CHECK
# ==========================================

@app.route("/", methods=["GET"])
def index():
    return send_from_directory(
        os.path.dirname(os.path.abspath(__file__)),
        "index.html"
    )


@app.route("/health", methods=["GET"])
def health():
    return jsonify({
        "status": "ok"
    })


# ==========================================
# STARTUP
# ==========================================

init_db()
seed_catalog()
migrate_sqlite_accounts_and_support()

create_bootstrap_user(
    "OWNER_USERNAME",
    "OWNER_PASSWORD",
    "owner"
)

create_bootstrap_user(
    "ADMIN_USERNAME",
    "ADMIN_PASSWORD",
    "admin"
)


if __name__ == "__main__":
    app.run(
        host="0.0.0.0",
        port=int(os.getenv("PORT", 5000)),
        debug=False
    )
