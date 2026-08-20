import asyncio
import os
import re
import json
import random
import sqlite3
import string
from datetime import datetime, timedelta
from telegram import Update, InlineKeyboardButton, InlineKeyboardMarkup
from telegram.ext import (
    ApplicationBuilder, CommandHandler, CallbackQueryHandler,
    MessageHandler, filters, ContextTypes, ConversationHandler
)
from telethon import TelegramClient
from telethon.errors import (
    SessionPasswordNeededError, PhoneCodeInvalidError, PhoneCodeExpiredError
)

# --- BOTFATHER TOKENİNİ BURAYA YAZ ---
BOT_TOKEN = "8748266083:AAGqCUbkFIzHpuDikaPfjGDEfKD162Wzdvc"

# --- ADMIN TELEGRAM ID'Nİ BURAYA YAZ ---
ADMIN_ID = 8447188103

# JSON Veri Dosyası Yolu
DATA_FILE = "data.json"
DB_FILE = "lisans.db"

# Adım (State) Tanımları
(
    WAIT_API_ID, WAIT_API_HASH, WAIT_PHONE, WAIT_CODE, WAIT_2FA,
    WAIT_TEXT, WAIT_TIME_SEC, WAIT_TIME_MIN, WAIT_MAX_LIMIT,
    WAIT_CUSTOM_ACCOUNT_COUNT
) = range(10)

# Kullanıcı Veri Deposu
USER_DATA = {}

# --- VERİTABANI (LİSANS) İŞLEMLERİ ---

def init_db():
    """SQLite veritabanını ve tabloları oluşturur."""
    conn = sqlite3.connect(DB_FILE)
    cursor = conn.cursor()
    cursor.execute("""
        CREATE TABLE IF NOT EXISTS licenses (
            key TEXT PRIMARY KEY,
            duration_days INTEGER,
            account_slots INTEGER DEFAULT 0,
            is_used INTEGER DEFAULT 0,
            used_by INTEGER DEFAULT NULL,
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        )
    """)
    # Tabloda account_slots sütunu yoksa ekle (eski veritabanları için uyumluluk)
    try:
        cursor.execute("ALTER TABLE licenses ADD COLUMN account_slots INTEGER DEFAULT 0")
    except sqlite3.OperationalError:
        pass

    cursor.execute("""
        CREATE TABLE IF NOT EXISTS user_licenses (
            user_id INTEGER PRIMARY KEY,
            expiry_date TIMESTAMP
        )
    """)
    conn.commit()
    conn.close()

def check_license(user_id):
    """Kullanıcının aktif lisansı olup olmadığını kontrol eder."""
    if user_id == ADMIN_ID:
        return True
        
    conn = sqlite3.connect(DB_FILE)
    cursor = conn.cursor()
    cursor.execute("SELECT expiry_date FROM user_licenses WHERE user_id = ?", (user_id,))
    row = cursor.fetchone()
    conn.close()

    if not row:
        return False
    
    expiry_date = datetime.strptime(row[0], "%Y-%m-%d %H:%M:%S")
    if datetime.now() > expiry_date:
        return False
    return True

def get_remaining_time(user_id):
    """Kullanıcının kalan lisans süresini hesaplar."""
    if user_id == ADMIN_ID:
        return "∞ Sınırsız (Admin)"
        
    conn = sqlite3.connect(DB_FILE)
    cursor = conn.cursor()
    cursor.execute("SELECT expiry_date FROM user_licenses WHERE user_id = ?", (user_id,))
    row = cursor.fetchone()
    conn.close()

    if not row:
        return "❌ Lisans Yok"

    expiry_date = datetime.strptime(row[0], "%Y-%m-%d %H:%M:%S")
    remaining = expiry_date - datetime.now()

    if remaining.total_seconds() <= 0:
        return "🔴 Süresi Dolmuş"

    days = remaining.days
    hours = remaining.seconds // 3600
    minutes = (remaining.seconds % 3600) // 60

    return f"{days} Gün, {hours} Saat, {minutes} Dakika"

def get_account_limit(user_id):
    """Kullanıcının standart paket hakkı ve yüklediği özel ek hesap haklarını toplar."""
    if user_id == ADMIN_ID:
        return 999  # Admin için sınırsız

    conn = sqlite3.connect(DB_FILE)
    cursor = conn.cursor()
    
    # 1. Kullanıcının en son ana paketinin süresine göre temel limitini bul
    cursor.execute("""
        SELECT l.duration_days FROM licenses l 
        WHERE l.used_by = ? AND l.duration_days > 1
        ORDER BY l.created_at DESC LIMIT 1
    """, (user_id,))
    row = cursor.fetchone()
    
    base_limit = 0
    if row:
        duration_days = row[0]
        if duration_days <= 30:
            base_limit = 1
        elif duration_days <= 90:
            base_limit = 2
        elif duration_days <= 180:
            base_limit = 5
        elif duration_days <= 270:
            base_limit = 8
        else:
            base_limit = 15

    # 2. Kullanıcının yüklediği özel ek slot lisanslarındaki hesap haklarını topla
    cursor.execute("""
        SELECT SUM(l.account_slots) FROM licenses l 
        WHERE l.used_by = ? AND l.account_slots > 0
    """, (user_id,))
    slot_row = cursor.fetchone()
    conn.close()

    extra_slots = slot_row[0] if slot_row and slot_row[0] else 0

    return base_limit + extra_slots

def generate_license_key(days, account_slots=0):
    """Rastgele lisans veya özel slot anahtarı üretir."""
    conn = sqlite3.connect(DB_FILE)
    cursor = conn.cursor()
    prefix = "FELIX-SLOT-" if account_slots > 0 else "FELIX-"
    while True:
        key = prefix + ''.join(random.choices(string.ascii_uppercase + string.digits, k=12))
        cursor.execute("SELECT key FROM licenses WHERE key = ?", (key,))
        if not cursor.fetchone():
            break
    
    cursor.execute("INSERT INTO licenses (key, duration_days, account_slots) VALUES (?, ?, ?)", (key, days, account_slots))
    conn.commit()
    conn.close()
    return key

def redeem_license(user_id, key):
    """Lisans anahtarını kullanıcıya tanımlar (Süre veya Ek Hesap Slotu)."""
    conn = sqlite3.connect(DB_FILE)
    cursor = conn.cursor()
    cursor.execute("SELECT duration_days, account_slots, is_used FROM licenses WHERE key = ?", (key,))
    row = cursor.fetchone()

    if not row:
        conn.close()
        return "❌ Geçersiz lisans anahtarı!"

    duration_days, account_slots, is_used = row
    if is_used == 1:
        conn.close()
        return "❌ Bu lisans anahtarı daha önce kullanılmış!"

    # Eğer bu bir özel ek hesap slotu lisanslıysa (süre uzatmaz, slot ekler)
    if account_slots > 0:
        cursor.execute("UPDATE licenses SET is_used = 1, used_by = ? WHERE key = ?", (user_id, key))
        conn.commit()
        conn.close()
        total_limit = get_account_limit(user_id)
        return f"✅ Başarıyla +{account_slots} Özel Hesap Hakkı Eklendi!\n📱 Güncel Toplam Hesap Limitiniz: {total_limit}"

    # Normal süre paketi ise
    cursor.execute("SELECT expiry_date FROM user_licenses WHERE user_id = ?", (user_id,))
    user_row = cursor.fetchone()

    now = datetime.now()
    if user_row:
        current_expiry = datetime.strptime(user_row[0], "%Y-%m-%d %H:%M:%S")
        base_date = current_expiry if current_expiry > now else now
    else:
        base_date = now

    new_expiry = base_date + timedelta(days=duration_days)

    cursor.execute("UPDATE licenses SET is_used = 1, used_by = ? WHERE key = ?", (user_id, key))
    cursor.execute("""
        INSERT INTO user_licenses (user_id, expiry_date) VALUES (?, ?)
        ON CONFLICT(user_id) DO UPDATE SET expiry_date = ?
    """, (user_id, new_expiry.strftime("%Y-%m-%d %H:%M:%S"), new_expiry.strftime("%Y-%m-%d %H:%M:%S")))
    
    conn.commit()
    conn.close()
    return f"✅ Lisans başarıyla aktifleştirildi! Yeni Bitiş: {new_expiry.strftime('%d.%m.%Y %H:%M')}"

# --- VERİ SAKLAMA (JSON) FONKSİYONLARI ---

def load_data():
    global USER_DATA
    if os.path.exists(DATA_FILE):
        try:
            with open(DATA_FILE, "r", encoding="utf-8") as f:
                saved_data = json.load(f)
                USER_DATA = {int(k): v for k, v in saved_data.items()}
                print("[✓] Kullanıcı verileri data.json dosyasından yüklendi.")
        except Exception as e:
            print(f"[!] Veri yükleme hatası: {e}")
            USER_DATA = {}
    else:
        USER_DATA = {}

def save_data():
    try:
        serializable_data = {}
        for chat_id, cfg in USER_DATA.items():
            serializable_cfg = {
                "accounts": {},
                "active_account": cfg.get("active_account"),
                "message_list": cfg.get("message_list", []),
                "delay_sec_min": cfg.get("delay_sec_min", 10),
                "delay_sec_max": cfg.get("delay_sec_max", 20),
                "delay_minutes": cfg.get("delay_minutes", 15),
                "daily_limit": cfg.get("daily_limit", 500),
                "sent_today": cfg.get("sent_today", 0)
            }
            for phone, acc in cfg.get("accounts", {}).items():
                serializable_cfg["accounts"][phone] = {
                    "api_id": acc.get("api_id"),
                    "api_hash": acc.get("api_hash"),
                    "session_name": acc.get("session_name")
                }
            serializable_data[str(chat_id)] = serializable_cfg

        with open(DATA_FILE, "w", encoding="utf-8") as f:
            json.dump(serializable_data, f, ensure_ascii=False, indent=4)
    except Exception as e:
        print(f"[!] Veri kaydetme hatası: {e}")

def get_user_config(chat_id):
    if chat_id not in USER_DATA:
        USER_DATA[chat_id] = {
            "accounts": {},
            "active_account": None,
            "message_list": ["Felix Otomatik Mesaj Botu Aktif!"],
            "delay_sec_min": 10,
            "delay_sec_max": 20,
            "delay_minutes": 15,
            "daily_limit": 500,
            "sent_today": 0,
            "status": "STOPPED",
            "task": None
        }
        save_data()
    else:
        if "status" not in USER_DATA[chat_id]:
            USER_DATA[chat_id]["status"] = "STOPPED"
        if "task" not in USER_DATA[chat_id]:
            USER_DATA[chat_id]["task"] = None
        if "delay_sec_min" not in USER_DATA[chat_id]:
            USER_DATA[chat_id]["delay_sec_min"] = 10
        if "delay_sec_max" not in USER_DATA[chat_id]:
            USER_DATA[chat_id]["delay_sec_max"] = 20
        if "delay_minutes" not in USER_DATA[chat_id]:
            USER_DATA[chat_id]["delay_minutes"] = 15
    return USER_DATA[chat_id]

async def init_telethon_client(chat_id, phone):
    cfg = get_user_config(chat_id)
    acc = cfg["accounts"].get(phone)
    if not acc:
        return None

    if "client" in acc and acc["client"] and acc["client"].is_connected():
        return acc["client"]

    session_name = acc.get("session_name", f"session_{chat_id}_{phone.replace('+', '')}")
    client = TelegramClient(session_name, acc["api_id"], acc["api_hash"])
    await client.connect()

    if await client.is_user_authorized():
        acc["client"] = client
        acc["session_name"] = session_name
        dialogs = await client.get_dialogs()
        acc["groups"] = [d for d in dialogs if d.is_group]
        return client
    else:
        return None

# --- MENÜ BİLEŞENLERİ ---

def build_main_menu(chat_id):
    cfg = get_user_config(chat_id)
    active_acc = cfg["active_account"]
    acc_status = f"✅ {active_acc}" if active_acc else "❌ Hesap Yok"
    msg_count = len(cfg["message_list"])
    account_limit = get_account_limit(chat_id)
    current_count = len(cfg.get("accounts", {}))

    keyboard = [
        [InlineKeyboardButton(f"👥 Aktif Hesap ({current_count}/{account_limit}): {acc_status}", callback_data="menu_accounts")],
        [InlineKeyboardButton("📋 Grupları Listele", callback_data="btn_list_groups")],
        [
            InlineKeyboardButton(f"📝 Mesajlar ({msg_count} Adet)", callback_data="menu_messages"),
            InlineKeyboardButton("⏱️ Zamanlama", callback_data="btn_trigger_timing")
        ],
        [
            InlineKeyboardButton("🛡️ Anti-Spam & Limit", callback_data="menu_antispam"),
            InlineKeyboardButton("🔑 Lisans Bilgisi", callback_data="menu_license")
        ],
        [InlineKeyboardButton("🛒 Lisans Satın Al / Fiyatlar", callback_data="menu_shop")],
    ]

    if cfg["status"] == "STOPPED":
        keyboard.append([InlineKeyboardButton("🚀 Otomasyonu Başlat", callback_data="btn_start_auto")])
    elif cfg["status"] == "RUNNING":
        keyboard.append([
            InlineKeyboardButton("⏸️ Duraklat", callback_data="btn_pause_auto"),
            InlineKeyboardButton("🛑 Durdur", callback_data="btn_stop_auto")
        ])
    elif cfg["status"] == "PAUSED":
        keyboard.append([
            InlineKeyboardButton("▶️ Devam Et", callback_data="btn_resume_auto"),
            InlineKeyboardButton("🛑 Durdur", callback_data="btn_stop_auto")
        ])

    return InlineKeyboardMarkup(keyboard)

def get_panel_text(chat_id):
    cfg = get_user_config(chat_id)
    active_acc = cfg["active_account"]
    acc_info = cfg["accounts"].get(active_acc, {}) if active_acc else {}
    group_count = len(acc_info.get("groups", []))
    remaining_license = get_remaining_time(chat_id)
    account_limit = get_account_limit(chat_id)
    current_count = len(cfg.get("accounts", {}))

    status_map = {
        "STOPPED": "🔴 DURDURULDU",
        "RUNNING": "🟢 ÇALIŞIYOR",
        "PAUSED": "🟡 DURAKLATILDI"
    }

    msg_preview = ""
    for idx, m in enumerate(cfg["message_list"], start=1):
        clean_m = m.replace('\n', ' ')
        if len(clean_m) > 35:
            clean_m = clean_m[:35] + "..."
        msg_preview += f"{idx}. `{clean_m}`\n"

    if not msg_preview:
        msg_preview = "⚠️ *Ekli mesaj bulunmuyor!*\n"

    sec_str = f"{cfg['delay_sec_min']}-{cfg['delay_sec_max']}" if cfg['delay_sec_min'] != cfg['delay_sec_max'] else f"{cfg['delay_sec_min']}"

    return (
        "🤖 **Felix Otomatik Mesaj Botu - Kontrol Paneli**\n"
        "💬 **İletişim & Destek:** @FelixMeta\n"
        "━━━━━━━━━━━━━━━━━━━━━━━━━━━━\n"
        f"🔑 **Lisans Durumu:** {remaining_license}\n"
        f"📱 **Hesap Limiti:** {current_count} / {account_limit} Kullanımda\n"
        f"📱 **Aktif Hesap:** `{active_acc or 'Yok'}`\n"
        f"⚡ **Otomasyon Durumu:** {status_map[cfg['status']]}\n"
        f"👥 **Katılınan Grup Sayısı:** {group_count}\n"
        "━━━━━━━━━━━━━━━━━━━━━━━━━━━━\n"
        f"⏱️ **Mesaj Aralığı:** {sec_str} Saniye\n"
        f"⏳ **Tur Bekleme Süresi:** {cfg['delay_minutes']} Dakika\n"
        f"🛡️ **Günlük Gönderim Limiti:** {cfg['sent_today']} / {cfg['daily_limit']}\n"
        "━━━━━━━━━━━━━━━━━━━━━━━━━━━━\n"
        f"📝 **Kayıtlı Mesaj Metinleri ({len(cfg['message_list'])} Adet):**\n"
        f"{msg_preview}\n"
        "Aşağıdaki butonları kullanarak otomasyonu yönetebilirsiniz 👇"
    )

# --- KOMUT VE TIKLAMA YÖNETİMİ ---

async def start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    chat_id = update.effective_chat.id

    if not check_license(chat_id):
        await update.message.reply_text(
            "❌ **Lisansınız Bulunmuyor veya Süresi Bitmiş!**\n\n"
            "Botu kullanabilmek için geçerli bir lisans anahtarına ihtiyacınız var.\n"
            "Lisans anahtarını aktifleştirmek için komut:\n"
            "`/lisans <Anahtar>` (Örn: `/lisans FELIX-ABC123XYZ`)",
            parse_mode="Markdown"
        )
        return

    cfg = get_user_config(chat_id)
    if cfg["active_account"]:
        await init_telethon_client(chat_id, cfg["active_account"])

    await update.message.reply_text(
        get_panel_text(chat_id),
        reply_markup=build_main_menu(chat_id),
        parse_mode="Markdown"
    )

async def lisans_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    chat_id = update.effective_chat.id
    args = context.args
    if not args:
        await update.message.reply_text("⚠️ Lütfen lisans anahtarınızı girin.\nÖrnek: `/lisans FELIX-ABC123XYZ`", parse_mode="Markdown")
        return

    key = args[0].strip()
    result_msg = redeem_license(chat_id, key)
    await update.message.reply_text(result_msg)

async def admin_panel(update: Update, context: ContextTypes.DEFAULT_TYPE):
    chat_id = update.effective_chat.id
    if chat_id != ADMIN_ID:
        await update.message.reply_text("❌ Bu komutu kullanmaya yetkiniz yok.")
        return

    keyboard = [
        [InlineKeyboardButton("📊 Aktif Kullanıcıları & Lisansları Gör", callback_data="admin_view_users")],
        [InlineKeyboardButton("➕ 1 Aylık Lisans Üret (1 Hesap - 30 Gün)", callback_data="gen_key_30")],
        [InlineKeyboardButton("➕ 3 Aylık Lisans Üret (2 Hesap - 90 Gün)", callback_data="gen_key_90")],
        [InlineKeyboardButton("➕ 6 Aylık Lisans Üret (5 Hesap - 180 Gün)", callback_data="gen_key_180")],
        [InlineKeyboardButton("➕ 9 Aylık Lisans Üret (8 Hesap - 270 Gün)", callback_data="gen_key_270")],
        [InlineKeyboardButton("➕ 12 Aylık Lisans Üret (15 Hesap - 365 Gün)", callback_data="gen_key_365")],
        [InlineKeyboardButton("➕ Özel Hesap Ekleme Lisansı Üret (Adet Belirle)", callback_data="trigger_gen_custom_slot")],
        [InlineKeyboardButton("◀️ Ana Menüye Dön", callback_data="menu_main")]
    ]
    await update.message.reply_text(
        "👑 **Admin Paneli - Yönetim ve Lisans Üretici**\n\nAşağıdan kullanıcı istatistiklerini inceleyebilir veya yeni lisans üretebilirsin:",
        reply_markup=InlineKeyboardMarkup(keyboard),
        parse_mode="Markdown"
    )

async def handle_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    await query.answer()
    chat_id = query.message.chat_id

    if not check_license(chat_id) and not query.data.startswith("menu_license") and not query.data.startswith("menu_shop"):
        await query.edit_message_text(
            "❌ **Lisansınızın süresi dolmuş veya hiç lisansınız yok!**\n"
            "Lütfen yöneticiden yeni bir lisans temin edin ve `/lisans <anahtar>` komutuyla yükleyin."
        )
        return

    cfg = get_user_config(chat_id)
    data = query.data

    if data == "menu_main":
        await query.edit_message_text(
            get_panel_text(chat_id),
            reply_markup=build_main_menu(chat_id),
            parse_mode="Markdown"
        )

    elif data == "menu_license":
        rem = get_remaining_time(chat_id)
        limit = get_account_limit(chat_id)
        keyboard = [[InlineKeyboardButton("◀️ Ana Menü", callback_data="menu_main")]]
        await query.edit_message_text(
            f"🔑 **Lisans ve Paket Bilgileriniz**\n\n"
            f"• **Kalan Süre:** {rem}\n"
            f"• **Maksimum Hesap Hakkı:** {limit} Adet\n\n"
            f"💡 Lisansınızı uzatmak için `/lisans <anahtar>` komutunu kullanabilirsiniz.",
            reply_markup=InlineKeyboardMarkup(keyboard),
            parse_mode="Markdown"
        )

    elif data == "menu_shop":
        keyboard = [
            [InlineKeyboardButton("💬 Destek & İletişim ile Satın Al", url="https://t.me/FelixMeta")],
            [InlineKeyboardButton("◀️ Ana Menüye Dön", callback_data="menu_main")]
        ]
        await query.edit_message_text(
            "🛒 **Felix Bot - Paketler ve Fiyatlar**\n\n"
            "• **1 Aylık (30 Gün):** 1 Hesap Hakkı — **999 TL**\n"
            "• **3 Aylık (90 Gün):** 2 Hesap Hakkı — **2.499 TL**\n"
            "• **6 Aylık (180 Gün):** 5 Hesap Hakkı — **4.499 TL**\n"
            "• **9 Aylık (270 Gün):** 8 Hesap Hakkı — **6.299 TL**\n"
            "• **12 Aylık (365 Gün):** 15 Hesap Hakkı — **7.999 TL**\n\n"
            "➕ **Ekstra:** +1 Hesap Hakkı — **150 TL**\n\n"
            "💳 **Satın Alma İşlemi İçin:**\n"
            "Aşağıdaki butona tıklayarak yetkili ile iletişime geçebilirsiniz.",
            reply_markup=InlineKeyboardMarkup(keyboard),
            parse_mode="Markdown"
        )

    # Admin: Tüm aktif kullanıcıları ve detaylı lisanslarını listeleme
    elif data == "admin_view_users" and chat_id == ADMIN_ID:
        conn = sqlite3.connect(DB_FILE)
        cursor = conn.cursor()
        cursor.execute("SELECT user_id, expiry_date FROM user_licenses")
        rows = cursor.fetchall()
        conn.close()

        if not rows:
            await query.message.reply_text(
                "⚠️ **Veritabanında kayıtlı kullanıcı bulunmuyor.**\n\n"
                "Kullanıcılar `/lisans <anahtar>` komutuyla ilk anahtarlarını aktifleştirdiklerinde burada görünecekler.",
                parse_mode="Markdown"
            )
            return

        out_msg = "📊 **Kullanıcı Listesi ve Detaylı Lisans Bilgileri:**\n\n"
        now = datetime.now()
        active_count = 0

        for r in rows:
            u_id, exp_str = r
            exp_date = datetime.strptime(exp_str, "%Y-%m-%d %H:%M:%S")
            
            if exp_date > now:
                status_icon = "🟢 Aktif"
                active_count += 1
            else:
                status_icon = "🔴 Süresi Dolmuş"

            acc_limit = get_account_limit(u_id)
            
            remaining = exp_date - now
            if remaining.total_seconds() > 0:
                rem_days = remaining.days
                rem_str = f"{rem_days} Gün Kaldı"
            else:
                rem_str = "Süresi Bitti"

            out_msg += (
                f"👤 **Kullanıcı ID:** `{u_id}`\n"
                f"📌 **Durum:** {status_icon} ({rem_str})\n"
                f"📱 **Hesap Hakkı Limiti:** `{acc_limit} Adet`\n"
                f"⏳ **Bitiş Tarihi:** `{exp_str}`\n"
                f"━━━━━━━━━━━━━━━━━━━━\n"
            )

        summary_text = f"👥 **Toplam Kayıtlı:** {len(rows)} | 🟢 **Aktif Lisanslı:** {active_count}\n\n" + out_msg
        
        if len(summary_text) > 4096:
            summary_text = summary_text[:4000] + "\n\n*(Liste çok uzun olduğu için kesildi)*"

        keyboard = [[InlineKeyboardButton("◀️ Admin Paneline Dön", callback_data="admin_back")]]
        await query.edit_message_text(summary_text, reply_markup=InlineKeyboardMarkup(keyboard), parse_mode="Markdown")

    elif data == "admin_back" and chat_id == ADMIN_ID:
        keyboard = [
            [InlineKeyboardButton("📊 Aktif Kullanıcıları & Lisansları Gör", callback_data="admin_view_users")],
            [InlineKeyboardButton("➕ 1 Aylık Lisans Üret (1 Hesap - 30 Gün)", callback_data="gen_key_30")],
            [InlineKeyboardButton("➕ 3 Aylık Lisans Üret (2 Hesap - 90 Gün)", callback_data="gen_key_90")],
            [InlineKeyboardButton("➕ 6 Aylık Lisans Üret (5 Hesap - 180 Gün)", callback_data="gen_key_180")],
            [InlineKeyboardButton("➕ 9 Aylık Lisans Üret (8 Hesap - 270 Gün)", callback_data="gen_key_270")],
            [InlineKeyboardButton("➕ 12 Aylık Lisans Üret (15 Hesap - 365 Gün)", callback_data="gen_key_365")],
            [InlineKeyboardButton("➕ Özel Hesap Ekleme Lisansı Üret (Adet Belirle)", callback_data="trigger_gen_custom_slot")],
            [InlineKeyboardButton("◀️ Ana Menüye Dön", callback_data="menu_main")]
        ]
        await query.edit_message_text(
            "👑 **Admin Paneli - Yönetim ve Lisans Üretici**\n\nAşağıdan kullanıcı istatistiklerini inceleyebilir veya yeni lisans üretebilirsin:",
            reply_markup=InlineKeyboardMarkup(keyboard),
            parse_mode="Markdown"
        )

    # Admin Lisans Üretim Callbackleri
    elif data == "gen_key_30" and chat_id == ADMIN_ID:
        key = generate_license_key(30, 0)
        await query.message.reply_text(f"✅ **1 Aylık (1 Hesap / 30 Gün) Lisans Üretildi:**\n`{key}`", parse_mode="Markdown")
    elif data == "gen_key_90" and chat_id == ADMIN_ID:
        key = generate_license_key(90, 0)
        await query.message.reply_text(f"✅ **3 Aylık (2 Hesap / 90 Gün) Lisans Üretildi:**\n`{key}`", parse_mode="Markdown")
    elif data == "gen_key_180" and chat_id == ADMIN_ID:
        key = generate_license_key(180, 0)
        await query.message.reply_text(f"✅ **6 Aylık (5 Hesap / 180 Gün) Lisans Üretildi:**\n`{key}`", parse_mode="Markdown")
    elif data == "gen_key_270" and chat_id == ADMIN_ID:
        key = generate_license_key(270, 0)
        await query.message.reply_text(f"✅ **9 Aylık (8 Hesap / 270 Gün) Lisans Üretildi:**\n`{key}`", parse_mode="Markdown")
    elif data == "gen_key_365" and chat_id == ADMIN_ID:
        key = generate_license_key(365, 0)
        await query.message.reply_text(f"✅ **12 Aylık (15 Hesap / 365 Gün) Lisans Üretildi:**\n`{key}`", parse_mode="Markdown")

    elif data == "menu_messages":
        keyboard = [
            [InlineKeyboardButton("➕ Yeni Mesaj Ekle", callback_data="btn_add_text")],
            [InlineKeyboardButton("📋 Mesajları Listele", callback_data="btn_list_texts")],
            [
                InlineKeyboardButton("❌ Tekil Mesaj Sil", callback_data="menu_delete_single_msg"),
                InlineKeyboardButton("🗑️ Tümünü Sil", callback_data="btn_clear_texts")
            ],
            [InlineKeyboardButton("◀️ Ana Menü", callback_data="menu_main")]
        ]
        await query.edit_message_text(
            "📝 **Mesaj Metinleri Yönetimi**\n\n"
            "Birden fazla mesaj ekleyebilirsiniz. Bot gruplara mesaj atarken bu mesajlar arasından **rastgele** birini seçecektir.\n\n"
            f"• **Toplam Mesaj:** {len(cfg['message_list'])} Adet",
            reply_markup=InlineKeyboardMarkup(keyboard),
            parse_mode="Markdown"
        )

    elif data == "menu_delete_single_msg":
        if not cfg["message_list"]:
            await query.answer("❌ Silinecek mesaj bulunmuyor!", show_alert=True)
            return

        keyboard = []
        for idx, m in enumerate(cfg["message_list"]):
            clean_m = m.replace('\n', ' ')
            if len(clean_m) > 25:
                clean_m = clean_m[:25] + "..."
            keyboard.append([InlineKeyboardButton(f"❌ {idx+1}. {clean_m}", callback_data=f"del_msg_{idx}")])

        keyboard.append([InlineKeyboardButton("◀️ Geri Dön", callback_data="menu_messages")])

        await query.edit_message_text(
            "🗑️ **Silmek istediğiniz mesajın üzerine tıklayın:**",
            reply_markup=InlineKeyboardMarkup(keyboard),
            parse_mode="Markdown"
        )

    elif data.startswith("del_msg_"):
        idx_to_del = int(data.replace("del_msg_", ""))
        if 0 <= idx_to_del < len(cfg["message_list"]):
            cfg["message_list"].pop(idx_to_del)
            save_data()
            await query.answer(f"✅ Mesaj silindi!", show_alert=True)
        
        if cfg["message_list"]:
            keyboard = []
            for idx, m in enumerate(cfg["message_list"]):
                clean_m = m.replace('\n', ' ')
                if len(clean_m) > 25:
                    clean_m = clean_m[:25] + "..."
                keyboard.append([InlineKeyboardButton(f"❌ {idx+1}. {clean_m}", callback_data=f"del_msg_{idx}")])
            keyboard.append([InlineKeyboardButton("◀️ Geri Dön", callback_data="menu_messages")])
            
            await query.edit_message_text(
                "🗑️ **Silmek istediğiniz mesajın üzerine tıklayın:**",
                reply_markup=InlineKeyboardMarkup(keyboard),
                parse_mode="Markdown"
            )
        else:
            await query.edit_message_text(
                get_panel_text(chat_id),
                reply_markup=build_main_menu(chat_id),
                parse_mode="Markdown"
            )

    elif data == "btn_list_texts":
        if not cfg["message_list"]:
            await query.answer("❌ Ekli mesaj bulunmuyor!", show_alert=True)
            return
        
        msg_out = "📝 **EKLİ MESAJ METİNLERİNİZ:**\n\n"
        for idx, m in enumerate(cfg["message_list"], start=1):
            msg_out += f"**{idx}. Mesaj:**\n`{m}`\n━━━━━━━━━━━━━━━━━━━━\n"
        
        await query.message.reply_text(msg_out, parse_mode="Markdown")

    elif data == "btn_clear_texts":
        cfg["message_list"] = []
        save_data()
        await query.answer("🗑️ Tüm mesajlar silindi!", show_alert=True)
        await query.edit_message_text(
            get_panel_text(chat_id),
            reply_markup=build_main_menu(chat_id),
            parse_mode="Markdown"
        )

    elif data == "btn_list_groups":
        active_acc = cfg["active_account"]
        if not active_acc or active_acc not in cfg["accounts"]:
            await query.answer("❌ Lütfen önce bir hesap ekleyin veya seçin!", show_alert=True)
            return

        client = await init_telethon_client(chat_id, active_acc)
        if not client:
            await query.answer("❌ Oturum süresi dolmuş. Lütfen hesabı tekrar ekleyin.", show_alert=True)
            return

        groups = cfg["accounts"][active_acc].get("groups", [])
        if not groups:
            await query.message.reply_text("⚠️ Hesabınıza ait herhangi bir grup bulunamadı.")
            return

        msg_out = f"📋 **{active_acc} HESABINA AİT GRUPLAR ({len(groups)} Adet):**\n\n"
        for idx, g in enumerate(groups, start=1):
            msg_out += f"{idx}. **{g.name}**\n"
            if idx % 25 == 0:
                await query.message.reply_text(msg_out, parse_mode="Markdown")
                msg_out = ""

        if msg_out:
            await query.message.reply_text(msg_out, parse_mode="Markdown")

    elif data == "menu_accounts":
        keyboard = []
        for phone in cfg["accounts"].keys():
            mark = "⭐ " if phone == cfg["active_account"] else ""
            keyboard.append([InlineKeyboardButton(f"{mark}{phone}", callback_data=f"switch_acc_{phone}")])
        
        keyboard.append([InlineKeyboardButton("➕ Yeni Hesap Ekle", callback_data="btn_add_account")])
        keyboard.append([InlineKeyboardButton("◀️ Ana Menü", callback_data="menu_main")])

        await query.edit_message_text(
            "👥 **Çoklu Hesap Yönetimi**\n\nKullanmak istediğiniz hesabı seçin veya yenisini ekleyin:",
            reply_markup=InlineKeyboardMarkup(keyboard),
            parse_mode="Markdown"
        )

    elif data.startswith("switch_acc_"):
        phone = data.replace("switch_acc_", "")
        cfg["active_account"] = phone
        save_data()
        await init_telethon_client(chat_id, phone)
        await query.answer(f"Aktif hesap değiştirildi: {phone}", show_alert=True)
        await query.edit_message_text(
            get_panel_text(chat_id),
            reply_markup=build_main_menu(chat_id),
            parse_mode="Markdown"
        )

    elif data == "menu_antispam":
        keyboard = [
            [InlineKeyboardButton("🎯 Günlük Mesaj Limitini Ayarla", callback_data="btn_set_limit")],
            [InlineKeyboardButton("◀️ Ana Menü", callback_data="menu_main")]
        ]
        sec_str = f"{cfg['delay_sec_min']}-{cfg['delay_sec_max']}" if cfg['delay_sec_min'] != cfg['delay_sec_max'] else f"{cfg['delay_sec_min']}"
        await query.edit_message_text(
            "🛡️ **Anti-Spam & Güvenlik Ayarları**\n\n"
            f"• **Mesaj Gönderim Aralığı:** {sec_str} Saniye\n"
            f"• **Günlük Limit:** {cfg['daily_limit']} Mesaj (Atılan: {cfg['sent_today']})",
            reply_markup=InlineKeyboardMarkup(keyboard),
            parse_mode="Markdown"
        )

    elif data == "btn_start_auto":
        active_acc = cfg["active_account"]
        if not active_acc or active_acc not in cfg["accounts"]:
            await query.answer("❌ Lütfen önce bir hesap ekleyin veya seçin!", show_alert=True)
            return

        if not cfg["message_list"]:
            await query.answer("❌ Lütfen en az 1 mesaj metni ekleyin!", show_alert=True)
            return

        client = await init_telethon_client(chat_id, active_acc)
        if not client:
            await query.answer("❌ Oturum açılamadı. Lütfen hesabı tekrar ekleyin.", show_alert=True)
            return

        cfg["status"] = "RUNNING"
        await query.edit_message_text(
            get_panel_text(chat_id),
            reply_markup=build_main_menu(chat_id),
            parse_mode="Markdown"
        )
        await query.message.reply_text("🚀 **Otomasyon Başlatıldı!**")
        cfg["task"] = asyncio.create_task(run_automation(context, chat_id))

    elif data == "btn_pause_auto":
        cfg["status"] = "PAUSED"
        await query.edit_message_text(
            get_panel_text(chat_id),
            reply_markup=build_main_menu(chat_id),
            parse_mode="Markdown"
        )
        await query.message.reply_text("⏸️ **Otomasyon Duraklatıldı.**")

    elif data == "btn_resume_auto":
        cfg["status"] = "RUNNING"
        await query.edit_message_text(
            get_panel_text(chat_id),
            reply_markup=build_main_menu(chat_id),
            parse_mode="Markdown"
        )
        await query.message.reply_text("▶️ **Otomasyon Devam Ediyor...**")

    elif data == "btn_stop_auto":
        cfg["status"] = "STOPPED"
        if cfg["task"]:
            cfg["task"].cancel()
            cfg["task"] = None
        await query.edit_message_text(
            get_panel_text(chat_id),
            reply_markup=build_main_menu(chat_id),
            parse_mode="Markdown"
        )
        await query.message.reply_text("🛑 **Otomasyon Durduruldu.**")

# --- CONVERSATION TRIGGER'LAR ---

async def trigger_add_account(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    await query.answer()
    chat_id = query.message.chat_id

    if not check_license(chat_id):
        return

    account_limit = get_account_limit(chat_id)
    cfg = get_user_config(chat_id)
    current_count = len(cfg.get("accounts", {}))

    if chat_id != ADMIN_ID and current_count >= account_limit:
        await query.message.reply_text(
            f"❌ **Hesap Sınırına Ulaştınız!**\n\n"
            f"Mevcut paketinizle en fazla {account_limit} adet Telegram hesabı ekleyebilirsiniz.\n"
            f"Daha fazla hesap eklemek için üst paketlere geçiş yapabilirsiniz.",
            parse_mode="Markdown"
        )
        return ConversationHandler.END

    await query.message.reply_text("🔑 Lütfen **API ID** değerinizi girin:")
    return WAIT_API_ID

async def trigger_add_text(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    await query.answer()
    if not check_license(query.message.chat_id):
        return
    await query.message.reply_text("📝 Eklemek istediğiniz **Yeni Mesaj Metnini** yazın:")
    return WAIT_TEXT

async def trigger_timing(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    await query.answer()
    if not check_license(query.message.chat_id):
        return
    await query.message.reply_text(
        "⏱️ **Zamanlama Ayarı (1/2)**\n\n"
        "Mesajınız kaç saniyede bir gönderilsin?\n"
        "*(Tek bir sayı veya aralık yazabilirsiniz. Örn: `10` veya `10-20`)*:"
    )
    return WAIT_TIME_SEC

async def trigger_set_limit(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    await query.answer()
    if not check_license(query.message.chat_id):
        return
    await query.message.reply_text("🎯 Günlük maksimum **Mesaj Limitini** girin (Örn: 300):")
    return WAIT_MAX_LIMIT

async def trigger_gen_custom_slot(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    await query.answer()
    chat_id = query.message.chat_id
    if chat_id != ADMIN_ID:
        return
    await query.message.reply_text("🔢 Bu lisans kullanıcıya **kaç adet ekstra hesap hakkı** sağlasın? (Sadece sayı girin, örn: `3`):")
    return WAIT_CUSTOM_ACCOUNT_COUNT

# --- ADIM DİNLENEN INPUT'LAR ---

async def get_custom_account_count(update: Update, context: ContextTypes.DEFAULT_TYPE):
    chat_id = update.effective_chat.id
    if chat_id != ADMIN_ID:
        return ConversationHandler.END

    text = update.message.text.strip()
    if not text.isdigit() or int(text) <= 0:
        await update.message.reply_text("❌ Lütfen geçerli pozitif bir tam sayı girin (Örn: `3`):")
        return WAIT_CUSTOM_ACCOUNT_COUNT

    slots = int(text)
    key = generate_license_key(0, slots)
    await update.message.reply_text(
        f"✅ **+{slots} Hesap Haklı Özel Lisans Üretildi!**\n\n"
        f"Anahtar:\n`{key}`",
        reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton("◀️ Ana Menü", callback_data="menu_main")]]),
        parse_mode="Markdown"
    )
    return ConversationHandler.END

async def get_api_id(update: Update, context: ContextTypes.DEFAULT_TYPE):
    text = update.message.text.strip()
    if not text.isdigit():
        await update.message.reply_text("❌ API ID sadece sayı olmalıdır. Tekrar girin:")
        return WAIT_API_ID

    context.user_data["temp_api_id"] = int(text)
    await update.message.reply_text("✅ API ID alındı. Şimdi **API HASH** değerinizi girin:")
    return WAIT_API_HASH

async def get_api_hash(update: Update, context: ContextTypes.DEFAULT_TYPE):
    context.user_data["temp_api_hash"] = update.message.text.strip()
    await update.message.reply_text("✅ API HASH alındı. Şimdi **Telefon Numaranızı** (`+90...`) girin:")
    return WAIT_PHONE

async def get_phone(update: Update, context: ContextTypes.DEFAULT_TYPE):
    chat_id = update.effective_chat.id
    phone = update.message.text.strip().replace(" ", "")
    context.user_data["temp_phone"] = phone

    api_id = context.user_data["temp_api_id"]
    api_hash = context.user_data["temp_api_hash"]

    msg = await update.message.reply_text("🔄 Telegram'a bağlanılıyor...")
    try:
        session_name = f"session_{chat_id}_{phone.replace('+', '')}"
        client = TelegramClient(session_name, api_id, api_hash)
        await client.connect()

        if not await client.is_user_authorized():
            res = await client.send_code_request(phone)
            context.user_data["temp_code_hash"] = res.phone_code_hash
            context.user_data["temp_client"] = client

            await msg.edit_text(
                "📲 **Doğrulama Kodu Gönderildi!**\n\n"
                "Kodu **aralarında boşluk bırakarak** girin (Örn: `1 2 3 4 5`):",
                parse_mode="Markdown"
            )
            return WAIT_CODE
        else:
            context.user_data["temp_client"] = client
            return await on_login_success(update, context)
    except Exception as e:
        await msg.edit_text(f"❌ Hata: {e}\nLütfen menüden tekrar deneyin.")
        return ConversationHandler.END

async def get_code(update: Update, context: ContextTypes.DEFAULT_TYPE):
    raw_code = update.message.text.strip()
    code = re.sub(r'\D', '', raw_code)

    client: TelegramClient = context.user_data.get("temp_client")
    phone = context.user_data.get("temp_phone")
    code_hash = context.user_data.get("temp_code_hash")

    try:
        await client.sign_in(phone=phone, code=code, phone_code_hash=code_hash)
        return await on_login_success(update, context)
    except SessionPasswordNeededError:
        await update.message.reply_text("🔐 2FA Şifrenizi girin:")
        return WAIT_2FA
    except Exception as e:
        await update.message.reply_text(f"❌ Kod Hatalı ({e}). Boşluklu tekrar yazın (Örn: `1 2 3 4 5`):")
        return WAIT_CODE

async def get_2fa(update: Update, context: ContextTypes.DEFAULT_TYPE):
    client: TelegramClient = context.user_data["temp_client"]
    try:
        await client.sign_in(password=update.message.text.strip())
        return await on_login_success(update, context)
    except Exception as e:
        await update.message.reply_text(f"❌ Şifre Hatalı ({e}). Tekrar girin:")
        return WAIT_2FA

async def on_login_success(update: Update, context: ContextTypes.DEFAULT_TYPE):
    chat_id = update.effective_chat.id
    cfg = get_user_config(chat_id)

    phone = context.user_data["temp_phone"]
    client: TelegramClient = context.user_data["temp_client"]

    dialogs = await client.get_dialogs()
    groups = [d for d in dialogs if d.is_group]
    session_name = f"session_{chat_id}_{phone.replace('+', '')}"

    cfg["accounts"][phone] = {
        "api_id": context.user_data["temp_api_id"],
        "api_hash": context.user_data["temp_api_hash"],
        "session_name": session_name,
        "client": client,
        "groups": groups
    }
    cfg["active_account"] = phone

    save_data()

    await update.message.reply_text(
        f"🎉 **{phone} Hesabı Başarıyla Eklendi ve Kaydedildi!**\n"
        f"📋 Algılanan Grup Sayısı: {len(groups)}",
        reply_markup=build_main_menu(chat_id),
        parse_mode="Markdown"
    )
    return ConversationHandler.END

async def set_text_input(update: Update, context: ContextTypes.DEFAULT_TYPE):
    chat_id = update.effective_chat.id
    new_msg = update.message.text.strip()
    cfg = get_user_config(chat_id)
    
    cfg["message_list"].append(new_msg)
    save_data()
    
    await update.message.reply_text(
        f"✅ **Mesaj Eklendi!** (Toplam {len(cfg['message_list'])} Mesaj)",
        reply_markup=build_main_menu(chat_id),
        parse_mode="Markdown"
    )
    return ConversationHandler.END

async def get_time_sec_input(update: Update, context: ContextTypes.DEFAULT_TYPE):
    chat_id = update.effective_chat.id
    text = update.message.text.strip()
    cfg = get_user_config(chat_id)

    if "-" in text:
        parts = text.split("-")
        if len(parts) == 2 and parts[0].isdigit() and parts[1].isdigit():
            min_s, max_s = int(parts[0]), int(parts[1])
            if max_s >= min_s and min_s > 0:
                cfg["delay_sec_min"] = min_s
                cfg["delay_sec_max"] = max_s
            else:
                await update.message.reply_text("❌ Geçersiz aralık. Örn: `10-20` yazın:")
                return WAIT_TIME_SEC
        else:
            await update.message.reply_text("❌ Geçersiz format. Örn: `10-20` yazın:")
            return WAIT_TIME_SEC
    elif text.isdigit() and int(text) > 0:
        val = int(text)
        cfg["delay_sec_min"] = val
        cfg["delay_sec_max"] = val
    else:
        await update.message.reply_text("❌ Lütfen geçerli bir sayı veya aralık girin (Örn: `15` veya `10-20`):")
        return WAIT_TIME_SEC

    await update.message.reply_text(
        "⏳ **Zamanlama Ayarı (2/2)**\n\n"
        "Her tur tamamlandıktan sonra kaç **dakikada bir** mesaj gönderilsin?\n"
        "*(0-6000 arası bir sayı girin. Örn: `15`)*:"
    )
    return WAIT_TIME_MIN

async def get_time_min_input(update: Update, context: ContextTypes.DEFAULT_TYPE):
    chat_id = update.effective_chat.id
    text = update.message.text.strip()
    cfg = get_user_config(chat_id)

    if text.isdigit() and 0 <= int(text) <= 6000:
        cfg["delay_minutes"] = int(text)
        save_data()
        sec_str = f"{cfg['delay_sec_min']}-{cfg['delay_sec_max']}" if cfg['delay_sec_min'] != cfg['delay_sec_max'] else f"{cfg['delay_sec_min']}"
        await update.message.reply_text(
            "✅ **Zamanlama Ayarları Güncellendi!**\n\n"
            f"• **Mesaj Gönderim Aralığı:** {sec_str} Saniye\n"
            f"• **Tur Bekleme Süresi:** {cfg['delay_minutes']} Dakika",
            reply_markup=build_main_menu(chat_id),
            parse_mode="Markdown"
        )
        return ConversationHandler.END
    
    await update.message.reply_text("❌ Geçersiz sayı. 0-6000 arası sayı girin:")
    return WAIT_TIME_MIN

async def set_limit_input(update: Update, context: ContextTypes.DEFAULT_TYPE):
    chat_id = update.effective_chat.id
    text = update.message.text.strip()
    if text.isdigit() and int(text) > 0:
        get_user_config(chat_id)["daily_limit"] = int(text)
        save_data()
        await update.message.reply_text("✅ Günlük limit güncellendi!", reply_markup=build_main_menu(chat_id))
        return ConversationHandler.END
    await update.message.reply_text("❌ Geçersiz sayı. Pozitif sayı girin:")
    return WAIT_MAX_LIMIT

# --- OTOMASYON MOTORU ---

async def run_automation(context: ContextTypes.DEFAULT_TYPE, chat_id: int):
    cfg = get_user_config(chat_id)
    round_count = 1

    try:
        while cfg["status"] != "STOPPED":
            if not check_license(chat_id):
                await context.bot.send_message(chat_id=chat_id, text="❌ Lisans süreniz dolduğu için otomasyon durduruldu!")
                cfg["status"] = "STOPPED"
                break

            active_acc = cfg["active_account"]
            acc_data = cfg["accounts"].get(active_acc)

            if not acc_data:
                await context.bot.send_message(chat_id=chat_id, text="❌ Aktif hesap bulunamadı! Otomasyon durduruldu.")
                cfg["status"] = "STOPPED"
                break

            if not cfg["message_list"]:
                await context.bot.send_message(chat_id=chat_id, text="❌ Kayıtlı mesaj metni yok! Otomasyon durduruldu.")
                cfg["status"] = "STOPPED"
                break

            client = await init_telethon_client(chat_id, active_acc)
            if not client:
                await context.bot.send_message(chat_id=chat_id, text="❌ Hesabın oturumuna bağlanılamadı. Otomasyon durduruldu.")
                cfg["status"] = "STOPPED"
                break

            groups = acc_data.get("groups", [])

            await context.bot.send_message(
                chat_id=chat_id,
                text=f"🔄 **TUR {round_count} BAŞLADI** (Hesap: `{active_acc}` | Grup: {len(groups)})",
                parse_mode="Markdown"
            )

            for idx, group in enumerate(groups, start=1):
                while cfg["status"] == "PAUSED":
                    await asyncio.sleep(1)

                if cfg["status"] == "STOPPED":
                    break

                if cfg["sent_today"] >= cfg["daily_limit"]:
                    await context.bot.send_message(
                        chat_id=chat_id,
                        text="🛡️ **GÜNLÜK LİMİTE ULAŞILDI!** Otomasyon güvenlik nedeniyle durduruldu."
                    )
                    cfg["status"] = "STOPPED"
                    break

                chosen_msg = random.choice(cfg["message_list"])

                try:
                    await client.send_message(group.id, chosen_msg)
                    cfg["sent_today"] += 1
                    save_data()

                    await context.bot.send_message(
                        chat_id=chat_id,
                        text=f"✅ **[{idx}/{len(groups)}]** `{group.name}`",
                        parse_mode="Markdown"
                    )
                except Exception as e:
                    err = str(e).replace("\n", " ")[:30]
                    await context.bot.send_message(
                        chat_id=chat_id,
                        text=f"❌ **[{idx}/{len(groups)}]** `{group.name}`\n`Hata: {err}`",
                        parse_mode="Markdown"
                    )

                sleep_time = random.randint(cfg.get("delay_sec_min", 10), cfg.get("delay_sec_max", 20))
                for _ in range(sleep_time):
                    while cfg["status"] == "PAUSED":
                        await asyncio.sleep(1)
                    if cfg["status"] == "STOPPED":
                        break
                    await asyncio.sleep(1)

            if cfg["status"] == "STOPPED":
                break

            await context.bot.send_message(
                chat_id=chat_id,
                text=f"🎉 **TUR {round_count} TAMAMLANDI!**\n⏳ **{cfg['delay_minutes']} dakika** sonra yeni tur başlayacak...",
                parse_mode="Markdown"
            )

            round_count += 1
            if cfg["delay_minutes"] > 0:
                for _ in range(cfg["delay_minutes"] * 60):
                    while cfg["status"] == "PAUSED":
                        await asyncio.sleep(1)
                    if cfg["status"] == "STOPPED":
                        break
                    await asyncio.sleep(1)

    except asyncio.CancelledError:
        pass

async def cancel(update: Update, context: ContextTypes.DEFAULT_TYPE):
    chat_id = update.effective_chat.id
    await update.message.reply_text("❌ İşlem iptal edildi.", reply_markup=build_main_menu(chat_id))
    return ConversationHandler.END

def main():
    init_db()
    load_data()

    app = ApplicationBuilder().token(BOT_TOKEN).build()

    conv_handler = ConversationHandler(
        entry_points=[
            CallbackQueryHandler(trigger_add_account, pattern="^btn_add_account$"),
            CallbackQueryHandler(trigger_add_text, pattern="^btn_add_text$"),
            CallbackQueryHandler(trigger_timing, pattern="^btn_trigger_timing$"),
            CallbackQueryHandler(trigger_set_limit, pattern="^btn_set_limit$"),
            CallbackQueryHandler(trigger_gen_custom_slot, pattern="^trigger_gen_custom_slot$")
        ],
        states={
            WAIT_API_ID: [MessageHandler(filters.TEXT & ~filters.COMMAND, get_api_id)],
            WAIT_API_HASH: [MessageHandler(filters.TEXT & ~filters.COMMAND, get_api_hash)],
            WAIT_PHONE: [MessageHandler(filters.TEXT & ~filters.COMMAND, get_phone)],
            WAIT_CODE: [MessageHandler(filters.TEXT & ~filters.COMMAND, get_code)],
            WAIT_2FA: [MessageHandler(filters.TEXT & ~filters.COMMAND, get_2fa)],
            WAIT_TEXT: [MessageHandler(filters.TEXT & ~filters.COMMAND, set_text_input)],
            WAIT_TIME_SEC: [MessageHandler(filters.TEXT & ~filters.COMMAND, get_time_sec_input)],
            WAIT_TIME_MIN: [MessageHandler(filters.TEXT & ~filters.COMMAND, get_time_min_input)],
            WAIT_MAX_LIMIT: [MessageHandler(filters.TEXT & ~filters.COMMAND, set_limit_input)],
            WAIT_CUSTOM_ACCOUNT_COUNT: [MessageHandler(filters.TEXT & ~filters.COMMAND, get_custom_account_count)],
        },
        fallbacks=[CommandHandler("iptal", cancel)]
    )

    app.add_handler(CommandHandler("start", start))
    app.add_handler(CommandHandler("lisans", lisans_command))
    app.add_handler(CommandHandler("admin", admin_panel))
    app.add_handler(conv_handler)
    app.add_handler(CallbackQueryHandler(handle_callback))

    print("[✓] Felix Otomatik Mesaj Botu ve Lisans Sistemi Aktif!")
    app.run_polling()

if __name__ == "__main__":
    main()