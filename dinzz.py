#!/usr/bin/env python3
import asyncio
import html
import json
import os
import random
import re
import secrets
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from collections import deque
from datetime import datetime

import qrcode
from telethon import Button, TelegramClient, errors, events, functions

# ============================ KONFIGURASI ============================
API_ID = int(os.getenv("TG_API_ID", "25733125"))
API_HASH = os.getenv("TG_API_HASH", "41b36ecd4c7d426fbc940f9f0caae848")
BOT_USERNAME = os.getenv("TG_BOT", "LuneNftBot")   # bot RentBot yang dikerjakan (tanpa @)

# ---- PANEL KONTROL (bot Telegram milik Anda, token dari @BotFather) -----
CONTROL_BOT_TOKEN = os.getenv("9056791848:AAF8ZP2ewgzBMGb4MN19ajM4bwNEEykjnyw", "")        # kosong = mode lama (console)
OWNER_IDS = [1330183250]                                           # ID Telegram owner, mis. [123456789] (cek di @userinfobot). Kosong = pakai /claim
DATA_DIR = "data"                                        # folder data panel (role, akun, sesi)

# Batas jumlah akun per role. Role bisa ditambah di sini (mis. "vip": 10).
ROLE_LIMITS = {"owner": 100, "admin": 20, "premium": 5, "user": 0}
MAX_TOTAL_ACCOUNTS = 60                                  # batas total semua akun di server

# ---- MODE LAMA: DAFTAR AKUN ---------------------------------------------
# Jika ada file accounts.json di folder script, isinya dipakai menggantikan daftar ini.
ACCOUNTS = [
    {"session": "rentbot_session", "NOMER TELE": "", "PW TELE": ""},
]
if os.path.exists("accounts.json"):
    with open("accounts.json", encoding="utf-8") as _f:
        ACCOUNTS = json.load(_f)

LOGIN_METHOD = os.getenv("TG_LOGIN", "phone")   # mode lama: "phone" | "qr"
SHOW_QR_ASCII = False

# ---- JEDA KERJA / ISTIRAHAT ---------------------------------------------
WORK_MINUTES = 60
PAUSE_MINUTES = 10
START_STAGGER = (0, 0)           # (0, 0) = semua akun mulai bersamaan; (15, 45) = berjeda

# ---- TOMBOL & TEKS (regex, tidak peka huruf besar/kecil) -----------------
BTN_RENT = r"Арендовать юз"
BTN_BACK = r"В меню"
CHECK_PATTERN = r"Проверить|Check|Cek |Готово|Выполнил|Done|Я подписал"
CANCEL_PATTERN = r"Отмена|Cancel|Назад|Back|В меню|Menu|Меню"
EXTRA_CLICK_PATTERNS = []        # contoh: [r"Старт", r"Открыть"]

FAIL_PATTERN = r"не выполнен|not (yet )?(completed|done|fulfilled)|belum"
OK_PATTERN = r"выполнены|completed|success|berhasil|✅"

# verifikasi manusia -> TIDAK diotomatisasi, hanya dideteksi lalu menunggu manusia
HUMAN_PATTERN = (r"не робот|are you (a )?human|you(?:'re| are) (not a )?(robot|human)|"
                 r"captcha|капч|bukan robot|anda manusia|verifikasi.{0,20}manusia")
HUMAN_WAIT_MINUTES = 5

ACTIVE_PATTERN = r"уже есть активный|already (have|has) an? active|sudah (ada|punya).{0,20}aktif"
RECHECK_ACTIVE_MINUTES = 30

WEB_STAY = (6, 10)
WEB_UA = ("Mozilla/5.0 (Linux; Android 13; Pixel 7) AppleWebKit/537.36 "
          "(KHTML, like Gecko) Chrome/124.0 Mobile Safari/537.36")

RETRY_DELAY = (4, 8)
CYCLE_DELAY = (5, 12)
WAIT_TIMEOUT = 20
MAX_ATTEMPTS = 15                # maks percobaan cek tugas per siklus (0 = tanpa batas); lewat -> dilewati
CYCLE_TIMEOUT_MINUTES = 12       # pengaman anti-macet: siklus yang lebih lama dari ini di-reset otomatis

# Pesan tugas yang dihapus setelah tugas SELESAI (hanya ini; pesan lain tidak disentuh)
TASK_TEXT_PATTERN = r"Задания на подписку|Вот ваши задания|задания на подписку"
HOURS_PATTERN = r"сколько часов"                           # layar "На сколько часов?"
BACK_PATTERN = BTN_BACK + r"|Отмена|Отменить|Cancel"        # tombol untuk keluar/kembali ke menu

# Sewa otomatis di layar "На сколько часов?":  0 = tidak menyewa (hanya kembali ke menu)
#   angka (mis. 24) = kirim jumlah jam itu ;  "max" = pakai seluruh saldo ("максимум N").
_rh = os.getenv("TG_RENT_HOURS", "0").strip().lower()
RENT_HOURS = "max" if _rh == "max" else int(_rh or 0)
# =====================================================================

STOP_ALL = None      # asyncio.Event (dibuat di main)
CONTROL_MODE = False


def log(msg: str) -> None:
    print(msg, flush=True)


async def ask(prompt: str) -> str:
    log("\n>>> " + prompt)
    loop = asyncio.get_event_loop()
    return (await loop.run_in_executor(None, sys.stdin.readline)).strip()


def classify_url(url: str):
    m = re.match(r"https?://(?:t|telegram)\.me/(?:\+|joinchat/)([\w-]+)", url)
    if m:
        return ("invite", m.group(1))
    m = re.match(r"https?://(?:t|telegram)\.me/([A-Za-z0-9_]{4,})(?:/\d+)?(?:\?(.*))?$", url)
    if m:
        name, query = m.group(1), urllib.parse.parse_qs(m.group(2) or "")
        if name.lower().endswith("bot"):
            if "startapp" in query:
                return ("miniapp", name)
            return ("bot", name, (query.get("start") or [""])[0])
        return ("channel", name)
    if url.lower().startswith(("http://", "https://")):
        return ("web", url)
    return ("other", url)


# ============================== AKUN (WORKER) ==============================
class Account:
    def __init__(self, cfg: dict):
        self.name = cfg["session"]
        self.phone = cfg.get("phone", "")
        self.password = cfg.get("password", "")
        self.owner_id = cfg.get("owner_id", 0)         # 0 = akun mode lama / milik server
        self.legacy = cfg.get("legacy", False)
        self.disabled = cfg.get("disabled", False)     # dimatikan (mis. batas role)
        self.created = cfg.get("created", time.time())
        path = self.name if self.legacy else os.path.join(DATA_DIR, "sessions", self.name)
        os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
        self.session_path = path
        self.client = TelegramClient(path, API_ID, API_HASH)
        self.stop = asyncio.Event()
        self.task = None
        self.state = "berhenti"
        self.cycles = 0
        self.logs = deque(maxlen=10)
        self.notify_cb = None
        self._notified = set()
        self._handler_registered = False
        self.skip_first_until = 0.0
        self.skip_gift_until = 0.0
        self.handled_active = set()
        self.cycle_start_id = 0

    # ------------------------- util -------------------------
    def log(self, msg: str) -> None:
        line = f"[{self.name}] {msg}"
        self.logs.append(f"{datetime.now():%H:%M:%S} {msg}")
        log(line)

    async def notify(self, key: str, text: str) -> None:
        """Kabari pemilik akun lewat bot (sekali per jenis kejadian)."""
        if self.notify_cb and key not in self._notified:
            self._notified.add(key)
            try:
                await self.notify_cb(self, text)
            except Exception:  # noqa: BLE001
                pass

    def stopped(self) -> bool:
        return self.stop.is_set() or STOP_ALL.is_set()

    def is_running(self) -> bool:
        return self.task is not None and not self.task.done()

    async def nap(self, seconds: float) -> None:
        end = time.monotonic() + seconds
        while time.monotonic() < end and not self.stopped():
            await asyncio.sleep(min(1.0, max(0.0, end - time.monotonic())))

    async def nap_rand(self, rng) -> None:
        await self.nap(random.uniform(*rng))

    # ------------------------- login (mode lama / console) -------------------------
    async def login(self) -> None:
        await self.client.connect()
        if await self.client.is_user_authorized():
            me = await self.client.get_me()
            self.log(f"Sesi tersimpan dipakai: {me.first_name} (@{me.username})")
            return
        self.log("Belum login -> mulai login.")
        if LOGIN_METHOD == "phone":
            await self._login_phone()
        else:
            await self._login_qr()
        me = await self.client.get_me()
        self.log(f"Login berhasil sebagai: {me.first_name} (@{me.username})")

    async def _login_phone(self) -> None:
        phone = self.phone or await ask(f"[{self.name}] Nomor telepon (format +62..., lalu Enter):")
        sent = await self.client.send_code_request(phone)
        self.log("Kode dikirim. Cek chat 'Telegram' (pengirim resmi) di aplikasi Telegram akun ini.")
        while True:
            code = (await ask(f"[{self.name}] Masukkan kode (ketik di console lalu Enter):"))
            code = code.replace(" ", "").replace("-", "")
            try:
                await self.client.sign_in(phone=phone, code=code, phone_code_hash=sent.phone_code_hash)
                return
            except errors.SessionPasswordNeededError:
                pw = self.password or await ask(f"[{self.name}] Password verifikasi 2 langkah:")
                await self.client.sign_in(password=pw)
                return
            except errors.PhoneCodeInvalidError:
                self.log("Kode salah, coba lagi.")
            except errors.PhoneCodeExpiredError:
                self.log("Kode kedaluwarsa, minta kode baru...")
                sent = await self.client.send_code_request(phone)

    async def _login_qr(self) -> None:
        qr = await self.client.qr_login()
        while True:
            log("\n" + "=" * 40)
            self.log("LINK LOGIN (berlaku ~30 detik; kirim ke Saved Messages lalu tap):\n")
            log(qr.url)
            log("=" * 40)
            if SHOW_QR_ASCII:
                q = qrcode.QRCode(border=1)
                q.add_data(qr.url)
                q.make()
                q.print_ascii(invert=True)
            try:
                await qr.wait(timeout=30)
                return
            except asyncio.TimeoutError:
                await qr.recreate()
            except errors.SessionPasswordNeededError:
                pw = self.password or await ask(f"[{self.name}] Password verifikasi 2 langkah:")
                await self.client.sign_in(password=pw)
                return

    # ------------------------- helper chat -------------------------
    @staticmethod
    def buttons_of(msg):
        out = []
        for row in (msg.buttons or []):
            out.extend(row)
        return out

    @staticmethod
    def button_url(b):
        return getattr(b, "url", None) or getattr(getattr(b, "button", None), "url", None)

    def has_button(self, msg, pattern: str) -> bool:
        rx = re.compile(pattern, re.I)
        return any(rx.search(b.text or "") for b in self.buttons_of(msg))

    def is_main_menu(self, m) -> bool:
        btns = self.buttons_of(m)
        return bool(btns) and re.search(BTN_RENT, btns[0].text or "", re.I) is not None

    def is_human_check(self, m) -> bool:
        if m.out:
            return False
        txt = (m.raw_text or "") + " " + " ".join((b.text or "") for b in self.buttons_of(m))
        return re.search(HUMAN_PATTERN, txt, re.I) is not None

    def is_check_msg(self, m) -> bool:
        return (not m.out and not self.is_main_menu(m) and not self.is_human_check(m)
                and self.has_button(m, CHECK_PATTERN))

    def is_task_msg(self, m) -> bool:
        if m.out or self.is_main_menu(m):
            return False
        if self.is_check_msg(m) or self.is_human_check(m):
            return True
        return any(self.button_url(b) for b in self.buttons_of(m))

    async def recent(self, n: int = 12):
        return await self.client.get_messages(BOT_USERNAME, limit=n)

    async def wait_for(self, predicate, timeout: float = WAIT_TIMEOUT):
        end = time.monotonic() + timeout
        while time.monotonic() < end and not self.stopped():
            for m in await self.recent():
                if predicate(m):
                    return m
            await asyncio.sleep(1.2)
        return None

    async def click(self, msg, pattern: str) -> str:
        rx = re.compile(r".*(?:" + pattern + ")", re.I)
        try:
            ans = await msg.click(text=rx.match)
            return (getattr(ans, "message", None) or "") if ans else ""
        except (errors.BotResponseTimeoutError, errors.MessageIdInvalidError):
            return ""

    async def click_idx(self, msg, idx: int) -> None:
        """Tekan tombol ke-idx; tahan error 'bot tidak menjawab' agar tidak menggagalkan siklus."""
        try:
            await msg.click(idx)
        except (errors.BotResponseTimeoutError, errors.MessageIdInvalidError):
            pass

    # ------------------------- verifikasi manusia (manual) -------------------------
    async def wait_human_check(self) -> bool:
        hit = next((m for m in await self.recent(6) if self.is_human_check(m)), None)
        if not hit:
            return True
        self.log("⚠ Diminta VERIFIKASI MANUSIA (captcha / 'bukan robot'). Tidak diotomatisasi.")
        self.log(f"   Selesaikan sendiri di Telegram akun ini. Menunggu maks {HUMAN_WAIT_MINUTES} menit...")
        await self.notify("human", f"⚠ Akun <code>{html.escape(self.name)}</code> diminta verifikasi manusia "
                                   f"(captcha). Selesaikan sendiri di aplikasi Telegram akun itu.")
        end = time.monotonic() + HUMAN_WAIT_MINUTES * 60
        while time.monotonic() < end and not self.stopped():
            await self.nap(8)
            if not any(self.is_human_check(m) for m in await self.recent(6)):
                self.log("   Verifikasi manusia sudah selesai, lanjut.")
                self._notified.discard("human")
                return True
        self.log("   Waktu menunggu habis -> siklus ini dilewati.")
        self._notified.discard("human")
        return False

    # ------------------------- aksi tugas -------------------------
    async def join_target(self, kind: str, data: str, url: str) -> None:
        c = self.client
        try:
            if kind == "invite":
                await c(functions.messages.ImportChatInviteRequest(data))
                self.log(f"   ✔ join (invite) {url}")
            else:
                ent = await c.get_input_entity(data)
                await c(functions.channels.JoinChannelRequest(ent))
                self.log(f"   ✔ join @{data}")
        except errors.UserAlreadyParticipantError:
            self.log("   = sudah tergabung")
        except errors.InviteRequestSentError:
            self.log(f"   ! permintaan join dikirim (butuh persetujuan admin): {url}")
        except errors.FloodWaitError as e:
            self.log(f"   ! FloodWait {e.seconds}s, menunggu...")
            await self.nap(e.seconds + 1)
        except Exception as e:  # noqa: BLE001
            self.log(f"   ! gagal join {url}: {type(e).__name__}: {e}")

    async def start_bot(self, name: str, param: str) -> None:
        text = f"/start {param}".strip()
        try:
            await self.client.send_message(name, text)
            self.log(f"   ✔ start bot @{name} ({text})")
        except errors.FloodWaitError as e:
            self.log(f"   ! FloodWait {e.seconds}s, menunggu...")
            await self.nap(e.seconds + 1)
        except Exception as e:  # noqa: BLE001
            self.log(f"   ! gagal start @{name}: {type(e).__name__}: {e}")

    async def visit_web(self, url: str) -> None:
        def _get():
            req = urllib.request.Request(url, headers={"User-Agent": WEB_UA, "Accept-Language": "en,ru;q=0.8"})
            try:
                with urllib.request.urlopen(req, timeout=25) as r:
                    return r.status, r.read(120000).decode("utf-8", "ignore")
            except urllib.error.HTTPError as e:
                return e.code, e.read(60000).decode("utf-8", "ignore")

        loop = asyncio.get_event_loop()
        try:
            status, body = await loop.run_in_executor(None, _get)
        except Exception as e:  # noqa: BLE001
            self.log(f"   ! gagal buka web {url}: {type(e).__name__}: {e}")
            return
        if status in (403, 429, 503) or re.search(HUMAN_PATTERN + r"|just a moment|cf-challenge", body, re.I):
            self.log(f"   ⚠ web {url} meminta verifikasi manusia (HTTP {status}) -> tidak diotomatisasi.")
            return
        self.log(f"   ✔ web dibuka (HTTP {status}): {url}")
        await self.nap_rand(WEB_STAY)

    async def do_task_actions(self, done: set) -> None:
        msgs = [m for m in await self.recent(15) if self.is_task_msg(m)]
        for m in msgs:
            for b in self.buttons_of(m):
                if self.stopped():
                    return
                url = self.button_url(b)
                if url:
                    if url in done:
                        continue
                    done.add(url)
                    kind = classify_url(url)
                    if kind[0] in ("invite", "channel"):
                        await self.join_target(kind[0], kind[1], url)
                        await self.nap(random.uniform(1.5, 3.5))
                    elif kind[0] == "bot":
                        await self.start_bot(kind[1], kind[2])
                        await self.nap(random.uniform(2, 4))
                    elif kind[0] == "web":
                        await self.visit_web(url)
                    else:
                        self.log(f"   - lewati (tidak didukung): {url}")
                    continue
                txt = b.text or ""
                key = (m.id, txt)
                if (key not in done and EXTRA_CLICK_PATTERNS
                        and not re.search(CANCEL_PATTERN, txt, re.I)
                        and any(re.search(p, txt, re.I) for p in EXTRA_CLICK_PATTERNS)):
                    done.add(key)
                    self.log(f"   ▶ tekan tombol: {txt}")
                    try:
                        await m.click(text=txt)
                    except Exception as e:  # noqa: BLE001
                        self.log(f"   ! gagal tekan '{txt}': {type(e).__name__}")
                    await self.nap(random.uniform(2, 4))

    # ------------------------- alur tugas -------------------------
    async def solve_tasks(self) -> bool:
        attempt = 0
        done: set = set()
        while not self.stopped():
            attempt += 1
            if MAX_ATTEMPTS and attempt > MAX_ATTEMPTS:
                self.log("Batas percobaan tercapai.")
                return False
            if not await self.wait_human_check():
                return False
            self.log(f"[Tugas] Percobaan #{attempt}: kerjakan semua tugas yang terlihat...")
            await self.do_task_actions(done)
            await self.nap(2)

            check_msg = await self.wait_for(self.is_check_msg, 8)
            if not check_msg:
                if any(self.is_human_check(m) for m in await self.recent(6)):
                    continue
                self.log("[Tugas] Tombol cek sudah tidak ada -> dianggap selesai ✅")
                return True

            alert = (await self.click(check_msg, CHECK_PATTERN)).lower()
            await self.nap(2)

            if re.search(FAIL_PATTERN, alert, re.I):
                self.log("[Tugas] ❌ Belum selesai -> ulangi")
                if attempt % 3 == 0:
                    done.clear()
                await self.nap_rand(RETRY_DELAY)
                continue

            still = any(self.is_check_msg(m) for m in await self.recent())
            if re.search(OK_PATTERN, alert, re.I) or not still:
                self.log("[Tugas] ✅ Tugas selesai")
                return True
            self.log("[Tugas] Belum ada konfirmasi hijau -> ulangi")
            await self.nap_rand(RETRY_DELAY)
        return False

    async def back_to_menu(self) -> None:
        for m in await self.recent():
            if not m.out and not self.is_main_menu(m) and self.has_button(m, BACK_PATTERN):
                await self.click(m, BACK_PATTERN)
                if await self.wait_for(self.is_main_menu, 6):
                    return
                break
        if not await self.wait_for(self.is_main_menu, 2):
            await self.ensure_menu()

    async def ensure_menu(self):
        menu = await self.wait_for(self.is_main_menu, 3)
        if menu:
            return menu
        await self.client.send_message(BOT_USERNAME, "/start")
        got = await self.wait_for(lambda m: self.is_main_menu(m) or self.has_button(m, BACK_PATTERN), 10)
        if got and not self.is_main_menu(got):
            await self.click(got, BACK_PATTERN)
            got = await self.wait_for(self.is_main_menu, 8)
        return got

    async def maybe_rent(self, fresh=None) -> None:
        """Layar 'Сколько юзов' / 'На сколько часов?' (muncul setelah tugas selesai)."""
        fr = fresh or (lambda m: True)
        msg = await self.wait_for(
            lambda m: fr(m) and not m.out and ("Сколько юзов" in (m.raw_text or "")
                                               or re.search(HOURS_PATTERN, m.raw_text or "", re.I)), 6)
        if not msg:
            return
        if RENT_HOURS == 0:
            self.log("[Rent] Layar sewa muncul. RENT_HOURS=0 -> tidak menyewa, kembali ke menu.")
            return
        if "Сколько юзов" in (msg.raw_text or ""):
            await self.click_idx(msg, 0)
            msg = await self.wait_for(lambda m: fr(m) and re.search(HOURS_PATTERN, m.raw_text or "", re.I), 8)
            if not msg:
                return
        if RENT_HOURS == "max":
            mx = re.search(r"максимум\s*(\d+)", msg.raw_text or "", re.I)
            if not mx:
                self.log("[Rent] Tidak menemukan angka 'максимум' -> lewati.")
                return
            hours = int(mx.group(1))
        else:
            hours = int(RENT_HOURS)
        await self.client.send_message(BOT_USERNAME, str(hours))
        self.log(f"[Rent] Mengirim jumlah jam: {hours}")
        await self.nap(2)

    async def cleanup_tasks(self) -> None:
        """Setelah tugas SELESAI: hapus HANYA pesan tugas (teks 'Задания на подписку' /
        'Вот ваши задания...'). Menu, layar jam, pesan Anda, dan chat lain tidak disentuh."""
        try:
            msgs = await self.client.get_messages(BOT_USERNAME, limit=80)
            ids = [m.id for m in msgs
                   if not m.out and not self.is_main_menu(m) and not self.is_human_check(m)
                   and re.search(TASK_TEXT_PATTERN, m.raw_text or "", re.I)]
            if ids:
                await self.client.delete_messages(BOT_USERNAME, ids, revoke=True)
            self.log(f"[Bersih] {len(ids)} pesan tugas yang sudah selesai dihapus.")
        except errors.FloodWaitError as e:
            self.log(f"[Bersih] FloodWait {e.seconds}s, lewati pembersihan.")
        except Exception as e:  # noqa: BLE001
            self.log(f"[Bersih] gagal hapus pesan: {type(e).__name__}: {e}")

    def _active_key(self, m):
        return (m.id, getattr(m, "edit_date", None))

    def is_active_msg(self, m) -> bool:
        return (not m.out and re.search(ACTIVE_PATTERN, m.raw_text or "", re.I) is not None
                and self._active_key(m) not in self.handled_active)

    async def run_option(self, idx: int, label: str) -> str:
        menu = await self.ensure_menu()
        if not menu:
            self.log("Menu tidak muncul.")
            return "nomenu"

        # Penanda "pesan baru": hanya pesan yang muncul/berubah SETELAH klik yang dihitung
        # (agar pesan tugas lama yang masih menempel tidak dikira tugas baru).
        last = await self.recent(1)
        before_id = last[0].id if last else 0
        snap = {m.id: getattr(m, "edit_date", None) for m in await self.recent(15)}

        def fresh(m) -> bool:
            if m.id > before_id:
                return True
            return m.id in snap and snap[m.id] != getattr(m, "edit_date", None)

        self.log(f"[Menu] Pencet tombol #{idx + 1} ({label})")
        await self.click_idx(menu, idx)
        got = await self.wait_for(
            lambda m: fresh(m) and (self.is_active_msg(m) or self.is_task_msg(m)
                                    or "Сколько юзов" in (m.raw_text or "")
                                    or re.search(HOURS_PATTERN, m.raw_text or "", re.I))
        )
        if got and self.is_active_msg(got):
            self.handled_active.add(self._active_key(got))
            return "active"
        if got and self.is_task_msg(got):
            if await self.solve_tasks():
                await self.cleanup_tasks()          # tugas selesai -> hapus pesan tugasnya saja
            else:
                self.log("Tugas belum selesai -> pesan tugas dibiarkan.")
        await self.maybe_rent(fresh)
        return "ok"

    async def one_cycle(self, n: int) -> None:
        self.log(f"===== Siklus #{n} =====")
        now = time.monotonic()
        options = []
        if now >= self.skip_first_until:
            options.append((0, "💎 Арендовать юз"))
        if now >= self.skip_gift_until:
            options.append((1, "🎁 Арендовать подарок"))
        if not options:
            self.log("💎 dan 🎁 sama-sama sudah aktif -> menunggu...")
            await self.nap(60)
            return

        for idx, label in options:
            status = await self.run_option(idx, label)
            if status == "active":
                until = time.monotonic() + RECHECK_ACTIVE_MINUTES * 60
                if idx == 0:
                    self.skip_first_until = until
                else:
                    self.skip_gift_until = until
                self.log(f"⚠ {label} sudah aktif -> lewati {RECHECK_ACTIVE_MINUTES} menit, tombol berikutnya.")
                await self.back_to_menu()
                continue
            break

        await self.back_to_menu()

    # ------------------------- loop utama akun -------------------------
    def register_stop_handler(self) -> None:
        if self._handler_registered:
            return
        self._handler_registered = True

        @self.client.on(events.NewMessage(outgoing=True, chats="me", pattern=r"(?i)^[./]?(stop|stopall)$"))
        async def _stop(ev):
            if "all" in ev.raw_text.lower():
                if CONTROL_MODE:
                    self.log("'stopall' diabaikan di mode panel (pakai bot kontrol).")
                    return
                self.log("Perintah STOPALL diterima -> semua akun berhenti.")
                STOP_ALL.set()
            else:
                self.log("Perintah STOP diterima -> akun ini berhenti.")
                self.stop.set()

    async def recover(self) -> None:
        """Setelah siklus macet: kembali ke menu supaya siklus berikutnya bersih."""
        try:
            await asyncio.wait_for(self.ensure_menu(), 60)
        except Exception as e:  # noqa: BLE001
            self.log(f"Reset gagal: {type(e).__name__}")

    async def start(self, delay: float = 0.0) -> None:
        if self.is_running():
            return
        self.stop.clear()
        self.task = asyncio.create_task(self.run(delay))

    async def halt(self) -> None:
        self.stop.set()
        if self.task and not self.task.done():
            try:
                await asyncio.wait_for(asyncio.shield(self.task), 40)
            except Exception:  # noqa: BLE001
                self.task.cancel()
        self.state = "berhenti"

    async def run(self, start_delay: float = 0.0) -> None:
        self.state = "mulai"
        try:
            if not self.client.is_connected():
                await self.client.connect()
            if not await self.client.is_user_authorized():
                self.state = "logout"
                self.log("Sesi tidak valid / sudah logout. Tambahkan akun ulang.")
                await self.notify("logout", f"⚠ Akun <code>{html.escape(self.name)}</code> sudah logout / "
                                            f"sesi tidak valid. Tambahkan ulang lewat /addakun.")
                return
            self.register_stop_handler()
            if start_delay:
                self.log(f"Mulai dalam {int(start_delay)} detik...")
                await self.nap(start_delay)
            n = 0
            work_started = time.monotonic()
            self.log(f"Berjalan. Kerja {WORK_MINUTES} menit, istirahat {PAUSE_MINUTES} menit, berulang.")
            while not self.stopped():
                n += 1
                self.cycles += 1
                self.state = "jalan"
                try:
                    await asyncio.wait_for(self.one_cycle(n), CYCLE_TIMEOUT_MINUTES * 60)
                except asyncio.TimeoutError:
                    self.log(f"⚠ Siklus #{n} macet > {CYCLE_TIMEOUT_MINUTES} menit -> reset & lanjut.")
                    await self.recover()
                except errors.FloodWaitError as e:
                    self.log(f"FloodWait {e.seconds}s, menunggu...")
                    if e.seconds > 300:
                        await self.notify(f"flood{e.seconds // 600}",
                                          f"⏳ Akun <code>{html.escape(self.name)}</code> kena FloodWait "
                                          f"{e.seconds} detik. Menunggu otomatis.")
                    self.state = "flood"
                    await self.nap(e.seconds + 1)
                except (errors.AuthKeyUnregisteredError, errors.SessionRevokedError,
                        errors.UserDeactivatedError, errors.UserDeactivatedBanError):
                    self.state = "logout"
                    self.log("Sesi dicabut / akun dinonaktifkan Telegram.")
                    await self.notify("logout", f"⛔ Akun <code>{html.escape(self.name)}</code>: sesi dicabut atau "
                                                f"akun dinonaktifkan Telegram.")
                    return
                except Exception as e:  # noqa: BLE001
                    self.log(f"Error siklus #{n}: {type(e).__name__}: {e}")
                await self.nap_rand(CYCLE_DELAY)

                if time.monotonic() - work_started >= WORK_MINUTES * 60 and not self.stopped():
                    self.log(f"⏸ Sudah {WORK_MINUTES} menit kerja -> istirahat {PAUSE_MINUTES} menit.")
                    self.state = "istirahat"
                    await self.nap(PAUSE_MINUTES * 60)
                    if not self.stopped():
                        self.log("▶ Istirahat selesai, lanjut kerja.")
                    work_started = time.monotonic()
        finally:
            if self.state != "logout":
                self.state = "berhenti"
            self.log("Dihentikan.")
            try:
                await self.client.disconnect()
            except Exception:  # noqa: BLE001
                pass


# ============================== PANEL (BOT KONTROL) ==============================
def _atomic_write(path: str, data) -> None:
    os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=1)
    os.replace(tmp, path)


def _load(path: str, default):
    try:
        with open(path, encoding="utf-8") as f:
            return json.load(f)
    except Exception:  # noqa: BLE001
        return default


STATE_ICON = {"jalan": "🟢 jalan", "istirahat": "😴 istirahat", "flood": "⏳ flood", "mulai": "🔄 mulai",
              "berhenti": "⏹ berhenti", "logout": "⛔ logout"}


def fmt_ts(ts) -> str:
    return datetime.fromtimestamp(ts).strftime("%d-%m-%Y %H:%M") if ts else "selamanya"


class Panel:
    def __init__(self):
        self.users_path = os.path.join(DATA_DIR, "users.json")
        self.accs_path = os.path.join(DATA_DIR, "accounts_db.json")
        self.users = _load(self.users_path, {})          # {"uid": {"role","until","banned","name"}}
        self.accounts = {}                               # {session: Account}
        self.pending = {}                                # {uid: dict login state}
        self.claim_code = None
        self.bot = None

    # ------------------------- role & izin -------------------------
    def save_users(self):
        _atomic_write(self.users_path, self.users)

    def save_accounts(self):
        rows = [{"session": a.name, "phone": a.phone, "owner_id": a.owner_id, "disabled": a.disabled,
                 "created": a.created} for a in self.accounts.values() if not a.legacy]
        _atomic_write(self.accs_path, rows)

    def role_of(self, uid: int) -> str:
        if uid in OWNER_IDS:
            return "owner"
        u = self.users.get(str(uid))
        if not u:
            return "user"
        if u.get("banned"):
            return "banned"
        role = u.get("role", "user")
        if u.get("until") and u["until"] < time.time():      # role berbatas waktu habis
            u["role"], u["until"] = "user", None
            self.save_users()
            role = "user"
        return role if role in ROLE_LIMITS else "user"

    def limit_of(self, uid: int) -> int:
        return ROLE_LIMITS.get(self.role_of(uid), 0)

    def is_admin(self, uid: int) -> bool:
        return self.role_of(uid) in ("owner", "admin")

    def is_owner(self, uid: int) -> bool:
        return self.role_of(uid) == "owner"

    def accounts_of(self, uid: int):
        return sorted((a for a in self.accounts.values() if a.owner_id == uid and not a.legacy),
                      key=lambda a: a.created)

    def can_control(self, uid: int, acc: Account) -> bool:
        return self.is_admin(uid) or (acc.owner_id == uid and not acc.legacy)

    def set_user(self, uid: int, **kw):
        u = self.users.setdefault(str(uid), {"role": "user", "until": None, "banned": False, "name": ""})
        u.update(kw)
        self.save_users()

    # ------------------------- boot -------------------------
    async def boot(self):
        os.makedirs(os.path.join(DATA_DIR, "sessions"), exist_ok=True)
        if not OWNER_IDS and not any(u.get("role") == "owner" for u in self.users.values()):
            self.claim_code = secrets.token_hex(4)
            log(f"\n[PANEL] Belum ada owner. Kirim ke bot:  /claim {self.claim_code}\n")

        # akun mode lama (sesi sudah ada di folder script) -> milik server (owner_id 0)
        cfgs = [dict(c, legacy=True, owner_id=0) for c in ACCOUNTS
                if os.path.exists(c["session"] + ".session")]
        cfgs += _load(self.accs_path, [])
        for cfg in cfgs:
            try:
                acc = Account(cfg)
            except Exception as e:  # noqa: BLE001
                log(f"[PANEL] gagal memuat akun {cfg.get('session')}: {e}")
                continue
            acc.notify_cb = self.notify_owner
            self.accounts[acc.name] = acc

        self.bot = TelegramClient(os.path.join(DATA_DIR, "control_bot"), API_ID, API_HASH)
        self.bot.parse_mode = "html"
        await self.bot.start(bot_token=CONTROL_BOT_TOKEN)
        me = await self.bot.get_me()
        log(f"[PANEL] Bot kontrol aktif: @{me.username}")
        self.setup_handlers()

        for uid in {a.owner_id for a in self.accounts.values() if a.owner_id}:
            await self.enforce_limits_async(uid)
        t = 0.0
        for acc in self.accounts.values():
            if not acc.disabled:
                await acc.start(t)
                t += random.uniform(*START_STAGGER)
        asyncio.create_task(self.housekeeping())

    async def notify_owner(self, acc: Account, text: str):
        targets = [acc.owner_id] if acc.owner_id else list(OWNER_IDS)
        for uid in targets:
            try:
                await self.bot.send_message(uid, text)
            except Exception:  # noqa: BLE001
                pass

    async def housekeeping(self):
        """Tiap 5 menit: cek role kedaluwarsa & terapkan batas akun."""
        while not STOP_ALL.is_set():
            await asyncio.sleep(300)
            for uid in {a.owner_id for a in self.accounts.values() if a.owner_id}:
                self.role_of(uid)
                await self.enforce_limits_async(uid)

    def enforce_limits(self, uid: int):
        asyncio.create_task(self.enforce_limits_async(uid))

    async def enforce_limits_async(self, uid: int):
        """Matikan akun yang melebihi batas role (atau semua jika banned)."""
        if not uid:
            return
        allowed = 0 if self.role_of(uid) == "banned" else self.limit_of(uid)
        for i, acc in enumerate(self.accounts_of(uid)):
            over = i >= allowed
            if over and not acc.disabled:
                acc.disabled = True
                await acc.halt()
                await self.notify_owner(acc, f"⏹ Akun <code>{html.escape(acc.name)}</code> dimatikan "
                                             f"(melebihi batas role Anda).")
            elif not over and acc.disabled:
                acc.disabled = False
        self.save_accounts()

    # ------------------------- UI -------------------------
    def main_buttons(self, uid: int):
        rows = [[Button.inline("➕ Tambah Akun", b"add"), Button.inline("📋 Akun Saya", b"list")],
                [Button.inline("▶ Start Semua", b"startall"), Button.inline("⏹ Stop Semua", b"stopall")],
                [Button.inline("📊 Status", b"status"), Button.inline("👤 Profil", b"me")]]
        if self.is_admin(uid):
            rows.append([Button.inline("👑 Panel Admin", b"admin")])
        return rows

    def profile_text(self, uid: int) -> str:
        role = self.role_of(uid)
        u = self.users.get(str(uid), {})
        used = len(self.accounts_of(uid))
        until = f"\nBerlaku sampai: <b>{fmt_ts(u.get('until'))}</b>" if u.get("until") else ""
        return (f"👤 ID: <code>{uid}</code>\nRole: <b>{role}</b>{until}\n"
                f"Akun: <b>{used}/{self.limit_of(uid)}</b>")

    def acc_line(self, a: Account) -> str:
        st = "⛔ dimatikan (batas role)" if a.disabled else STATE_ICON.get(a.state, a.state)
        return f"• <code>{html.escape(a.name)}</code> {html.escape(a.phone or '')} — {st} — siklus {a.cycles}"

    def acc_buttons(self, accs):
        rows = []
        for a in accs[:10]:
            toggle = (Button.inline("⏹ Stop", f"tg:{a.name}".encode()) if a.is_running()
                      else Button.inline("▶ Start", f"tg:{a.name}".encode()))
            rows.append([toggle, Button.inline("📜 Log", f"lg:{a.name}".encode()),
                         Button.inline("🗑 Hapus", f"rm:{a.name}".encode())])
        rows.append([Button.inline("⬅ Menu", b"menu")])
        return rows

    HELP = ("<b>Perintah</b>\n"
            "/start /menu — menu utama\n/addakun — tambah akun\n/akun — akun saya\n/status — status\n"
            "/me — profil &amp; role\n/batal — batalkan proses tambah akun\n"
            "\n<b>Admin/Owner</b>\n"
            "/role <code>id role [hari]</code> — set role (mis. <code>/role 123 premium 30</code>)\n"
            "/unrole <code>id</code> — kembalikan jadi user\n/ban <code>id</code> · /unban <code>id</code>\n"
            "/users — daftar pengguna\n/akunsemua — semua akun\n"
            "/ctl <code>start|stop|hapus nama_sesi</code> — kontrol akun siapa pun\n"
            "/stopsemua · /startsemua — semua akun (owner)\n"
            f"\nRole tersedia: <code>{', '.join(ROLE_LIMITS)}</code>")

    CONSENT = ("➕ <b>Tambah akun</b>\n\n"
               "⚠ Bot ini akan memegang <b>sesi login</b> akun Telegram yang Anda tambahkan. "
               "Hanya tambahkan akun milik Anda sendiri. Anda bisa menghapus akun kapan saja "
               "(🗑 Hapus) dan sesinya akan di-logout. Kode &amp; password tidak disimpan.\n\n"
               "Kirim <b>nomor telepon</b> akun (format internasional), mis. <code>+6281234567890</code>\n"
               "Batalkan: /batal")

    # ------------------------- handlers -------------------------
    def setup_handlers(self):
        bot = self.bot

        @bot.on(events.NewMessage(incoming=True))
        async def _msg(ev):
            if not ev.is_private:
                return
            try:
                await self.on_message(ev)
            except Exception as e:  # noqa: BLE001
                log(f"[PANEL] error on_message: {type(e).__name__}: {e}")
                try:
                    await ev.respond(f"⚠ Terjadi error: <code>{html.escape(type(e).__name__)}</code>")
                except Exception:  # noqa: BLE001
                    pass

        @bot.on(events.CallbackQuery())
        async def _cb(ev):
            try:
                await self.on_callback(ev)
            except Exception as e:  # noqa: BLE001
                log(f"[PANEL] error on_callback: {type(e).__name__}: {e}")
                try:
                    await ev.answer("Terjadi error", alert=True)
                except Exception:  # noqa: BLE001
                    pass

    async def send_menu(self, ev, edit=False):
        uid = ev.sender_id
        text = "🤖 <b>Panel RentBot Userbot</b>\n\n" + self.profile_text(uid)
        if edit:
            await ev.edit(text, buttons=self.main_buttons(uid))
        else:
            await ev.respond(text, buttons=self.main_buttons(uid))

    async def on_message(self, ev):
        uid = ev.sender_id
        text = (ev.raw_text or "").strip()
        sender = await ev.get_sender()
        name = " ".join(filter(None, [getattr(sender, "first_name", ""), getattr(sender, "last_name", "")]))
        if str(uid) not in self.users or (name and self.users[str(uid)].get("name") != name):
            self.set_user(uid, name=name)

        cmd, _, arg = text.partition(" ")
        cmd = cmd.split("@")[0].lower()
        arg = arg.strip()

        # klaim owner pertama
        if cmd == "/claim":
            if self.claim_code and arg == self.claim_code:
                self.set_user(uid, role="owner", until=None, banned=False, name=name)
                self.claim_code = None
                await ev.respond("👑 Anda sekarang <b>owner</b>.")
                return await self.send_menu(ev)
            return await ev.respond("Kode klaim salah / sudah dipakai.")

        role = self.role_of(uid)
        if role == "banned":
            return await ev.respond("⛔ Anda diblokir dari bot ini.")

        # input proses tambah akun
        if uid in self.pending and not text.startswith("/"):
            return await self.handle_pending(ev, uid, text)

        if cmd in ("/start", "/menu"):
            return await self.send_menu(ev)
        if cmd == "/help":
            return await ev.respond(self.HELP)
        if cmd == "/me":
            return await ev.respond(self.profile_text(uid))
        if cmd == "/batal":
            await self.cancel_pending(uid)
            return await ev.respond("Dibatalkan.")
        if cmd == "/addakun":
            return await self.begin_add(ev, uid)
        if cmd == "/akun":
            return await self.show_accounts(ev, uid)
        if cmd == "/status":
            return await ev.respond(self.status_text(uid))

        # ---- admin / owner ----
        if cmd in ("/role", "/unrole", "/ban", "/unban", "/users", "/akunsemua", "/ctl",
                   "/stopsemua", "/startsemua"):
            if not self.is_admin(uid):
                return await ev.respond("⛔ Hanya admin/owner.")
            return await self.admin_command(ev, uid, cmd, arg)

        if not text.startswith("/"):
            return await self.send_menu(ev)
        await ev.respond("Perintah tidak dikenal. /help")

    # ------------------------- tambah akun (login lewat bot) -------------------------
    async def begin_add(self, ev, uid: int, edit_cb=None):
        send = edit_cb or ev.respond
        if len(self.accounts) >= MAX_TOTAL_ACCOUNTS:
            return await send("⚠ Kapasitas server penuh.")
        limit = self.limit_of(uid)
        if len(self.accounts_of(uid)) >= limit:
            return await send(f"⚠ Batas akun role Anda: <b>{limit}</b>. Hubungi owner untuk upgrade (premium).")
        await self.cancel_pending(uid)
        self.pending[uid] = {"step": "phone", "ts": time.time()}
        await send(self.CONSENT)

    async def cancel_pending(self, uid: int):
        p = self.pending.pop(uid, None)
        if p and p.get("acc"):
            acc = p["acc"]
            try:
                await acc.client.disconnect()
            except Exception:  # noqa: BLE001
                pass
            for ext in (".session", ".session-journal"):
                try:
                    os.remove(acc.session_path + ext)
                except OSError:
                    pass

    async def handle_pending(self, ev, uid: int, text: str):
        p = self.pending[uid]
        if time.time() - p["ts"] > 600:
            await self.cancel_pending(uid)
            return await ev.respond("⌛ Proses kedaluwarsa. Mulai lagi: /addakun")
        p["ts"] = time.time()
        step = p["step"]

        if step == "phone":
            phone = re.sub(r"[\s\-()]", "", text)
            if not re.fullmatch(r"\+\d{8,15}", phone):
                return await ev.respond("Format salah. Contoh: <code>+6281234567890</code>")
            if any(a.phone == phone for a in self.accounts.values()):
                return await ev.respond("Nomor itu sudah terdaftar.")
            session = f"u{uid}_{phone.lstrip('+')}"
            acc = Account({"session": session, "phone": phone, "owner_id": uid})
            acc.notify_cb = self.notify_owner
            await acc.client.connect()
            try:
                sent = await acc.client.send_code_request(phone)
            except errors.PhoneNumberInvalidError:
                await self.cancel_pending(uid)
                return await ev.respond("Nomor tidak valid.")
            except errors.PhoneNumberBannedError:
                await self.cancel_pending(uid)
                return await ev.respond("Nomor ini dibanned Telegram.")
            except errors.FloodWaitError as e:
                await acc.client.disconnect()
                self.pending.pop(uid, None)
                return await ev.respond(f"⏳ Telegram membatasi permintaan kode. Coba lagi {e.seconds} detik lagi.")
            except Exception as e:  # noqa: BLE001
                await acc.client.disconnect()
                self.pending.pop(uid, None)
                return await ev.respond(f"Gagal minta kode: <code>{html.escape(type(e).__name__)}</code>")
            p.update(step="code", acc=acc, phone=phone, hash=sent.phone_code_hash)
            return await ev.respond(
                "📨 Kode dikirim ke <b>aplikasi Telegram</b> akun itu (chat 'Telegram').\n\n"
                "Kirim kodenya ke sini <b>dipisah spasi atau strip</b>, contoh: <code>1 2 3 4 5</code>\n"
                "⚠ Jangan kirim polos <code>12345</code> — Telegram otomatis membatalkan kode yang "
                "dikirim lewat chat.\n\nBatal: /batal")

        acc: Account = p["acc"]
        if step == "code":
            digits = re.sub(r"\D", "", text)
            if len(digits) < 5:
                return await ev.respond("Kode terlalu pendek. Kirim lagi, dipisah spasi, mis. <code>1 2 3 4 5</code>")
            try:
                await ev.delete()
            except Exception:  # noqa: BLE001
                pass
            try:
                await acc.client.sign_in(phone=p["phone"], code=digits, phone_code_hash=p["hash"])
            except errors.SessionPasswordNeededError:
                p["step"] = "password"
                return await ev.respond("🔐 Akun memakai verifikasi 2 langkah. Kirim <b>password</b>-nya "
                                        "(pesan akan dihapus otomatis).")
            except errors.PhoneCodeInvalidError:
                return await ev.respond("Kode salah. Kirim lagi (dipisah spasi).")
            except errors.PhoneCodeExpiredError:
                try:
                    sent = await acc.client.send_code_request(p["phone"])
                    p["hash"] = sent.phone_code_hash
                    return await ev.respond("Kode kedaluwarsa/dibatalkan. Kode BARU sudah dikirim, "
                                            "kirim dipisah spasi.")
                except errors.FloodWaitError as e:
                    await self.cancel_pending(uid)
                    return await ev.respond(f"⏳ Coba lagi {e.seconds} detik lagi.")
            except errors.FloodWaitError as e:
                await self.cancel_pending(uid)
                return await ev.respond(f"⏳ Coba lagi {e.seconds} detik lagi.")
            return await self.finish_add(ev, uid)

        if step == "password":
            try:
                await ev.delete()
            except Exception:  # noqa: BLE001
                pass
            try:
                await acc.client.sign_in(password=text)
            except errors.PasswordHashInvalidError:
                p["tries"] = p.get("tries", 0) + 1
                if p["tries"] >= 3:
                    await self.cancel_pending(uid)
                    return await ev.respond("Password salah 3x. Proses dibatalkan.")
                return await ev.respond("Password salah. Coba lagi.")
            except errors.FloodWaitError as e:
                await self.cancel_pending(uid)
                return await ev.respond(f"⏳ Coba lagi {e.seconds} detik lagi.")
            return await self.finish_add(ev, uid)

    async def finish_add(self, ev, uid: int):
        p = self.pending.pop(uid)
        acc: Account = p["acc"]
        me = await acc.client.get_me()
        self.accounts[acc.name] = acc
        self.save_accounts()
        await acc.start(0)
        await ev.respond(f"✅ Akun <b>{html.escape(me.first_name or '')}</b> (<code>{html.escape(acc.phone)}</code>) "
                         f"ditambahkan & mulai berjalan.", buttons=self.main_buttons(uid))

    # ------------------------- tampilan akun & status -------------------------
    async def show_accounts(self, ev, uid: int, edit=False):
        accs = self.accounts_of(uid)
        if not accs:
            text, btns = "Belum ada akun. Tambah dengan /addakun", [[Button.inline("➕ Tambah Akun", b"add")],
                                                                    [Button.inline("⬅ Menu", b"menu")]]
        else:
            text = "📋 <b>Akun Anda</b>\n\n" + "\n".join(self.acc_line(a) for a in accs)
            btns = self.acc_buttons(accs)
        if edit:
            await ev.edit(text, buttons=btns)
        else:
            await ev.respond(text, buttons=btns)

    def status_text(self, uid: int) -> str:
        mine = self.accounts_of(uid)
        run = sum(1 for a in mine if a.is_running())
        txt = (f"📊 <b>Status</b>\nAkun Anda: {len(mine)} (jalan: {run})\n"
               f"Kerja {WORK_MINUTES} mnt / istirahat {PAUSE_MINUTES} mnt")
        if self.is_admin(uid):
            allr = sum(1 for a in self.accounts.values() if a.is_running())
            txt += f"\n\n🌐 Server: {len(self.accounts)} akun (jalan: {allr})\nPengguna: {len(self.users)}"
        return txt

    # ------------------------- callback tombol -------------------------
    async def on_callback(self, ev):
        uid = ev.sender_id
        data = ev.data.decode()
        if self.role_of(uid) == "banned":
            return await ev.answer("Diblokir.", alert=True)

        if data == "menu":
            await ev.answer()
            return await self.send_menu(ev, edit=True)
        if data == "add":
            await ev.answer()
            return await self.begin_add(ev, uid)
        if data == "list":
            await ev.answer()
            return await self.show_accounts(ev, uid, edit=True)
        if data == "status":
            await ev.answer()
            return await ev.edit(self.status_text(uid), buttons=[[Button.inline("⬅ Menu", b"menu")]])
        if data == "me":
            await ev.answer()
            return await ev.edit(self.profile_text(uid), buttons=[[Button.inline("⬅ Menu", b"menu")]])
        if data in ("startall", "stopall"):
            n = 0
            for a in self.accounts_of(uid):
                if data == "startall" and not a.disabled and not a.is_running():
                    await a.start(0)
                    n += 1
                elif data == "stopall" and a.is_running():
                    await a.halt()
                    n += 1
            return await ev.answer(f"{n} akun diproses.", alert=False)
        if data == "admin":
            if not self.is_admin(uid):
                return await ev.answer("Hanya admin/owner.", alert=True)
            await ev.answer()
            return await ev.edit(self.HELP, buttons=[[Button.inline("⬅ Menu", b"menu")]])

        kind, _, name = data.partition(":")
        acc = self.accounts.get(name)
        if not acc or not self.can_control(uid, acc):
            return await ev.answer("Akun tidak ditemukan / bukan milik Anda.", alert=True)

        if kind == "tg":
            if acc.is_running():
                await acc.halt()
                await ev.answer("Dihentikan.")
            else:
                if acc.disabled:
                    return await ev.answer("Akun dimatikan (batas role).", alert=True)
                await acc.start(0)
                await ev.answer("Dimulai.")
            return await self.show_accounts(ev, uid, edit=True)
        if kind == "lg":
            lines = "\n".join(html.escape(x) for x in acc.logs) or "(belum ada log)"
            await ev.answer()
            return await ev.edit(f"📜 <b>Log</b> <code>{html.escape(acc.name)}</code>\n\n<pre>{lines}</pre>",
                                 buttons=[[Button.inline("⬅ Akun", b"list")]])
        if kind == "rm":
            await ev.answer()
            return await ev.edit(f"🗑 Hapus <code>{html.escape(acc.name)}</code>? Sesi akan di-logout.",
                                 buttons=[[Button.inline("✅ Ya, hapus", f"rmy:{acc.name}".encode()),
                                           Button.inline("❌ Batal", b"list")]])
        if kind == "rmy":
            await self.remove_account(acc)
            await ev.answer("Akun dihapus.")
            return await self.show_accounts(ev, uid, edit=True)

    async def remove_account(self, acc: Account):
        await acc.halt()
        try:
            if not acc.client.is_connected():
                await acc.client.connect()
            await acc.client.log_out()          # cabut sesi di sisi Telegram
        except Exception:  # noqa: BLE001
            pass
        try:
            await acc.client.disconnect()
        except Exception:  # noqa: BLE001
            pass
        for ext in (".session", ".session-journal"):
            try:
                os.remove(acc.session_path + ext)
            except OSError:
                pass
        self.accounts.pop(acc.name, None)
        self.save_accounts()

    # ------------------------- perintah admin / owner -------------------------
    async def admin_command(self, ev, uid: int, cmd: str, arg: str):
        me_owner = self.is_owner(uid)

        if cmd == "/users":
            rows = []
            for k, u in list(self.users.items())[:60]:
                flag = "⛔" if u.get("banned") else ""
                until = f" ≤{fmt_ts(u['until'])}" if u.get("until") else ""
                rows.append(f"• <code>{k}</code> {html.escape(u.get('name', ''))} — {u.get('role')}{until} {flag}")
            owners = ", ".join(f"<code>{i}</code>" for i in OWNER_IDS) or "-"
            return await ev.respond(f"👥 <b>Pengguna</b> ({len(self.users)})\nOwner (config): {owners}\n\n"
                                    + ("\n".join(rows) or "(kosong)"))

        if cmd == "/akunsemua":
            rows = [f"{self.acc_line(a)} — owner <code>{a.owner_id or 'server'}</code>"
                    for a in list(self.accounts.values())[:40]]
            return await ev.respond("🌐 <b>Semua akun</b>\n\n" + ("\n".join(rows) or "(kosong)"))

        if cmd in ("/stopsemua", "/startsemua"):
            if not me_owner:
                return await ev.respond("⛔ Hanya owner.")
            n = 0
            for a in self.accounts.values():
                if cmd == "/stopsemua" and a.is_running():
                    await a.halt()
                    n += 1
                elif cmd == "/startsemua" and not a.disabled and not a.is_running():
                    await a.start(0)
                    n += 1
            return await ev.respond(f"{n} akun diproses.")

        if cmd == "/ctl":
            parts = arg.split()
            if len(parts) != 2 or parts[0] not in ("start", "stop", "hapus"):
                return await ev.respond("Format: <code>/ctl start|stop|hapus nama_sesi</code>")
            acc = self.accounts.get(parts[1])
            if not acc:
                return await ev.respond("Sesi tidak ditemukan. Lihat /akunsemua")
            if acc.legacy and not me_owner:
                return await ev.respond("⛔ Akun server hanya bisa dikontrol owner.")
            if parts[0] == "start":
                await acc.start(0)
            elif parts[0] == "stop":
                await acc.halt()
            else:
                if acc.legacy:
                    return await ev.respond("Akun server (mode lama) tidak bisa dihapus lewat bot.")
                await self.remove_account(acc)
            return await ev.respond("✅ Selesai.")

        # perintah dengan target id
        parts = arg.split()
        if not parts or not parts[0].lstrip("-").isdigit():
            return await ev.respond("Format: <code>/role id role [hari]</code> · <code>/unrole id</code> · "
                                    "<code>/ban id</code> · <code>/unban id</code>")
        target = int(parts[0])
        t_role = self.role_of(target)
        if target in OWNER_IDS:
            return await ev.respond("⛔ Owner dari config tidak bisa diubah lewat bot.")
        if not me_owner and t_role in ("owner", "admin"):
            return await ev.respond("⛔ Admin tidak bisa mengubah owner/admin.")

        if cmd == "/role":
            if len(parts) < 2 or parts[1] not in ROLE_LIMITS:
                return await ev.respond(f"Role tersedia: <code>{', '.join(ROLE_LIMITS)}</code>")
            new = parts[1]
            if new in ("owner", "admin") and not me_owner:
                return await ev.respond("⛔ Hanya owner yang boleh mengangkat owner/admin.")
            until = None
            if len(parts) >= 3 and parts[2].isdigit():
                until = time.time() + int(parts[2]) * 86400
            self.set_user(target, role=new, until=until, banned=False)
            self.enforce_limits(target)
            try:
                await self.bot.send_message(target, f"🎉 Role Anda sekarang <b>{new}</b>"
                                                    + (f" sampai <b>{fmt_ts(until)}</b>" if until else "") + ". /menu")
            except Exception:  # noqa: BLE001
                pass
            return await ev.respond(f"✅ <code>{target}</code> → <b>{new}</b> ({fmt_ts(until)})")

        if cmd == "/unrole":
            self.set_user(target, role="user", until=None)
            self.enforce_limits(target)
            return await ev.respond(f"✅ <code>{target}</code> → user")

        if cmd == "/ban":
            self.set_user(target, banned=True)
            self.enforce_limits(target)
            return await ev.respond(f"⛔ <code>{target}</code> diblokir (akunnya dihentikan).")

        if cmd == "/unban":
            self.set_user(target, banned=False)
            self.enforce_limits(target)
            return await ev.respond(f"✅ <code>{target}</code> dibuka blokirnya.")


# ============================== MAIN ==============================
async def run_legacy() -> None:
    names = [a["session"] for a in ACCOUNTS]
    if not names or len(set(names)) != len(names):
        raise SystemExit("\n[!] ACCOUNTS kosong atau ada nama 'session' yang sama.\n")
    accounts = [Account(dict(cfg, legacy=True)) for cfg in ACCOUNTS]
    for acc in accounts:
        await acc.login()
    t = 0.0
    log(f"\nMenjalankan {len(accounts)} akun. Berhenti: Ctrl+C, atau 'stop'/'stopall' di Saved Messages.")
    for acc in accounts:
        await acc.start(t)
        t += random.uniform(*START_STAGGER)
    await asyncio.gather(*(a.task for a in accounts))


async def main() -> None:
    global STOP_ALL, CONTROL_MODE
    STOP_ALL = asyncio.Event()

    if not API_ID or not API_HASH or BOT_USERNAME == "ISI_USERNAME_BOT":
        raise SystemExit("\n[!] Isi API_ID, API_HASH, dan BOT_USERNAME di bagian KONFIGURASI, "
                         "simpan, lalu Start lagi.\n")
    if CONTROL_BOT_TOKEN:
        CONTROL_MODE = True
        panel = Panel()
        await panel.boot()
        await panel.bot.run_until_disconnected()
    else:
        await run_legacy()


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except KeyboardInterrupt:
        log("\nDihentikan (Ctrl+C).")
