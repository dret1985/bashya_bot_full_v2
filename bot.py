# -*- coding: utf-8 -*-
"""
Башня Telegram MQTT Bot (Python 3.8)

- Нижнє меню (ReplyKeyboard): 🧰 Керування насосом / 🧾 Логування насоса / 📖 Інструкція
- Inline панель керування: ON / OFF, таймер 10/20/30/60/90/120 хв, режим бота manual/auto
- MQTT читання:
  - Статус насоса: pump/status/status (або резервно pump/status)
  - Джерело: pump/status/source
  - Режим Башні: pump/mode та pump/mode/# (auto/manual)
  - Поплавки: tower/upper, tower/lower
- MQTT керування:
  - Увімкнути: pump/manual/on  payload ON
  - Вимкнути: pump/manual/off payload OFF
- Підтвердження: після ON/OFF бот чекає зміну статусу у MQTT і пише ✅ або ⚠️
- Логи: bot_actions.log (усі дії), кнопка показує останні 10
"""

import configparser
import json
import os
import threading
import time
from dataclasses import dataclass
from datetime import datetime

import paho.mqtt.client as mqtt
from telegram import (
    BotCommand,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    KeyboardButton,
    ParseMode,
    ReplyKeyboardMarkup,
    Update,
)
from telegram.error import BadRequest
from telegram.ext import (
    CallbackContext,
    CallbackQueryHandler,
    CommandHandler,
    Filters,
    MessageHandler,
    Updater,
)

STATE_FILE = "state.json"
LOG_FILE = "bot_actions.log"

BTN_PANEL = "🧰 Керування насосом"
BTN_LOGS = "🧾 Логування насоса"
BTN_HELP = "📖 Інструкція"


def now():
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def safe_edit(q, text, reply_markup=None, parse_mode=None):
    """Не падати на 'Message is not modified' при повторних натисканнях."""
    try:
        q.edit_message_text(text=text, reply_markup=reply_markup, parse_mode=parse_mode)
    except BadRequest as e:
        if "Message is not modified" in str(e):
            return
        raise


def ua_bool_state(payload):
    if payload == "CLOSED":
        return "ЗАКРИТО"
    if payload == "OPEN":
        return "ВІДКРИТО"
    return (payload or "—").strip()


def ua_bot_mode(mode):
    return "РУЧНИЙ" if mode == "manual" else "АВТОМАТИЧНИЙ"


def ua_tower_mode(val):
    v = (val or "").strip().lower()
    if v == "manual":
        return "РУЧНИЙ"
    if v == "auto":
        return "АВТОМАТИЧНИЙ"
    return (val or "—").strip()


def normalize_onoff(val):
    if val is None:
        return None
    s = str(val).strip().lower()
    if s in ("1", "on", "true", "yes", "enabled"):
        return "on"
    if s in ("0", "off", "false", "no", "disabled"):
        return "off"
    return None


def normalize_mode(val):
    if val is None:
        return None
    s = str(val).strip().lower()
    if s in ("auto", "manual"):
        return s
    return None


def _tail_lines(path, n=10):
    if not os.path.exists(path):
        return []
    try:
        with open(path, "r", encoding="utf-8") as f:
            return f.readlines()[-n:]
    except Exception:
        return []


def _fmt_remaining(seconds):
    if seconds <= 0:
        return "0 хв"
    mins = int((seconds + 59) // 60)
    if mins < 60:
        return "{} хв".format(mins)
    h = mins // 60
    m = mins % 60
    if m == 0:
        return "{} год".format(h)
    return "{} год {} хв".format(h, m)


HELP_TEXT = (
    "ℹ️ *Інструкція користування*\n\n"
    "*Нижнє меню (постійні кнопки):*\n"
    f"• {BTN_PANEL} — панель керування\n"
    f"• {BTN_LOGS} — останні 10 подій\n"
    f"• {BTN_HELP} — ця довідка\n\n"
    "*Керування насосом:*\n"
    "• 🟢 ON — MQTT `pump/manual/on` payload `ON`\n"
    "• 🔴 OFF — MQTT `pump/manual/off` payload `OFF`\n"
    "• ⏱ На час — вмикає на період і потім вимикає (таймер веде бот)\n\n"
    "*Статуси (MQTT):*\n"
    "• Насос: `pump/status/status` (або `pump/status`) — ON/OFF\n"
    "• Джерело: `pump/status/source` — auto/manual/watchdog/init\n"
    "• Режим насоса: `pump/mode` та `pump/mode/#` — auto/manual\n"
    "• Поплавки: `tower/upper`, `tower/lower` — OPEN/CLOSED\n\n"
    "*Підтвердження команд:*\n"
    "Після ON/OFF бот чекає зміну статусу у MQTT і пише ✅ або ⚠️.\n\n"
    "*Режим насоса:*\n"
    "У 'Автоматичному режимі бота' можна заборонити ON/OFF/таймер (див. config.ini).\n"
)


def _write_log(line):
    with open(LOG_FILE, "a", encoding="utf-8") as f:
        f.write(line)


def log_action(action, update: Update, extra=None):
    user = update.effective_user
    chat = update.effective_chat
    name = " ".join([x for x in [getattr(user, "first_name", None), getattr(user, "last_name", None)] if x]).strip()
    username = "@{}".format(user.username) if user and getattr(user, "username", None) else "-"
    uid = user.id if user else "unknown"
    cid = chat.id if chat else "unknown"
    if extra:
        line = '[{ts}] action={action} extra="{extra}" name="{name}" username={username} user_id={uid} chat_id={cid}\n'.format(
            ts=now(),
            action=action,
            extra=str(extra).replace('"', "'"),
            name=name or "unknown",
            username=username,
            uid=uid,
            cid=cid,
        )
    else:
        line = '[{ts}] action={action} name="{name}" username={username} user_id={uid} chat_id={cid}\n'.format(
            ts=now(),
            action=action,
            name=name or "unknown",
            username=username,
            uid=uid,
            cid=cid,
        )
    _write_log(line)


def log_system(action, extra=None, chat_id=None):
    cid = chat_id if chat_id is not None else "-"
    if extra:
        line = '[{ts}] action={action} extra="{extra}" name="SYSTEM" username=- user_id=- chat_id={cid}\n'.format(
            ts=now(), action=action, extra=str(extra).replace('"', "'"), cid=cid
        )
    else:
        line = '[{ts}] action={action} name="SYSTEM" username=- user_id=- chat_id={cid}\n'.format(
            ts=now(), action=action, cid=cid
        )
    _write_log(line)


@dataclass
class AppConfig:
    tg_token: str
    allowed_chat_id: int
    allow_all_members: bool

    mqtt_broker: str
    mqtt_port: int
    mqtt_client_id: str
    mqtt_username: str
    mqtt_password: str

    float_upper_topic: str
    float_lower_topic: str

    pump_status_topic: str
    pump_status_alt_topic: str
    pump_source_topic: str

    pump_mode_topic: str
    pump_mode_wildcard: str

    pump_manual_on_topic: str
    pump_manual_off_topic: str
    pump_manual_on_payload: str
    pump_manual_off_payload: str
    publish_retain: bool

    confirm_timeout_sec: float
    confirm_poll_sec: float

    default_mode: str
    allow_manual_commands_in_auto: bool


class SharedState:
    def __init__(self, mode: str):
        self._lock = threading.Lock()
        self.mode = mode

        self.upper = None
        self.lower = None

        self.pump_status = None
        self.pump_source = None
        self.tower_mode = None

        self.last_mqtt = None
        self.last_cmd = None

        self._timer = None
        self.timer_end_ts = None

    def snapshot(self):
        with self._lock:
            return {
                "mode": self.mode,
                "upper": self.upper,
                "lower": self.lower,
                "pump_status": self.pump_status,
                "pump_source": self.pump_source,
                "tower_mode": self.tower_mode,
                "last_mqtt": self.last_mqtt,
                "last_cmd": self.last_cmd,
                "timer_end_ts": self.timer_end_ts,
            }

    def set_mode(self, mode: str):
        with self._lock:
            self.mode = mode

    def update(self, key: str, value: str):
        with self._lock:
            setattr(self, key, value)
            self.last_mqtt = now()

    def get_pump_status_norm(self):
        with self._lock:
            return normalize_onoff(self.pump_status)

    def set_last_cmd(self, cmd: str):
        with self._lock:
            self.last_cmd = cmd

    def cancel_timer(self):
        with self._lock:
            if self._timer:
                try:
                    self._timer.cancel()
                except Exception:
                    pass
            self._timer = None
            self.timer_end_ts = None

    def set_timer(self, timer_obj, end_ts):
        with self._lock:
            if self._timer:
                try:
                    self._timer.cancel()
                except Exception:
                    pass
            self._timer = timer_obj
            self.timer_end_ts = end_ts


def load_config(path="config.ini") -> AppConfig:
    cfgp = configparser.ConfigParser()
    if not cfgp.read(path):
        raise RuntimeError("config.ini not found")

    tg_token = cfgp["TELEGRAM"]["token"].strip()
    allowed_chat_id = int(cfgp["TELEGRAM"]["allowed_chat_id"])
    allow_all_members = cfgp["TELEGRAM"].get("allow_all_members", "no").strip().lower() == "yes"

    app_default_mode = cfgp.get("APP", "default_mode", fallback="manual").strip().lower()
    allow_manual_in_auto = cfgp.get("APP", "allow_manual_commands_in_auto", fallback="no").strip().lower() == "yes"
    if app_default_mode not in ("manual", "auto"):
        app_default_mode = "manual"

    m = cfgp["MQTT"]
    mqtt_broker = m.get("broker", "").strip()
    mqtt_port = int(m.get("port", "1883").strip())
    mqtt_client_id = m.get("client_id", "bashya_telegram_bot").strip()
    mqtt_username = m.get("username", "").strip()
    mqtt_password = m.get("password", "").strip()

    float_upper_topic = m.get("float_upper_topic", "tower/upper").strip()
    float_lower_topic = m.get("float_lower_topic", "tower/lower").strip()

    pump_status_topic = m.get("pump_status_topic", "pump/status/status").strip()
    pump_status_alt_topic = m.get("pump_status_alt_topic", "pump/status").strip()
    pump_source_topic = m.get("pump_source_topic", "pump/status/source").strip()

    pump_mode_topic = m.get("pump_mode_topic", "pump/mode").strip()
    pump_mode_wildcard = m.get("pump_mode_wildcard", "pump/mode/#").strip()

    pump_manual_on_topic = m.get("pump_manual_on_topic", "pump/manual/on").strip()
    pump_manual_off_topic = m.get("pump_manual_off_topic", "pump/manual/off").strip()
    pump_manual_on_payload = m.get("pump_manual_on_payload", "ON").strip()
    pump_manual_off_payload = m.get("pump_manual_off_payload", "OFF").strip()
    publish_retain = m.get("publish_retain", "no").strip().lower() == "yes"

    confirm_timeout_sec = float(m.get("confirm_timeout_sec", "5").strip())
    confirm_poll_sec = float(m.get("confirm_poll_sec", "0.2").strip())

    if not tg_token or tg_token.lower().startswith("встав_") or tg_token in ("TOKEN_HERE", "CHANGE_ME"):
        raise RuntimeError("Заповніть TELEGRAM.token у config.ini")
    if allowed_chat_id == 0:
        raise RuntimeError("Заповніть TELEGRAM.allowed_chat_id у config.ini")
    if not mqtt_broker:
        raise RuntimeError("Заповніть MQTT.broker у config.ini")

    return AppConfig(
        tg_token=tg_token,
        allowed_chat_id=allowed_chat_id,
        allow_all_members=allow_all_members,
        mqtt_broker=mqtt_broker,
        mqtt_port=mqtt_port,
        mqtt_client_id=mqtt_client_id,
        mqtt_username=mqtt_username,
        mqtt_password=mqtt_password,
        float_upper_topic=float_upper_topic,
        float_lower_topic=float_lower_topic,
        pump_status_topic=pump_status_topic,
        pump_status_alt_topic=pump_status_alt_topic,
        pump_source_topic=pump_source_topic,
        pump_mode_topic=pump_mode_topic,
        pump_mode_wildcard=pump_mode_wildcard,
        pump_manual_on_topic=pump_manual_on_topic,
        pump_manual_off_topic=pump_manual_off_topic,
        pump_manual_on_payload=pump_manual_on_payload,
        pump_manual_off_payload=pump_manual_off_payload,
        publish_retain=publish_retain,
        confirm_timeout_sec=confirm_timeout_sec,
        confirm_poll_sec=confirm_poll_sec,
        default_mode=app_default_mode,
        allow_manual_commands_in_auto=allow_manual_in_auto,
    )


def load_state(default_mode):
    if os.path.exists(STATE_FILE):
        try:
            with open(STATE_FILE, "r", encoding="utf-8") as f:
                return json.load(f).get("mode", default_mode)
        except Exception:
            pass
    return default_mode


def save_state(mode):
    try:
        with open(STATE_FILE, "w", encoding="utf-8") as f:
            json.dump({"mode": mode}, f, ensure_ascii=False, indent=2)
    except Exception:
        pass


def is_allowed(update: Update, context: CallbackContext) -> bool:
    cfg = context.bot_data["cfg"]
    chat = update.effective_chat
    user = update.effective_user

    if not chat or chat.id != cfg.allowed_chat_id:
        return False

    if cfg.allow_all_members:
        return True

    try:
        member = context.bot.get_chat_member(chat.id, user.id)
        return member.status in ("administrator", "creator")
    except Exception:
        return False


def logs_text():
    lines = _tail_lines(LOG_FILE, 10)
    if not lines:
        return "🧾 *Останні 10 подій*\n\n(поки що лог порожній)"
    cleaned = []
    for ln in lines:
        ln = ln.rstrip("\n")
        cleaned.append(ln[:240] + ("…" if len(ln) > 240 else ""))
    return "🧾 *Останні 10 подій*\n\n" + "\n".join(cleaned)


def status_text(s):
    timer_line = ""
    if s.get("timer_end_ts"):
        rem = int(s["timer_end_ts"] - time.time())
        if rem > 0:
            timer_line = "⏱ Таймер: *{}* до авто-вимкнення\n".format(_fmt_remaining(rem))

    pump = ""
    if s.get("pump_status") is not None:
        pump += "🚰 Насос: *{}*\n".format(s["pump_status"])
    pump += "⛽ Режим насоса: *{}*\n".format(ua_tower_mode(s.get("tower_mode")))
    if s.get("pump_source") is not None:
        pump += "🧾 Джерело: *{}*\n".format(s["pump_source"])

    return (
        "🧠 Режим насоса: *{bot_mode}*\n"
        "{pump}"
        "🟦 Верхній поплавок: *{upper}*\n"
        "🟩 Нижній поплавок: *{lower}*\n"
        "{timer}"
        "📡 Останнє MQTT: *{last_mqtt}*\n"
        "⚙️ Остання команда: *{last_cmd}*\n"
    ).format(
        bot_mode=ua_bot_mode(s["mode"]),
        pump=pump,
        upper=ua_bool_state(s.get("upper")),
        lower=ua_bool_state(s.get("lower")),
        timer=timer_line,
        last_mqtt=s.get("last_mqtt") or "—",
        last_cmd=s.get("last_cmd") or "—",
    )


def panel_keyboard(s):
    mode = s["mode"]
    manual_btn = "🧑‍🔧 Ручний ✅" if mode == "manual" else "🧑‍🔧 Ручний"
    auto_btn = "🤖 Автоматичний ✅" if mode == "auto" else "🤖 Автоматичний"
    return InlineKeyboardMarkup(
        [
            [InlineKeyboardButton("📊 Статус", callback_data="status")],
            [
                InlineKeyboardButton("🟢 Насос ON", callback_data="on"),
                InlineKeyboardButton("🔴 Насос OFF", callback_data="off"),
            ],
            [InlineKeyboardButton("⏱ Насос на час", callback_data="timed_menu")],
            [
                InlineKeyboardButton(manual_btn, callback_data="manual"),
                InlineKeyboardButton(auto_btn, callback_data="auto"),
            ],
            [
                InlineKeyboardButton("📖 Інструкція", callback_data="help"),
                InlineKeyboardButton("🧾 Логи (10)", callback_data="logs"),
            ],
        ]
    )


def reply_menu_keyboard():
    return ReplyKeyboardMarkup(
        keyboard=[[KeyboardButton(BTN_PANEL), KeyboardButton(BTN_LOGS), KeyboardButton(BTN_HELP)]],
        resize_keyboard=True,
        one_time_keyboard=False,
    )


def timed_keyboard(active=False):
    rows = [
        [
            InlineKeyboardButton("10 хв", callback_data="t_10m"),
            InlineKeyboardButton("20 хв", callback_data="t_20m"),
            InlineKeyboardButton("30 хв", callback_data="t_30m"),
        ],
        [
            InlineKeyboardButton("1 год", callback_data="t_60m"),
            InlineKeyboardButton("1.5 год", callback_data="t_90m"),
            InlineKeyboardButton("2 год", callback_data="t_120m"),
        ],
    ]
    if active:
        rows.append([InlineKeyboardButton("🛑 Скасувати таймер", callback_data="t_cancel")])
    rows.append([InlineKeyboardButton("⬅️ Назад", callback_data="back")])
    return InlineKeyboardMarkup(rows)


class MqttBridge:
    def __init__(self, cfg: AppConfig, state: SharedState):
        self.cfg = cfg
        self.state = state
        self.client = mqtt.Client(client_id=cfg.mqtt_client_id)
        if cfg.mqtt_username:
            self.client.username_pw_set(cfg.mqtt_username, cfg.mqtt_password)
        self.client.on_connect = self.on_connect
        self.client.on_message = self.on_message

        self._thread = threading.Thread(target=self._run, daemon=True)
        self._stop = threading.Event()
        self._thread.start()

    def _run(self):
        while not self._stop.is_set():
            try:
                print("[{}] MQTT: connect {}:{}".format(now(), self.cfg.mqtt_broker, self.cfg.mqtt_port))
                self.client.connect(self.cfg.mqtt_broker, self.cfg.mqtt_port, 60)
                self.client.loop_forever(retry_first_connection=True)
            except Exception as e:
                print("[{}] MQTT error: {} (reconnect in 5s)".format(now(), e))
                time.sleep(5)

    def stop(self):
        self._stop.set()
        try:
            self.client.disconnect()
        except Exception:
            pass

    def on_connect(self, client, userdata, flags, rc):
        client.subscribe(self.cfg.float_upper_topic)
        client.subscribe(self.cfg.float_lower_topic)

        if self.cfg.pump_status_topic:
            client.subscribe(self.cfg.pump_status_topic)
        if self.cfg.pump_status_alt_topic and self.cfg.pump_status_alt_topic != self.cfg.pump_status_topic:
            client.subscribe(self.cfg.pump_status_alt_topic)

        if self.cfg.pump_mode_topic:
            client.subscribe(self.cfg.pump_mode_topic)
        if self.cfg.pump_mode_wildcard and self.cfg.pump_mode_wildcard != self.cfg.pump_mode_topic:
            client.subscribe(self.cfg.pump_mode_wildcard)

        if self.cfg.pump_source_topic:
            client.subscribe(self.cfg.pump_source_topic)

    def on_message(self, client, userdata, msg):
        payload = msg.payload.decode("utf-8", errors="ignore").strip()

        if msg.topic == self.cfg.float_upper_topic:
            self.state.update("upper", payload)
            return
        if msg.topic == self.cfg.float_lower_topic:
            self.state.update("lower", payload)
            return

        if msg.topic == self.cfg.pump_status_topic or msg.topic == self.cfg.pump_status_alt_topic:
            self.state.update("pump_status", payload)
            return

        if self.cfg.pump_mode_topic and (
            msg.topic == self.cfg.pump_mode_topic or msg.topic.startswith(self.cfg.pump_mode_topic + "/")
        ):
            nm = normalize_mode(payload)
            if nm:
                self.state.update("tower_mode", nm)
            return

        if msg.topic == self.cfg.pump_source_topic:
            self.state.update("pump_source", payload)
            return

    def pump_on(self):
        self.client.publish(self.cfg.pump_manual_on_topic, self.cfg.pump_manual_on_payload, retain=self.cfg.publish_retain)

    def pump_off(self):
        self.client.publish(self.cfg.pump_manual_off_topic, self.cfg.pump_manual_off_payload, retain=self.cfg.publish_retain)


def main():
    cfg = load_config()
    state = SharedState(load_state(cfg.default_mode))
    mqttb = MqttBridge(cfg, state)

    updater = Updater(cfg.tg_token, use_context=True)
    bot = updater.bot
    dp = updater.dispatcher

    bot.set_my_commands([BotCommand("start", "Панель керування насосом"), BotCommand("status", "Поточний статус")])

    dp.bot_data["cfg"] = cfg
    dp.bot_data["state"] = state
    dp.bot_data["mqtt"] = mqttb

    def confirm_status_async(desired_norm, chat_id, context_label):
        started = time.time()
        while time.time() - started < cfg.confirm_timeout_sec:
            if state.get_pump_status_norm() == desired_norm:
                bot.send_message(
                    chat_id=chat_id,
                    text="✅ Підтверджено: насос *{}* ({})".format(
                        "УВІМКНЕНО" if desired_norm == "on" else "ВИМКНЕНО", context_label
                    ),
                    parse_mode=ParseMode.MARKDOWN,
                )
                log_system("confirm_ok", extra="{} {}".format(desired_norm, context_label), chat_id=chat_id)
                return
            time.sleep(cfg.confirm_poll_sec)

        cur_raw = state.snapshot().get("pump_status")
        bot.send_message(
            chat_id=chat_id,
            text="⚠️ Не підтверджено за {:.0f}с: очікував *{}*, але статус зараз: *{}* ({})".format(
                cfg.confirm_timeout_sec,
                "ON" if desired_norm == "on" else "OFF",
                cur_raw if cur_raw is not None else "—",
                context_label,
            ),
            parse_mode=ParseMode.MARKDOWN,
        )
        log_system(
            "confirm_timeout", extra="want={} got={} {}".format(desired_norm, cur_raw, context_label), chat_id=chat_id
        )

    def start_confirm(desired_norm, label):
        threading.Thread(target=confirm_status_async, args=(desired_norm, cfg.allowed_chat_id, label), daemon=True).start()

    def send_panel(chat_id, reason):
        bot.send_message(chat_id=chat_id, text="✅ Бот запущено. Нижнє меню активне.", reply_markup=reply_menu_keyboard())
        bot.send_message(
            chat_id=chat_id,
            text="Панель керування насосом:\n\n" + status_text(state.snapshot()),
            reply_markup=panel_keyboard(state.snapshot()),
            parse_mode=ParseMode.MARKDOWN,
        )
        log_system("auto_start_panel", extra=reason, chat_id=chat_id)

    def start(update, context):
        if not is_allowed(update, context):
            return
        log_action("start", update)
        send_panel(update.effective_chat.id, "user_start")

    def status(update, context):
        if not is_allowed(update, context):
            return
        log_action("status", update)
        snap = state.snapshot()
        update.message.reply_text(status_text(snap), reply_markup=panel_keyboard(snap), parse_mode=ParseMode.MARKDOWN)

    def text_menu(update, context):
        if not is_allowed(update, context):
            return
        txt = (update.message.text or "").strip()
        if txt == BTN_PANEL:
            log_action("menu_panel", update)
            send_panel(cfg.allowed_chat_id, "menu")
        elif txt == BTN_LOGS:
            log_action("menu_logs", update)
            update.message.reply_text(logs_text(), parse_mode=ParseMode.MARKDOWN, reply_markup=panel_keyboard(state.snapshot()))
        elif txt == BTN_HELP:
            log_action("menu_help", update)
            update.message.reply_text(HELP_TEXT, parse_mode=ParseMode.MARKDOWN, reply_markup=panel_keyboard(state.snapshot()))

    def blocked_auto(q, update):
        log_action("blocked_auto", update)
        safe_edit(
            q,
            "🤖 Автоматичний режим бота: команди ON/OFF та таймер заборонені.\n\n" + status_text(state.snapshot()),
            parse_mode=ParseMode.MARKDOWN,
            reply_markup=panel_keyboard(state.snapshot()),
        )

    def start_timer(minutes, update, q):
        seconds = int(minutes * 60)
        end_ts = time.time() + seconds

        def timer_off():
            mqttb.pump_off()
            state.set_last_cmd("OFF")
            state.cancel_timer()
            bot.send_message(chat_id=cfg.allowed_chat_id, text="⏱ Таймер завершено: насос автоматично вимкнено ({} хв).".format(minutes))
            log_system("timer_auto_off", extra="{}min".format(minutes), chat_id=cfg.allowed_chat_id)
            start_confirm("off", "таймер завершено")

        t = threading.Timer(seconds, timer_off)
        t.daemon = True
        state.set_timer(t, end_ts)

        mqttb.pump_on()
        state.set_last_cmd("ON")
        t.start()

        log_action("pump_on_timed", update, extra="{}min".format(minutes))
        start_confirm("on", "таймер старт")

        safe_edit(
            q,
            "⏱ Запущено насос на *{}*.\n\n{}".format(_fmt_remaining(seconds), status_text(state.snapshot())),
            parse_mode=ParseMode.MARKDOWN,
            reply_markup=panel_keyboard(state.snapshot()),
        )

    def buttons(update, context):
        q = update.callback_query
        q.answer()
        if not is_allowed(update, context):
            return

        action = q.data

        if action == "help":
            log_action("help", update)
            safe_edit(q, HELP_TEXT, parse_mode=ParseMode.MARKDOWN, reply_markup=panel_keyboard(state.snapshot()))
            return

        if action == "logs":
            log_action("logs", update)
            safe_edit(q, logs_text(), parse_mode=ParseMode.MARKDOWN, reply_markup=panel_keyboard(state.snapshot()))
            return

        if action == "timed_menu":
            log_action("timed_menu", update)
            snap = state.snapshot()
            active = snap.get("timer_end_ts") is not None and snap["timer_end_ts"] > time.time()
            safe_edit(q, "⏱ *Запуск насоса на час*\nОбери період:", parse_mode=ParseMode.MARKDOWN, reply_markup=timed_keyboard(active=active))
            return

        if action == "back":
            log_action("back", update)
            safe_edit(q, status_text(state.snapshot()), parse_mode=ParseMode.MARKDOWN, reply_markup=panel_keyboard(state.snapshot()))
            return

        if action.startswith("t_"):
            if state.snapshot()["mode"] == "auto" and not cfg.allow_manual_commands_in_auto:
                blocked_auto(q, update)
                return

            if action == "t_cancel":
                state.cancel_timer()
                log_action("timer_cancel", update)
                safe_edit(q, "🛑 Таймер скасовано.\n\n" + status_text(state.snapshot()),
                          parse_mode=ParseMode.MARKDOWN, reply_markup=panel_keyboard(state.snapshot()))
                return

            mapping = {"t_10m": 10, "t_20m": 20, "t_30m": 30, "t_60m": 60, "t_90m": 90, "t_120m": 120}
            minutes = mapping.get(action)
            if minutes:
                start_timer(minutes, update, q)
            return

        if action in ("on", "off") and state.snapshot()["mode"] == "auto" and not cfg.allow_manual_commands_in_auto:
            blocked_auto(q, update)
            return

        if action == "on":
            state.cancel_timer()
            mqttb.pump_on()
            state.set_last_cmd("ON")
            log_action("pump_on", update)
            start_confirm("on", "кнопка ON")

        elif action == "off":
            state.cancel_timer()
            mqttb.pump_off()
            state.set_last_cmd("OFF")
            log_action("pump_off", update)
            start_confirm("off", "кнопка OFF")

        elif action == "manual":
            state.set_mode("manual")
            save_state("manual")
            log_action("bot_mode_manual", update)

        elif action == "auto":
            state.set_mode("auto")
            save_state("auto")
            log_action("bot_mode_auto", update)

        snap = state.snapshot()
        safe_edit(q, status_text(snap), parse_mode=ParseMode.MARKDOWN, reply_markup=panel_keyboard(snap))

    dp.add_handler(CommandHandler("start", start))
    dp.add_handler(CommandHandler("status", status))
    dp.add_handler(CallbackQueryHandler(buttons))
    dp.add_handler(MessageHandler(Filters.text & (~Filters.command), text_menu))

    print("[{}] bot started".format(now()))
    send_panel(cfg.allowed_chat_id, "process_start")

    updater.start_polling()
    updater.idle()
    mqttb.stop()


if __name__ == "__main__":
    main()
