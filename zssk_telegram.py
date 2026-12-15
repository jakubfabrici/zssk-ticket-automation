"""Telegram bot with the web UI's functions, one environment per user.

The bot runs as a thread inside zssk-web, so it shares everything the web
shares: the user registry, each user's routes.json and person.txt, the
one-slot Runner (a purchase started from Telegram blocks the buttons on the
web and vice versa) and the weekly scheduler.

Identity: a Telegram chat is linked to exactly one web user. The user asks
for a one-time code in the web UI (Nastavenia, "Prepojiť Telegram") and sends
it to the bot with /start <code>, or opens the deep link the page shows.
Unlinked chats can do nothing but link. Only private chats are served.

Deliberately web-only: the ZSSK konto password (a Telegram chat keeps its
history on Telegram's servers), the pause between purchases, and user
administration. Personal data typed into the bot is deleted from the chat
right after it is saved.

The bot token is entered by an admin in the web UI and kept in
/etc/zssk/telegram.env (0600). No token, no bot: the thread just waits.
"""
from __future__ import annotations

import datetime as dt
import json
import logging
import os
import secrets
import threading
import time
import urllib.error
import urllib.request
from pathlib import Path

import zssk_auto
import zssk_bulk
import zssk_users

log = logging.getLogger("zssk.telegram")

CODE_TTL = dt.timedelta(minutes=15)
WEEKDAY_SHORT = ("Po", "Ut", "St", "Št", "Pi", "So", "Ne")
HELP = ("Všetko ovládaš tlačidlami v tomto paneli. Keď sa stratí, pošli /menu.\n"
        "Heslo do ZSSK konta, pauza medzi nákupmi a správa používateľov sú len "
        "vo webe.")
_STORE_LOCK = threading.Lock()
COMMANDS = [{"command": c, "description": d} for c, d in (
    ("menu", "Moje spoje a ovládanie"), ("stav", "Čo práve beží"),
    ("novy", "Pridať spoj"), ("udaje", "Moje osobné údaje"),
    ("pomoc", "Ako to funguje"), ("odpojit", "Odpojiť tento Telegram"))]


# ---- token and links --------------------------------------------------------

def token_file(etc_dir: Path) -> Path:
    return Path(etc_dir) / "telegram.env"


def load_token(etc_dir: Path) -> str:
    try:
        for line in token_file(etc_dir).read_text(encoding="utf-8").splitlines():
            if line.startswith("TELEGRAM_TOKEN="):
                return line.split("=", 1)[1].strip()
    except OSError:
        pass
    return ""


def save_token(etc_dir: Path, token: str) -> None:
    path = token_file(etc_dir)
    tmp = path.with_suffix(".env.tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as handle:
        handle.write(f"TELEGRAM_TOKEN={token}\n" if token else "")
    tmp.replace(path)


class LinkStore:
    """/etc/zssk/telegram.json: chat links and pending one-time codes."""

    def __init__(self, etc_dir: Path):
        self.path = Path(etc_dir) / "telegram.json"

    def _load(self) -> dict:
        try:
            data = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            data = {}
        data.setdefault("links", {})
        data.setdefault("codes", {})
        return data

    def _save(self, data: dict) -> None:
        tmp = self.path.with_suffix(".json.tmp")
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(json.dumps(data, ensure_ascii=False, indent=2))
        tmp.replace(self.path)

    def new_code(self, uid: str, now: dt.datetime | None = None) -> str:
        now = now or dt.datetime.now(dt.timezone.utc)
        code = secrets.token_hex(4)
        with _STORE_LOCK:
            data = self._load()
            data["codes"] = {c: v for c, v in data["codes"].items()
                             if v.get("uid") != uid
                             and dt.datetime.fromisoformat(v["expires"]) > now}
            data["codes"][code] = {"uid": uid,
                                   "expires": (now + CODE_TTL).isoformat()}
            self._save(data)
        return code

    def redeem(self, code: str, chat_id: int,
               now: dt.datetime | None = None) -> str | None:
        now = now or dt.datetime.now(dt.timezone.utc)
        with _STORE_LOCK:
            data = self._load()
            entry = data["codes"].pop(code.strip(), None)
            if not entry or dt.datetime.fromisoformat(entry["expires"]) <= now:
                self._save(data)
                return None
            data["links"][str(chat_id)] = entry["uid"]
            self._save(data)
            return entry["uid"]

    def uid_for(self, chat_id: int) -> str | None:
        return self._load()["links"].get(str(chat_id))

    def chats_for(self, uid: str) -> list[int]:
        return [int(c) for c, u in self._load()["links"].items() if u == uid]

    def unlink_chat(self, chat_id: int) -> None:
        with _STORE_LOCK:
            data = self._load()
            data["links"].pop(str(chat_id), None)
            self._save(data)

    def unlink_user(self, uid: str) -> None:
        with _STORE_LOCK:
            data = self._load()
            data["links"] = {c: u for c, u in data["links"].items() if u != uid}
            data["codes"] = {c: v for c, v in data["codes"].items()
                             if v.get("uid") != uid}
            self._save(data)


# ---- Telegram HTTP API ------------------------------------------------------

class TelegramAPI:
    def __init__(self, token: str):
        self.base = f"https://api.telegram.org/bot{token}/"

    def call(self, method: str, http_timeout: float = 40, **params):
        body = json.dumps(params).encode("utf-8")
        request = urllib.request.Request(
            self.base + method, data=body,
            headers={"Content-Type": "application/json"})
        try:
            with urllib.request.urlopen(request, timeout=http_timeout) as response:
                payload = json.loads(response.read().decode("utf-8"))
        except urllib.error.HTTPError as exc:
            try:
                payload = json.loads(exc.read().decode("utf-8"))
            except ValueError:
                raise RuntimeError(f"{method}: HTTP {exc.code}") from None
        if not payload.get("ok"):
            raise RuntimeError(f"{method}: {payload.get('description')}")
        return payload.get("result")


# ---- helpers ---------------------------------------------------------------

def _kb(rows) -> dict:
    """Inline keyboard from rows of (text, callback_data)."""
    return {"inline_keyboard": [[{"text": t, "callback_data": d} for t, d in row]
                                for row in rows]}


def _days_text(days) -> str:
    days = tuple(sorted(days))
    if not days or len(days) == 7:
        return "každý deň"
    return ", ".join(WEEKDAY_SHORT[d] for d in days)


def _date_sk(day: dt.date) -> str:
    return f"{day.day}. {day.month}. {day.year}"


def _mask_email(email: str) -> str:
    name, _, domain = email.partition("@")
    return (name[:1] + "***@" + domain) if domain else "***"


class Bot:
    """Handles updates for one bot token. Pure logic plus self.api calls."""

    def __init__(self, app, api, store: LinkStore | None = None):
        import zssk_web            # imported here: zssk_web imports this module
        self.web = zssk_web
        self.app = app
        self.api = api
        self.etc = Path(app.config["ETC_DIR"])
        self.state = Path(app.config["STATE_DIR"])
        self.store = store or LinkStore(self.etc)
        self.conv: dict[int, dict] = {}     # chat_id -> pending input
        self.panels: dict[int, int] = {}    # chat_id -> panel message id
        # Runs that existed before this bot started are not announced.
        self._announced_start = self._announced_end = \
            app.config["RUNNER"].status().get("run_id", 0)

    # -- sending --

    def send(self, chat_id: int, text: str, keyboard=None):
        params = {"chat_id": chat_id, "text": text}
        if keyboard is not None:
            params["reply_markup"] = keyboard
        try:
            return self.api.call("sendMessage", **params)
        except Exception as exc:
            log.warning("sendMessage to %s failed: %s", chat_id, exc)
            return None

    def _delete(self, chat_id: int, message_id: int | None) -> None:
        if message_id is None:
            return
        try:
            self.api.call("deleteMessage", chat_id=chat_id, message_id=message_id)
        except Exception:
            pass

    # -- per-user data --

    def _user(self, uid: str) -> dict:
        return self.app.config["USERS"].get(uid) or {}

    def _cfg(self, uid: str) -> dict:
        path = zssk_users.routes_file(self.etc, uid)
        try:
            return json.loads(path.read_text(encoding="utf-8")) if path.exists() else {}
        except ValueError:
            return {}

    def _routes(self, uid: str) -> list:
        try:
            return zssk_bulk.load_routes(self._cfg(uid))
        except SystemExit:
            return []

    def _route(self, uid: str, rid: str):
        return next((r for r in self._routes(uid) if r.id == rid), None)

    def _raw_route(self, uid: str, rid: str) -> dict | None:
        for raw in self.web.normalized(self._cfg(uid)).get("routes", []):
            if raw.get("id") == rid:
                return raw
        return None

    def _mutate(self, uid: str, fn) -> None:
        path = zssk_users.routes_file(self.etc, uid)
        with self.web.CFG_LOCK:
            cfg = self.web.normalized(self._cfg(uid))
            fn(cfg)
            tmp = path.with_suffix(path.suffix + ".tmp")
            tmp.write_text(json.dumps(cfg, ensure_ascii=False, indent=2),
                           encoding="utf-8")
            tmp.replace(path)

    def _form_from(self, raw: dict) -> dict:
        auto = raw.get("auto")
        try:
            parsed = zssk_auto.parse_auto(auto)
        except ValueError:
            parsed = None
        return {"name": raw.get("name") or raw.get("id", ""),
                "departure": raw.get("departure", ""),
                "arrival": raw.get("arrival", ""), "time": raw.get("time", ""),
                "train": raw.get("train") or "",
                "weekdays": raw.get("weekdays") or "",
                "start": raw.get("start") or "",
                "max": "" if raw.get("max") is None else str(raw["max"]),
                "enabled": "on" if raw.get("enabled", True) else "",
                "auto": "on" if parsed else "",
                "auto_weekdays": ",".join(str(d) for d in (parsed[0] if parsed else ())),
                "auto_time": parsed[1] if parsed else "08:00"}

    def _save_route(self, uid: str, rid: str, changes: dict) -> list[str]:
        """Apply form-level changes to a route through the web's validator."""
        raw = self._raw_route(uid, rid)
        if raw is None:
            return ["Spoj už neexistuje."]
        form = dict(self._form_from(raw), **changes)
        parsed, errors = self.web.parse_route_form(form, set(), editing_id=rid)
        if errors:
            return errors

        def apply(cfg):
            for target in cfg.get("routes", []):
                if target.get("id") == rid:
                    target.update(self.web.stamp_auto_since(parsed, target))
        self._mutate(uid, apply)
        return []

    def _planned(self, uid: str, route) -> list[dt.date]:
        horizon = int(self._cfg(uid).get("horizon_days",
                                         zssk_bulk.BOOKING_HORIZON_DAYS))
        return zssk_bulk.plan_dates(route.trip, dt.date.today(), horizon,
                                    route.start, route.max)

    # -- update entry point --

    def handle_update(self, update: dict) -> None:
        if "callback_query" in update:
            query = update["callback_query"]
            message = query.get("message") or {}
            chat = message.get("chat") or {}
            try:
                self.api.call("answerCallbackQuery", callback_query_id=query["id"])
            except Exception:
                pass
            if chat.get("type") != "private":
                return
            uid = self.store.uid_for(chat["id"])
            if uid and self.app.config["USERS"].exists(uid):
                self.on_callback(chat["id"], uid, query.get("data") or "",
                                 message.get("message_id"))
            return
        message = update.get("message") or {}
        chat = message.get("chat") or {}
        if chat.get("type") != "private" or "text" not in message:
            return
        chat_id, text = chat["id"], message["text"].strip()
        if text.startswith("/start"):
            return self.on_start(chat_id, text[len("/start"):].strip(),
                                 message.get("message_id"))
        uid = self.store.uid_for(chat_id)
        if not uid or not self.app.config["USERS"].exists(uid):
            self.send(chat_id, "Najprv prepoj Telegram so svojím účtom: vo webe "
                               "otvor Nastavenia a klikni na „Prepojiť Telegram“.")
            return
        self.on_text(chat_id, uid, text, message.get("message_id"))

    # -- the panel ---------------------------------------------------------
    #
    # Each chat has one panel message. Buttons edit it in place; typed
    # answers are deleted and the panel moves on. A command (/menu) replaces
    # the panel with a fresh one at the bottom of the chat.

    def panel(self, chat_id: int, text: str, rows, msg_id: int | None = None) -> None:
        markup = _kb(rows)
        msg_id = msg_id or self.panels.get(chat_id)
        if msg_id:
            try:
                self.api.call("editMessageText", chat_id=chat_id, message_id=msg_id,
                              text=text, reply_markup=markup)
                self.panels[chat_id] = msg_id
                return
            except Exception as exc:
                if "not modified" in str(exc):
                    self.panels[chat_id] = msg_id
                    return
        sent = self.send(chat_id, text, markup)
        if sent:
            self.panels[chat_id] = sent.get("message_id")

    def fresh_panel(self, chat_id: int, text: str, rows) -> None:
        """New panel at the bottom; the old one is removed."""
        self._delete(chat_id, self.panels.pop(chat_id, None))
        self.panel(chat_id, text, rows)

    def show(self, chat_id: int, uid: str, view: str, *args, note: str = "",
             fresh: bool = False, msg_id: int | None = None) -> None:
        text, rows = getattr(self, "view_" + view)(uid, *args)
        if note:
            text = note + "\n\n" + text
        if fresh:
            self.fresh_panel(chat_id, text, rows)
        else:
            self.panel(chat_id, text, rows, msg_id)

    # -- linking --

    def on_start(self, chat_id: int, code: str, message_id=None) -> None:
        self._delete(chat_id, message_id)
        if code:
            uid = self.store.redeem(code, chat_id)
            if not uid:
                self.send(chat_id, "Tento kód neplatí alebo už vypršal. Vygeneruj si "
                                   "nový vo webe v Nastaveniach.")
                return
            self.conv.pop(chat_id, None)
            self.send(chat_id, f"Hotovo, Telegram je prepojený s účtom {uid}. 🚆\n"
                               "Všetko ovládaš tlačidlami v paneli nižšie. "
                               "Kedykoľvek ho vyvoláš príkazom /menu.",
                      keyboard={"remove_keyboard": True})
            return self.show(chat_id, uid, "home", fresh=True)
        uid = self.store.uid_for(chat_id)
        if uid:
            return self.show(chat_id, uid, "home", fresh=True)
        self.send(chat_id, "Ahoj! Na prepojenie potrebujem jednorazový kód. Vo webe "
                           "otvor Nastavenia, klikni na „Prepojiť Telegram“ a pošli "
                           "mi /start s tým kódom.")

    # -- typed text --

    def on_text(self, chat_id: int, uid: str, text: str, message_id) -> None:
        if text.startswith("/"):
            self._delete(chat_id, message_id)
            command = text.split()[0].lower().split("@")[0]
            self.conv.pop(chat_id, None)
            if command == "/odpojit":
                self.store.unlink_chat(chat_id)
                self._delete(chat_id, self.panels.pop(chat_id, None))
                self.send(chat_id, "Telegram je odpojený. Znova ho prepojíš kódom z "
                                   "webu.", keyboard={"remove_keyboard": True})
                return
            view = {"/stav": "status", "/stop": "status", "/udaje": "me",
                    "/novy": None}.get(command, "home")
            if command == "/novy":
                return self.begin_new(chat_id, uid, fresh=True)
            if command in ("/pomoc", "/help"):
                return self.show(chat_id, uid, "home", fresh=True, note=HELP)
            return self.show(chat_id, uid, view, fresh=True)
        conv = self.conv.get(chat_id)
        if not conv or conv.get("flow") not in ("new", "edit", "auto_time", "person"):
            # Free text with nothing asked: bring the panel back instead.
            self._delete(chat_id, message_id)
            return self.show(chat_id, uid, "home", fresh=True)
        # Answers never stay in the chat; the panel shows what was taken.
        self._delete(chat_id, message_id)
        getattr(self, "answer_" + conv["flow"])(chat_id, uid, conv, text.strip())

    # -- views: each returns (text, rows of (label, callback)) --

    def view_home(self, uid: str):
        routes = self._routes(uid)
        lines = ["🚆 Moje spoje"]
        status = self.app.config["RUNNER"].status()
        if status["running"] and status.get("owner") == uid:
            lines.append("⏳ Práve beží: " + status["label"].split(": ", 1)[-1])
        if not self.web.person_ready(self.etc, uid):
            lines.append("⚠️ Chýbajú osobné údaje, bez nich sa nedá kupovať.")
        if not routes:
            lines.append("\nZatiaľ nemáš žiadny spoj.")
        rows = [[(self._route_button(r), f"r:{r.id}")] for r in routes]
        rows.append([("➕ Nový spoj", "new")])
        rows.append([("📊 Stav", "st"), ("👤 Údaje", "me")])
        return "\n".join(lines), rows

    def _route_button(self, route) -> str:
        trip = route.trip
        mark = "🔁 " if route.auto and route.enabled else ""
        dot = "" if route.enabled else "⏸ "
        return (f"{dot}{mark}{route.name} · {trip.time} · "
                f"{_days_text(trip.weekdays)}")[:60]

    def view_route(self, uid: str, rid: str):
        route = self._route(uid, rid)
        if not route:
            return self.view_home(uid)
        trip = route.trip
        lines = [f"🚆 {route.name}" + ("" if route.enabled else "  ⏸ vypnutý"),
                 f"{trip.departure} → {trip.arrival}",
                 f"🕐 {trip.time}" + (f" · {trip.train}" if trip.train else ""),
                 f"📅 {_days_text(trip.weekdays)}"
                 + (f", od {_date_sk(route.start)}" if route.start else "")]
        planned = self._planned(uid, route)
        lines.append(f"🎫 V predaji {len(planned)} dní"
                     + (f", najbližší {_date_sk(planned[0])}" if planned else ""))
        if route.auto:
            lines.append("🔁 Automaticky " + zssk_auto.describe(*route.auto))
            entry = zssk_auto.load_state(
                zssk_users.user_state(self.state, uid)).get(route.id) or {}
            if entry.get("last_attempt"):
                _, result = zssk_auto.classify(entry.get("returncode"))
                if entry.get("result") == "skipped":
                    result = "⚠️ Preskočené"
                last = zssk_auto.parse_ts(entry["last_attempt"])
                lines.append(f"   naposledy {last.day}. {last.month}. "
                             f"{last.strftime('%H:%M')}: {result}"
                             + (f" ({entry['summary']})" if entry.get("summary") else ""))
        rows = [[("🛒 Kúpiť lístky", f"buy:{rid}"), ("🧪 Vyskúšať", f"test:{rid}")],
                [("✏️ Upraviť", f"ed:{rid}"), ("🔁 Automaticky", f"au:{rid}")],
                [("⏸ Vypnúť" if route.enabled else "▶️ Zapnúť", f"tog:{rid}"),
                 ("🗑 Zmazať", f"del:{rid}")],
                [("« Späť", "home")]]
        return "\n".join(lines), rows

    def view_buy(self, uid: str, rid: str):
        route = self._route(uid, rid)
        days = self._planned(uid, route)
        listing = ", ".join(f"{d.day}. {d.month}." for d in days) or "žiadny deň"
        text = (f"🛒 Kúpiť lístky: {route.name}\n"
                f"{route.trip.departure} → {route.trip.arrival} o {route.trip.time}\n\n"
                f"Dni ({len(days)}): {listing}\n\n"
                "Dni, na ktoré lístok už máš, ZSSK odmietne.")
        return text, [[("✅ Áno, kúpiť", f"buyok:{rid}"), ("« Späť", f"r:{rid}")]]

    def view_delete(self, uid: str, rid: str):
        route = self._route(uid, rid)
        return (f"🗑 Naozaj zmazať spoj {route.name}?",
                [[("Áno, zmazať", f"delok:{rid}"), ("« Späť", f"r:{rid}")]])

    def view_status(self, uid: str):
        status = self.app.config["RUNNER"].status()
        owner = status.get("owner")
        if not status["running"]:
            if owner == uid and status.get("returncode") is not None:
                _, result = zssk_auto.classify(status["returncode"])
                summary = zssk_auto.summary_line(status["lines"])
                text = (f"📊 Posledný beh: {result}\n"
                        f"{status['label'].split(': ', 1)[-1]}"
                        + (f"\n{summary}" if summary else ""))
            else:
                text = "📊 Teraz nič nebeží. ✅"
            return text, [[("🔄 Obnoviť", "st"), ("« Menu", "home")]]
        if owner == uid:
            tail = "\n".join(line[20:] if line[:4].isdigit() else line
                             for line in status["lines"][-6:])
            text = (f"⏳ Beží: {status['label'].split(': ', 1)[-1]}\n\n"
                    + (tail[-1500:] or "(zatiaľ bez výpisu)"))
            return text, [[("🔄 Obnoviť", "st"), ("⏹ Zastaviť", "stop")],
                          [("« Menu", "home")]]
        if self._user(uid).get("is_admin"):
            return (f"⏳ Prebieha nákup používateľa {owner}.",
                    [[("🔄 Obnoviť", "st"), ("⏹ Zastaviť cudzí beh", "stopx")],
                     [("« Menu", "home")]])
        return ("⏳ Teraz prebieha nákup iného používateľa. Tvoj nákup pôjde, "
                "keď skončí.", [[("🔄 Obnoviť", "st"), ("« Menu", "home")]])

    def view_stopx(self, uid: str):
        owner = self.app.config["RUNNER"].status().get("owner")
        return (f"⏹ Naozaj zastaviť nákup používateľa {owner}?",
                [[("Áno, zastaviť", "stopxok"), ("« Späť", "st")]])

    def view_edit(self, uid: str, rid: str):
        route = self._route(uid, rid)
        trip = route.trip
        values = {"name": route.name, "departure": trip.departure,
                  "arrival": trip.arrival, "time": trip.time,
                  "train": trip.train or "nezáleží",
                  "weekdays": _days_text(trip.weekdays),
                  "start": _date_sk(route.start) if route.start else "od dnes"}
        rows = [[(f"{label}: {values[field]}"[:60], f"ef:{rid}:{field}")]
                for field, label in self.EDIT_FIELDS]
        rows.append([("« Späť", f"r:{rid}")])
        return f"✏️ Upraviť {route.name}\nKlikni na to, čo chceš zmeniť.", rows

    def view_days(self, uid: str, title: str, ctx: str, days, back: str):
        days = set(days)

        def btn(d):
            return ((f"✅{WEEKDAY_SHORT[d]}" if d in days else WEEKDAY_SHORT[d]),
                    f"wd:{ctx}:{d}")
        rows = [[btn(d) for d in range(4)], [btn(d) for d in range(4, 7)],
                [("💾 Hotovo", f"wdok:{ctx}"), ("« Späť", back)]]
        return f"{title}\nVybrané: {_days_text(days)}", rows

    def _auto_view(self, uid: str, route, draft: dict | None):
        rid = route.id
        days, hhmm = (draft["days"], draft["time"]) if draft else \
            (set(route.auto[0]) if route.auto else {0},
             route.auto[1] if route.auto else "08:00")
        status = ("zapnutý: " + zssk_auto.describe(*route.auto)) if route.auto \
            else "vypnutý"
        text = (f"🔁 Automatický nákup: {route.name}\nTeraz {status}.\n\n"
                "V zvolené dni o zvolenom čase sa skúsi kúpiť každý deň tohto spoja "
                "v predaji. Čo už máš, ZSSK odmietne.\n\n"
                f"Nastavenie: {_days_text(days)} o {hhmm}")

        def btn(d):
            return ((f"✅{WEEKDAY_SHORT[d]}" if d in days else WEEKDAY_SHORT[d]),
                    f"ad:{rid}:{d}")
        rows = [[btn(d) for d in range(4)], [btn(d) for d in range(4, 7)],
                [(f"⏰ Čas {hhmm}", f"at:{rid}")],
                [("✅ Uložiť a zapnúť", f"aon:{rid}")]
                + ([("⛔ Vypnúť", f"aoff:{rid}")] if route.auto else []),
                [("« Späť", f"r:{rid}")]]
        return text, rows

    def view_me(self, uid: str):
        try:
            person = zssk_bulk.load_person(zssk_users.person_file(self.etc, uid))
            card = person.train_card
            text = (f"👤 {person.name} {person.surname}\n"
                    f"✉️ {_mask_email(person.email)}\n"
                    f"🎫 Registrácia ***{card[-3:] if len(card) > 3 else ''}")
        except (OSError, ValueError):
            text = "👤 Osobné údaje zatiaľ nemáš vyplnené."
        creds = zssk_bulk.load_credentials(zssk_users.credentials_file(self.etc, uid))
        text += ("\n🔑 ZSSK konto nastavené" if creds else
                 "\n🔑 ZSSK konto nenastavené (nastavíš ho len vo webe)")
        return text, [[("✏️ Upraviť údaje", "pe")], [("« Menu", "home")]]

    def view_prompt(self, uid: str, text: str, back: str = "cancel"):
        return text, [[("✖️ Zrušiť", back)]]

    # -- new route wizard --

    NEW_STEPS = [
        ("name", "Ako sa má spoj volať?\nnapr. Ranný do Košíc"),
        ("departure", "Odkiaľ?\nnapr. Spišská Nová Ves"),
        ("arrival", "Kam?\nnapr. Košice"),
        ("time", "O koľkej odchádza?\nnapr. 12:53"),
        ("train", "Ktorý vlak?\nnapr. Ex 618 Tatran, alebo pošli - ak je to jedno"),
        ("weekdays", None),
        ("start", "Od ktorého dátumu kupovať?\nnapr. 8.11.2026, alebo pošli - "
                  "(od dnes)"),
    ]

    def begin_new(self, chat_id: int, uid: str, fresh: bool = False,
                  msg_id: int | None = None) -> None:
        self.conv[chat_id] = {"flow": "new", "step": 0, "data": {}, "days": set()}
        text, rows = self._new_prompt(0, {})
        if fresh:
            self.fresh_panel(chat_id, text, rows)
        else:
            self.panel(chat_id, text, rows, msg_id)

    def _new_prompt(self, step: int, data: dict, error: str = ""):
        done = [f"{label}: {data[f]}" for f, label in
                (("name", "Názov"), ("departure", "Odkiaľ"), ("arrival", "Kam"),
                 ("time", "Čas"), ("train", "Vlak")) if data.get(f)]
        head = "➕ Nový spoj" + ("\n" + "\n".join(done) if done else "")
        prompt = self.NEW_STEPS[step][1]
        text = head + "\n\n" + (f"⚠️ {error}\n" if error else "") + "👉 " + prompt
        return text, [[("✖️ Zrušiť", "home")]]

    def answer_new(self, chat_id: int, uid: str, conv: dict, text: str) -> None:
        field, _ = self.NEW_STEPS[conv["step"]]
        value = "" if text == "-" else text
        error = ""
        if field == "time" and not self.web.TIME_RE.fullmatch(value):
            error = "Čas zadaj v tvare HH:MM, napr. 07:12."
        elif field in ("name", "departure", "arrival") and not value:
            error = "Toto je povinné."
        elif field == "start" and value:
            try:
                value = zssk_bulk.parse_start_date(value).isoformat()
            except ValueError:
                error = "Dátum zadaj napr. ako 8.11.2026, alebo pošli -."
        if error:
            return self.panel(chat_id, *self._new_prompt(conv["step"], conv["data"], error))
        conv["data"][field] = value
        self._advance_new(chat_id, uid, conv)

    def _advance_new(self, chat_id: int, uid: str, conv: dict) -> None:
        conv["step"] += 1
        if conv["step"] < len(self.NEW_STEPS):
            if self.NEW_STEPS[conv["step"]][0] == "weekdays":
                text, rows = self.view_days(uid, "➕ Nový spoj\n👉 V ktoré dni? "
                                            "Nič nezaškrtnuté = každý deň.",
                                            "new", conv["days"], "home")
                return self.panel(chat_id, text, rows)
            return self.panel(chat_id, *self._new_prompt(conv["step"], conv["data"]))
        data = conv["data"]
        existing = {r.id for r in self._routes(uid)}
        form = {"name": data["name"], "departure": data["departure"],
                "arrival": data["arrival"], "time": data["time"],
                "train": data.get("train", ""),
                "weekdays": ",".join(zssk_bulk.WEEKDAY_CODES[d]
                                     for d in sorted(conv["days"])),
                "start": data.get("start", ""), "max": "", "enabled": "on"}
        parsed, errors = self.web.parse_route_form(form, existing)
        self.conv.pop(chat_id, None)
        if errors:
            return self.show(chat_id, uid, "home",
                             note="⚠️ Spoj sa nepodarilo uložiť: " + " ".join(errors))
        self.web.stamp_auto_since(parsed, None)

        def apply(cfg):
            ids = {r.get("id") for r in cfg.get("routes", [])}
            if parsed["id"] in ids:
                parsed["id"] = self.web._unique_slug(parsed["id"], ids)
            cfg.setdefault("routes", []).append(parsed)
        self._mutate(uid, apply)
        self.show(chat_id, uid, "route", parsed["id"], note="✅ Spoj pridaný.")

    # -- editing --

    EDIT_FIELDS = [("name", "Názov"), ("departure", "Odkiaľ"), ("arrival", "Kam"),
                   ("time", "Čas"), ("train", "Vlak"), ("weekdays", "Dni"),
                   ("start", "Od dátumu")]
    EDIT_HINTS = {"time": "napr. 12:53", "train": "napr. Ex 618, alebo - = nezáleží",
                  "start": "napr. 8.11.2026, alebo - = od dnes"}

    def answer_edit(self, chat_id: int, uid: str, conv: dict, text: str) -> None:
        field, rid = conv["field"], conv["rid"]
        value = "" if text == "-" else text
        if field in ("name", "departure", "arrival", "time") and not value:
            errors = ["Toto pole nemôže byť prázdne."]
        else:
            errors = self._save_route(uid, rid, {field: value})
        if errors:
            label = dict(self.EDIT_FIELDS)[field]
            return self.panel(chat_id, *self.view_prompt(
                uid, f"⚠️ {' '.join(errors)}\n\n👉 Nová hodnota pre „{label}“"
                     f" ({self.EDIT_HINTS.get(field, '')})", f"ed:{rid}"))
        self.conv.pop(chat_id, None)
        self.show(chat_id, uid, "edit", rid, note="✅ Uložené.")

    # -- auto time --

    def answer_auto_time(self, chat_id: int, uid: str, conv: dict, text: str) -> None:
        rid = conv["rid"]
        if not self.web.TIME_RE.fullmatch(text):
            return self.panel(chat_id, *self.view_prompt(
                uid, "⚠️ Čas zadaj v tvare HH:MM.\n\n👉 O koľkej? napr. 08:00",
                f"au:{rid}"))
        draft = conv["draft"]
        draft["time"] = text
        self.conv[chat_id] = {"flow": "auto", "rid": rid, "draft": draft}
        self.panel(chat_id, *self._auto_view(uid, self._route(uid, rid), draft))

    # -- personal data --

    PERSON_STEPS = [("name", "Meno"), ("surname", "Priezvisko"),
                    ("email", "E-mail, kam ti príde lístok"),
                    ("train_card", "Číslo registrácie (ZSSK) so zľavou")]

    def _person_prompt(self, step: int, error: str = ""):
        return (f"👤 Úprava údajov ({step + 1}/4)\nTvoje odpovede z chatu hneď "
                "mažem.\n\n" + (f"⚠️ {error}\n" if error else "")
                + f"👉 {self.PERSON_STEPS[step][1]}?", [[("✖️ Zrušiť", "me")]])

    def answer_person(self, chat_id: int, uid: str, conv: dict, text: str) -> None:
        field, _ = self.PERSON_STEPS[conv["step"]]
        if not text or "#" in text or (field == "email" and "@" not in text):
            error = "E-mail musí obsahovať @." if field == "email" else \
                "Toto nevyzerá správne, skús znova."
            return self.panel(chat_id, *self._person_prompt(conv["step"], error))
        conv["data"][field] = text
        conv["step"] += 1
        if conv["step"] < len(self.PERSON_STEPS):
            return self.panel(chat_id, *self._person_prompt(conv["step"]))
        data = conv["data"]
        zssk_bulk.save_person(zssk_users.person_file(self.etc, uid),
                              zssk_bulk.Person(name=data["name"],
                                               surname=data["surname"],
                                               email=data["email"],
                                               train_card=data["train_card"]))
        self.conv.pop(chat_id, None)
        self.show(chat_id, uid, "me", note="✅ Údaje uložené.")

    # -- buttons --

    def on_callback(self, chat_id: int, uid: str, data: str,
                    msg_id: int | None = None) -> None:
        if msg_id:
            self.panels[chat_id] = msg_id      # the tapped message is the panel
        action, _, rest = data.partition(":")
        rid, _, extra = rest.partition(":")
        show = lambda view, *a, **k: self.show(chat_id, uid, view, *a, **k)  # noqa: E731
        conv = self.conv.get(chat_id) or {}

        simple = {"home": "home", "st": "status", "me": "me", "stopx": "stopx"}
        if action in simple:
            self.conv.pop(chat_id, None)
            return show(simple[action])
        if action == "new":
            return self.begin_new(chat_id, uid)
        if action == "stop":
            return self._stop(chat_id, uid, foreign_ok=False)
        if action == "stopxok":
            return self._stop(chat_id, uid, foreign_ok=True)
        if action == "pe":
            self.conv[chat_id] = {"flow": "person", "step": 0, "data": {}}
            return self.panel(chat_id, *self._person_prompt(0))
        if action in ("wd", "wdok"):
            return self.on_days(chat_id, uid, action, rid, extra)

        route = self._route(uid, rid) if rid else None
        if rid and route is None:
            return show("home", note="Ten spoj už neexistuje.")
        if action == "r":
            self.conv.pop(chat_id, None)
            return show("route", rid)
        if action == "buy":
            if not self.web.person_ready(self.etc, uid):
                return show("me", note="⚠️ Najprv doplň osobné údaje.")
            return show("buy", rid)
        if action in ("buyok", "test"):
            return self._run(chat_id, uid, route, "confirm" if action == "buyok"
                             else "dry-run")
        if action == "tog":
            def apply(cfg):
                for raw in cfg.get("routes", []):
                    if raw.get("id") == rid:
                        raw["enabled"] = not raw.get("enabled", True)
            self._mutate(uid, apply)
            return show("route", rid)
        if action == "del":
            return show("delete", rid)
        if action == "delok":
            self._mutate(uid, lambda cfg: cfg.__setitem__(
                "routes", [r for r in cfg.get("routes", []) if r.get("id") != rid]))
            return show("home", note=f"🗑 Spoj {route.name} zmazaný.")
        if action == "ed":
            self.conv.pop(chat_id, None)
            return show("edit", rid)
        if action == "ef":
            if extra == "weekdays":
                self.conv[chat_id] = {"flow": "edit_days", "rid": rid,
                                      "days": set(route.trip.weekdays)}
                return self.panel(chat_id, *self.view_days(
                    uid, f"✏️ Dni pre {route.name}\nNič nezaškrtnuté = každý deň.",
                    f"e{rid}", route.trip.weekdays, f"ed:{rid}"))
            label = dict(self.EDIT_FIELDS).get(extra)
            if not label:
                return
            self.conv[chat_id] = {"flow": "edit", "rid": rid, "field": extra}
            hint = self.EDIT_HINTS.get(extra)
            return self.panel(chat_id, *self.view_prompt(
                uid, f"✏️ {route.name}\n\n👉 Pošli novú hodnotu pre „{label}“"
                     + (f" ({hint})" if hint else ""), f"ed:{rid}"))
        if action == "au":
            draft = conv.get("draft") if conv.get("flow") in ("auto", "auto_time") \
                and conv.get("rid") == rid else None
            if draft is None:
                days, hhmm = route.auto if route.auto else ((0,), "08:00")
                draft = {"days": set(days), "time": hhmm}
            self.conv[chat_id] = {"flow": "auto", "rid": rid, "draft": draft}
            return self.panel(chat_id, *self._auto_view(uid, route, draft))
        if action == "ad":
            if conv.get("flow") != "auto" or conv.get("rid") != rid \
                    or not extra.isdigit() or not 0 <= int(extra) <= 6:
                return
            conv["draft"]["days"] ^= {int(extra)}
            return self.panel(chat_id, *self._auto_view(uid, route, conv["draft"]))
        if action == "at":
            draft = conv.get("draft") or {"days": {0}, "time": "08:00"}
            self.conv[chat_id] = {"flow": "auto_time", "rid": rid, "draft": draft}
            return self.panel(chat_id, *self.view_prompt(
                uid, "⏰ O koľkej sa má automatický nákup spustiť?\n\n👉 Pošli čas, "
                     "napr. 08:00", f"au:{rid}"))
        if action == "aon":
            draft = conv.get("draft") if conv.get("rid") == rid else None
            days = sorted((draft or {}).get("days") or ())
            if not days:
                return self.panel(chat_id, *self._auto_view(
                    uid, route, draft or {"days": set(), "time": "08:00"}))
            errors = self._save_route(uid, rid, {
                "auto": "on", "auto_weekdays": ",".join(map(str, days)),
                "auto_time": draft["time"]})
            self.conv.pop(chat_id, None)
            if errors:
                return show("route", rid, note="⚠️ " + " ".join(errors))
            route = self._route(uid, rid)
            note = "🔁 Automatický nákup zapnutý." + (
                "" if route.enabled else " ⚠️ Spoj je ale vypnutý, zapni ho.")
            return show("route", rid, note=note)
        if action == "aoff":
            errors = self._save_route(uid, rid, {"auto": ""})
            self.conv.pop(chat_id, None)
            return show("route", rid, note="⚠️ " + " ".join(errors) if errors
                        else "Automatický nákup vypnutý.")

    def on_days(self, chat_id: int, uid: str, action: str, ctx: str, day: str) -> None:
        conv = self.conv.get(chat_id)
        if ctx == "new":
            if not conv or conv.get("flow") != "new":
                return
            title, back = "➕ Nový spoj\n👉 V ktoré dni? Nič nezaškrtnuté = každý deň.", "home"
        elif ctx.startswith("e"):
            if not conv or conv.get("flow") != "edit_days" or conv["rid"] != ctx[1:]:
                return
            title, back = "✏️ Dni spoja\nNič nezaškrtnuté = každý deň.", f"ed:{ctx[1:]}"
        else:
            return
        if action == "wd":
            if not day.isdigit() or not 0 <= int(day) <= 6:
                return
            conv["days"] ^= {int(day)}
            return self.panel(chat_id, *self.view_days(uid, title, ctx, conv["days"], back))
        if ctx == "new":
            return self._advance_new(chat_id, uid, conv)
        rid = ctx[1:]
        codes = ",".join(zssk_bulk.WEEKDAY_CODES[d] for d in sorted(conv["days"]))
        errors = self._save_route(uid, rid, {"weekdays": codes})
        self.conv.pop(chat_id, None)
        self.show(chat_id, uid, "edit", rid,
                  note="⚠️ " + " ".join(errors) if errors else "✅ Uložené.")

    # -- running --

    def _run(self, chat_id: int, uid: str, route, mode: str) -> None:
        if not self.web.person_ready(self.etc, uid):
            return self.show(chat_id, uid, "me", note="⚠️ Najprv doplň osobné údaje.")
        argv = self.web.bulk_argv(self.app, uid, route.id, mode)
        label = f"{uid}: {'NÁKUP' if mode == 'confirm' else 'test'} ({route.id})"
        try:
            self.app.config["RUNNER"].start(argv, label, owner=uid)
        except self.web.RunnerBusy:
            return self.show(chat_id, uid, "route", route.id,
                             note="⏳ Práve prebieha iný nákup, skús o chvíľu.")
        note = ("🛒 Kupujem lístky." if mode == "confirm"
                else "🧪 Skúšam nákup, nič sa nekúpi.") + \
            " Keď skončím, dám vedieť správou."
        self.show(chat_id, uid, "status", note=note)

    def _stop(self, chat_id: int, uid: str, foreign_ok: bool) -> None:
        runner = self.app.config["RUNNER"]
        status = runner.status()
        owner = status.get("owner")
        if status["running"] and owner and owner != uid:
            if not self._user(uid).get("is_admin"):
                return self.show(chat_id, uid, "status",
                                 note="Beží nákup iného používateľa, nemôžeš ho zastaviť.")
            if not foreign_ok:
                return self.show(chat_id, uid, "stopx")
        if status["running"]:
            runner.stop()
            note = (f"⏹ Beh používateľa {owner} zastavený." if owner and owner != uid
                    else "⏹ Beh zastavený.")
        else:
            note = "Nič nebeží."
        self.show(chat_id, uid, "status", note=note)

    # -- notifications --

    def watch_runner(self) -> None:
        """Tell the run's owner when a run ends (button, bot or schedule).

        Runs are told apart by the Runner's run_id, so a run that starts and
        ends between two checks is still reported, and each run only once.
        """
        status = self.app.config["RUNNER"].status()
        run_id = status.get("run_id", 0)
        owner = status.get("owner")
        label = status.get("label") or ""
        if run_id > self._announced_start:
            self._announced_start = run_id
            if "AUTOMATICKÝ" in label and status["running"]:
                for chat in self.store.chats_for(owner or ""):
                    self.send(chat, "🔁 Spustil sa automatický nákup: "
                              + label.split(": ", 1)[-1],
                              _kb([[("📊 Sledovať", "st")]]))
        if status["running"] or status.get("returncode") is None \
                or run_id <= self._announced_end:
            return
        self._announced_end = run_id
        if not owner:
            return
        _, result = zssk_auto.classify(status["returncode"])
        summary = zssk_auto.summary_line(status["lines"])
        what = label.split(": ", 1)[-1]
        for chat in self.store.chats_for(owner):
            self.send(chat, f"{result}: {what}"
                      + (f"\n{summary}" if summary else ""),
                      _kb([[("📊 Detail", "st"), ("📋 Menu", "home")]]))

    # -- long polling --

    def poll_once(self, offset: int | None) -> int | None:
        params = {"timeout": 25, "allowed_updates": ["message", "callback_query"]}
        if offset is not None:
            params["offset"] = offset
        updates = self.api.call("getUpdates", http_timeout=40, **params) or []
        for update in updates:
            offset = update["update_id"] + 1
            try:
                self.handle_update(update)
            except Exception:
                log.exception("update %s failed", update.get("update_id"))
        return offset


def start_bot(app, interval: float = 3.0) -> threading.Thread:
    """Long-polling thread plus a run-end notification thread.

    Both pick up a token saved later in the web UI, or a changed one, without
    a restart. The notifier runs apart because getUpdates blocks for up to
    25 s and a finished purchase should not wait for it.
    """
    holder = {"token": "", "bot": None}
    lock = threading.Lock()

    def current_bot():
        token = load_token(app.config["ETC_DIR"])
        with lock:
            if token != holder["token"]:
                holder["token"] = token
                holder["bot"] = Bot(app, TelegramAPI(token)) if token else None
                if token:
                    log.warning("telegram bot started")
                    try:
                        holder["bot"].api.call("setMyCommands", http_timeout=15,
                                               commands=COMMANDS)
                    except Exception as exc:
                        log.warning("setMyCommands: %s", exc)
            return holder["bot"]

    def poller():
        offset, bot_seen = None, None
        while True:
            try:
                bot = current_bot()
                if bot is not bot_seen:
                    offset, bot_seen = None, bot
                if not bot:
                    time.sleep(10)
                    continue
                offset = bot.poll_once(offset)
            except Exception as exc:
                log.warning("telegram poll: %s", exc)
                time.sleep(10)

    def notifier():
        while True:
            time.sleep(interval)
            try:
                bot = current_bot()
                if bot:
                    bot.watch_runner()
            except Exception as exc:
                log.warning("telegram notify: %s", exc)

    threading.Thread(target=notifier, name="zssk-telegram-notify", daemon=True).start()
    thread = threading.Thread(target=poller, name="zssk-telegram", daemon=True)
    thread.start()
    return thread
