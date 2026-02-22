import asyncio
import os
import sqlite3
from datetime import datetime, timedelta, timezone

import requests
import pandas as pd
from aiogram import Bot, Dispatcher, F
from aiogram.filters import CommandStart
from aiogram.types import (
    Message,
    CallbackQuery,
    InlineKeyboardMarkup,
    InlineKeyboardButton,
    ReplyKeyboardMarkup,
    KeyboardButton,
)

# =========================
# SETTINGS (frequency/quality)
# =========================
# "AGGRESSIVE" = больше сигналов
# "BALANCED"   = средне сигналов, выше качество
SIGNAL_MODE = os.getenv("SIGNAL_MODE", "AGGRESSIVE").strip().upper()

# =========================
# ENV
# =========================
BOT_TOKEN = os.getenv("BOT_TOKEN", "").strip()
ADMIN_ID = int(os.getenv("ADMIN_ID", "0"))
ALPHAVANTAGE_KEY = os.getenv("ALPHAVANTAGE_KEY", "").strip()

if not BOT_TOKEN:
    raise RuntimeError("BOT_TOKEN missing (Railway -> Variables)")
if ADMIN_ID == 0:
    raise RuntimeError("ADMIN_ID missing (Railway -> Variables)")
if not ALPHAVANTAGE_KEY:
    raise RuntimeError("ALPHAVANTAGE_KEY missing (Railway -> Variables)")

TZ_UTC = timezone.utc

# =========================
# TELEGRAM
# =========================
bot = Bot(token=BOT_TOKEN)
dp = Dispatcher()

MENU = ReplyKeyboardMarkup(
    keyboard=[
        [KeyboardButton(text="📌 Статус")],
        [KeyboardButton(text="❓ Помощь")]
    ],
    resize_keyboard=True
)

# =========================
# DB
# =========================
DB_PATH = "bot.db"

def db():
    return sqlite3.connect(DB_PATH)

def db_init():
    con = db()
    cur = con.cursor()
    cur.execute("""
    CREATE TABLE IF NOT EXISTS users (
        user_id INTEGER PRIMARY KEY,
        status TEXT NOT NULL,
        access_until TEXT
    )
    """)
    cur.execute("""
    CREATE TABLE IF NOT EXISTS global_signal (
        id INTEGER PRIMARY KEY CHECK (id = 1),
        status TEXT NOT NULL,
        pair TEXT,
        direction TEXT,
        entry REAL,
        tp REAL,
        sl REAL,
        opened_at TEXT,
        closed_at TEXT,
        close_reason TEXT
    )
    """)
    cur.execute("INSERT OR IGNORE INTO global_signal (id, status) VALUES (1, 'none')")
    con.commit()
    con.close()

def now_utc():
    return datetime.now(TZ_UTC)

def get_user(user_id: int):
    con = db()
    cur = con.cursor()
    cur.execute("SELECT status, access_until FROM users WHERE user_id=?", (user_id,))
    row = cur.fetchone()
    con.close()
    return row

def set_user(user_id: int, status: str, access_until: str | None):
    con = db()
    cur = con.cursor()
    cur.execute(
        "INSERT OR REPLACE INTO users(user_id, status, access_until) VALUES (?, ?, ?)",
        (user_id, status, access_until)
    )
    con.commit()
    con.close()

def list_active_users():
    con = db()
    cur = con.cursor()
    cur.execute("SELECT user_id, access_until FROM users WHERE status='approved'")
    rows = cur.fetchall()
    con.close()
    now = now_utc()
    active = []
    for uid, until in rows:
        try:
            dt = datetime.fromisoformat(until) if until else None
        except Exception:
            dt = None
        if dt and dt > now:
            active.append(uid)
    return active

def is_user_active(user_id: int) -> bool:
    row = get_user(user_id)
    if not row:
        return False
    status, until = row
    if status != "approved" or not until:
        return False
    try:
        dt = datetime.fromisoformat(until)
    except Exception:
        return False
    return dt > now_utc()

def expire_if_needed(user_id: int):
    row = get_user(user_id)
    if not row:
        return
    status, until = row
    if status != "approved" or not until:
        return
    try:
        dt = datetime.fromisoformat(until)
    except Exception:
        return
    if dt <= now_utc():
        set_user(user_id, "expired", until)

def get_signal():
    con = db()
    cur = con.cursor()
    cur.execute("""
        SELECT status, pair, direction, entry, tp, sl, opened_at, closed_at, close_reason
        FROM global_signal WHERE id=1
    """)
    row = cur.fetchone()
    con.close()
    return row

def set_signal(status: str, pair=None, direction=None, entry=None, tp=None, sl=None,
               opened_at=None, closed_at=None, close_reason=None):
    con = db()
    cur = con.cursor()
    cur.execute("""
        UPDATE global_signal
        SET status=?, pair=?, direction=?, entry=?, tp=?, sl=?, opened_at=?, closed_at=?, close_reason=?
        WHERE id=1
    """, (status, pair, direction, entry, tp, sl, opened_at, closed_at, close_reason))
    con.commit()
    con.close()

# =========================
# ADMIN APPROVAL (30 days)
# =========================
def approval_kb(user_id: int):
    return InlineKeyboardMarkup(inline_keyboard=[
        [
            InlineKeyboardButton(text="✅ Одобрить на 30 дней", callback_data=f"approve:{user_id}"),
            InlineKeyboardButton(text="❌ Отклонить", callback_data=f"reject:{user_id}")
        ]
    ])

async def send_access_request_to_admin(message: Message):
    uid = message.from_user.id
    username = f"@{message.from_user.username}" if message.from_user.username else "—"
    text = (
        "📩 Заявка на доступ\n\n"
        f"👤 Имя: {message.from_user.full_name}\n"
        f"🔗 Username: {username}\n"
        f"🆔 ID: {uid}\n\n"
        "Выдать доступ на 30 дней?"
    )
    await bot.send_message(ADMIN_ID, text, reply_markup=approval_kb(uid))

@dp.message(CommandStart())
async def start(message: Message):
    uid = message.from_user.id
    expire_if_needed(uid)
    row = get_user(uid)

    if row:
        status, until = row
        if status == "approved" and is_user_active(uid):
            await message.answer("✅ Доступ активен. Бот сам пришлёт сигнал при появлении.", reply_markup=MENU)
            return
        if status == "pending":
            await message.answer("⏳ Ваша заявка уже отправлена. Ожидайте одобрения.", reply_markup=MENU)
            return

    set_user(uid, "pending", None)
    await send_access_request_to_admin(message)
    await message.answer("⏳ Заявка отправлена администратору. Ожидайте одобрения.", reply_markup=MENU)

@dp.callback_query(F.data.startswith("approve:"))
async def approve(cb: CallbackQuery):
    if cb.from_user.id != ADMIN_ID:
        await cb.answer("⛔ Нет прав", show_alert=True)
        return
    uid = int(cb.data.split(":")[1])
    until = (now_utc() + timedelta(days=30)).isoformat()
    set_user(uid, "approved", until)
    await bot.send_message(uid, f"✅ Доступ одобрен до: {until[:10]}\nБот сам пришлёт сигнал, когда появится.", reply_markup=MENU)
    await cb.answer("✅ Одобрено")
    try:
        await cb.message.edit_text(f"✅ Одобрено для {uid} до {until[:10]}")
    except Exception:
        pass

@dp.callback_query(F.data.startswith("reject:"))
async def reject(cb: CallbackQuery):
    if cb.from_user.id != ADMIN_ID:
        await cb.answer("⛔ Нет прав", show_alert=True)
        return
    uid = int(cb.data.split(":")[1])
    set_user(uid, "rejected", None)
    await bot.send_message(uid, "❌ Ваша заявка отклонена.", reply_markup=MENU)
    await cb.answer("❌ Отклонено")
    try:
        await cb.message.edit_text(f"❌ Отклонено для {uid}")
    except Exception:
        pass

# =========================
# MENU
# =========================
@dp.message(F.text == "📌 Статус")
async def status_msg(message: Message):
    uid = message.from_user.id
    expire_if_needed(uid)
    row = get_user(uid)
    sig = get_signal()

    if not row:
        await message.answer("ℹ️ Вас нет в базе. Нажмите /start", reply_markup=MENU)
        return

    status, until = row
    if status == "approved" and until:
        await message.answer(f"✅ Доступ активен до: {until[:10]}", reply_markup=MENU)
    elif status == "pending":
        await message.answer("⏳ Ожидаете одобрения администратора.", reply_markup=MENU)
    elif status == "expired":
        await message.answer("⌛ Доступ закончился. Нажмите /start чтобы запросить заново.", reply_markup=MENU)
    else:
        await message.answer(f"ℹ️ Статус: {status}. Нажмите /start", reply_markup=MENU)

    s_status, pair, direction, entry, tp, sl, opened_at, *_ = sig
    if s_status == "active":
        await message.answer(
            "📌 Активный сигнал:\n"
            f"{pair} | {direction}\n"
            f"Entry: {fmt_price(entry, pair)}\n"
            f"TP: {fmt_price(tp, pair)}\n"
            f"SL: {fmt_price(sl, pair)}\n"
            f"Opened: {opened_at[:16].replace('T',' ')} UTC",
            reply_markup=MENU
        )

@dp.message(F.text == "❓ Помощь")
async def help_msg(message: Message):
    await message.answer(
        "🤖 INCO FX BOT\n\n"
        "• Инструменты: EUR/USD и XAU/USD\n"
        "• Сигналы генерируются автоматически\n"
        "• Новый сигнал только после TP/SL предыдущего\n"
        "• Доступ выдаётся админом на 30 дней\n\n"
        "Команда: /start",
        reply_markup=MENU
    )

# =========================
# DATA (Alpha Vantage)
# =========================
SESSION = requests.Session()
SESSION.headers.update({"User-Agent": "Mozilla/5.0"})

def av_fx_intraday(from_sym: str, to_sym: str, interval: str = "5min") -> pd.DataFrame:
    url = "https://www.alphavantage.co/query"
    params = {
        "function": "FX_INTRADAY",
        "from_symbol": from_sym,
        "to_symbol": to_sym,
        "interval": interval,
        "outputsize": "compact",
        "apikey": ALPHAVANTAGE_KEY
    }
    r = SESSION.get(url, params=params, timeout=25)
    r.raise_for_status()
    data = r.json()

    ts_key = None
    for k in data.keys():
        if "Time Series FX" in k:
            ts_key = k
            break

    if not ts_key:
        msg = data.get("Note") or data.get("Error Message") or str(data)[:200]
        raise RuntimeError(f"AlphaVantage error: {msg}")

    ts = data[ts_key]
    rows = []
    for t, ohlc in ts.items():
        rows.append({
            "time": pd.to_datetime(t, utc=True),
            "open": float(ohlc["1. open"]),
            "high": float(ohlc["2. high"]),
            "low": float(ohlc["3. low"]),
            "close": float(ohlc["4. close"]),
        })
    df = pd.DataFrame(rows).sort_values("time").set_index("time")
    return df

def add_indicators(df: pd.DataFrame) -> pd.DataFrame:
    out = df.copy()
    out["ema20"] = out["close"].ewm(span=20, adjust=False).mean()
    out["ema50"] = out["close"].ewm(span=50, adjust=False).mean()
    out["ema200"] = out["close"].ewm(span=200, adjust=False).mean()

    delta = out["close"].diff()
    gain = (delta.where(delta > 0, 0)).rolling(14).mean()
    loss = (-delta.where(delta < 0, 0)).rolling(14).mean()
    rs = gain / (loss.replace(0, pd.NA))
    out["rsi14"] = 100 - (100 / (1 + rs))

    prev_close = out["close"].shift(1)
    tr = pd.concat([
        (out["high"] - out["low"]),
        (out["high"] - prev_close).abs(),
        (out["low"] - prev_close).abs()
    ], axis=1).max(axis=1)
    out["atr14"] = tr.rolling(14).mean()
    return out

def resample_ohlc(df5: pd.DataFrame, rule: str) -> pd.DataFrame:
    o = df5["open"].resample(rule).first()
    h = df5["high"].resample(rule).max()
    l = df5["low"].resample(rule).min()
    c = df5["close"].resample(rule).last()
    out = pd.concat([o, h, l, c], axis=1)
    out.columns = ["open", "high", "low", "close"]
    return out.dropna()

def pick_signal(df5: pd.DataFrame, mode: str = "AGGRESSIVE") -> dict | None:
    """
    БОЛЬШЕ сигналов:
    - тренд берём с 30M
    - 15M можно сделать мягким/необязательным (AGGRESSIVE)
    - вход проще, чем в супер строгой версии
    """
    if len(df5) < 260:
        return None

    df15 = resample_ohlc(df5, "15min")
    df30 = resample_ohlc(df5, "30min")

    df5i = add_indicators(df5)
    df15i = add_indicators(df15)
    df30i = add_indicators(df30)

    c5 = df5i.iloc[-1]    # последняя ЗАКРЫТАЯ 5m свеча
    p5 = df5i.iloc[-2]
    c15 = df15i.iloc[-1]
    c30 = df30i.iloc[-1]

    if pd.isna(c30["ema200"]) or pd.isna(c30["ema50"]):
        return None
    if pd.isna(c5["ema20"]) or pd.isna(c5["atr14"]) or pd.isna(c5["rsi14"]):
        return None

    atr = float(c5["atr14"])
    if atr <= 0:
        return None

    if mode == "BALANCED":
        rel_atr_min = 0.00030
        rsi_buy_min = 50
        rsi_sell_max = 50
        require_15m = True
        rr = 1.8
        sl_atr = 1.2
    else:  # AGGRESSIVE
        rel_atr_min = 0.00022
        rsi_buy_min = 48
        rsi_sell_max = 52
        require_15m = False
        rr = 1.5
        sl_atr = 1.1

    rel_atr = atr / float(c5["close"])
    if rel_atr < rel_atr_min:
        return None

    trend_up_30 = c30["ema50"] > c30["ema200"]
    trend_dn_30 = c30["ema50"] < c30["ema200"]

    # 15M подтверждение (если включено)
    conf_up_15 = True
    conf_dn_15 = True
    if require_15m:
        if pd.isna(c15["ema50"]) or pd.isna(c15["rsi14"]):
            return None
        conf_up_15 = (c15["close"] > c15["ema50"]) and (c15["rsi14"] >= 50)
        conf_dn_15 = (c15["close"] < c15["ema50"]) and (c15["rsi14"] <= 50)

    # BUY
    if trend_up_30 and conf_up_15:
        bullish = (c5["close"] > c5["ema20"]) and (c5["close"] >= p5["close"])
        if bullish and (c5["rsi14"] >= rsi_buy_min):
            entry = float(c5["close"])
            sl = entry - sl_atr * atr
            tp = entry + rr * sl_atr * atr
            return {"direction": "BUY", "entry": entry, "tp": tp, "sl": sl}

    # SELL
    if trend_dn_30 and conf_dn_15:
        bearish = (c5["close"] < c5["ema20"]) and (c5["close"] <= p5["close"])
        if bearish and (c5["rsi14"] <= rsi_sell_max):
            entry = float(c5["close"])
            sl = entry + sl_atr * atr
            tp = entry - rr * sl_atr * atr
            return {"direction": "SELL", "entry": entry, "tp": tp, "sl": sl}

    return None

# =========================
# GLOBAL ENGINE (AUTO)
# =========================
CACHE = {
    "EURUSD": {"df5": None},
    "XAUUSD": {"df5": None},
    "LAST_PROCESSED_TS": None,
}

def fmt_price(x: float, pair: str) -> str:
    if pair == "XAU/USD":
        return f"{x:.2f}"
    return f"{x:.5f}"

async def broadcast(text: str):
    for uid in list_active_users():
        try:
            await bot.send_message(uid, text, reply_markup=MENU)
        except Exception:
            pass

def latest_close(df: pd.DataFrame):
    t = df.index[-1].to_pydatetime()
    c = float(df["close"].iloc[-1])
    return t, c

async def refresh_pair(pair_code: str):
    if pair_code == "EURUSD":
        df5 = av_fx_intraday("EUR", "USD", "5min")
        CACHE["EURUSD"]["df5"] = df5
        return

    if pair_code == "XAUUSD":
        # Может быть недоступно у некоторых ключей AlphaVantage.
        df5 = av_fx_intraday("XAU", "USD", "5min")
        CACHE["XAUUSD"]["df5"] = df5
        return

    raise ValueError("Unknown pair_code")

async def engine_loop():
    # warmup
    while True:
        try:
            await refresh_pair("EURUSD")
            await asyncio.sleep(13)  # rate-limit safety
            try:
                await refresh_pair("XAUUSD")
            except Exception:
                CACHE["XAUUSD"]["df5"] = None
            break
        except Exception:
            await asyncio.sleep(30)

    while True:
        try:
            # обновляем раз в минуту, но действуем только на НОВОЙ 5m свече
            await refresh_pair("EURUSD")
            await asyncio.sleep(13)
            try:
                await refresh_pair("XAUUSD")
            except Exception:
                CACHE["XAUUSD"]["df5"] = None

            eur_df5 = CACHE["EURUSD"]["df5"]
            eur_ts, _ = latest_close(eur_df5)

            if CACHE["LAST_PROCESSED_TS"] == eur_ts:
                await asyncio.sleep(60)
                continue

            # новая закрытая 5m свеча
            CACHE["LAST_PROCESSED_TS"] = eur_ts

            s_status, pair, direction, entry, tp, sl, opened_at, *_ = get_signal()

            # 1) Если сигнал активен — проверяем TP/SL по закрытию свечи (без спама и без лишних запросов)
            if s_status == "active":
                if pair == "EUR/USD":
                    _, price = latest_close(CACHE["EURUSD"]["df5"])
                else:
                    xdf = CACHE["XAUUSD"]["df5"]
                    if xdf is None:
                        await asyncio.sleep(60)
                        continue
                    _, price = latest_close(xdf)

                hit = None
                if direction == "BUY":
                    if price >= float(tp):
                        hit = "TP"
                    elif price <= float(sl):
                        hit = "SL"
                else:
                    if price <= float(tp):
                        hit = "TP"
                    elif price >= float(sl):
                        hit = "SL"

                if hit:
                    set_signal(
                        status="closed",
                        pair=pair,
                        direction=direction,
                        entry=entry,
                        tp=tp,
                        sl=sl,
                        opened_at=opened_at,
                        closed_at=now_utc().isoformat(),
                        close_reason=hit
                    )
                    await broadcast(f"✅ {pair} {direction} — {hit} ДОСТИГНУТ.\nТеперь бот будет искать новый сигнал.")
                await asyncio.sleep(60)
                continue

            # 2) Если активного сигнала нет — ищем новый (больше сигналов)
            candidates = []

            eur_sig = pick_signal(CACHE["EURUSD"]["df5"], mode=SIGNAL_MODE)
            if eur_sig:
                candidates.append(("EUR/USD", eur_sig))

            xdf = CACHE["XAUUSD"]["df5"]
            if xdf is not None:
                x_sig = pick_signal(xdf, mode=SIGNAL_MODE)
                if x_sig:
                    candidates.append(("XAU/USD", x_sig))

            if candidates:
                # выбираем первый найденный (можно поменять на scoring позже)
                pair_name, s = candidates[0]
                opened_at2 = now_utc().isoformat()

                set_signal(
                    status="active",
                    pair=pair_name,
                    direction=s["direction"],
                    entry=float(s["entry"]),
                    tp=float(s["tp"]),
                    sl=float(s["sl"]),
                    opened_at=opened_at2,
                    closed_at=None,
                    close_reason=None
                )

                msg = (
                    f"📊 {pair_name} SIGNAL (AUTO)\n\n"
                    f"Direction: {s['direction']}\n"
                    f"Entry: {fmt_price(s['entry'], pair_name)}\n"
                    f"TP: {fmt_price(s['tp'], pair_name)}\n"
                    f"SL: {fmt_price(s['sl'], pair_name)}\n"
                )
                await broadcast(msg)

            await asyncio.sleep(60)

        except Exception:
            await asyncio.sleep(60)

# =========================
# RUN
# =========================
async def main():
    db_init()
    asyncio.create_task(engine_loop())
    await dp.start_polling(bot)

if __name__ == "__main__":
    asyncio.run(main())
