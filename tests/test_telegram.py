"""Telegram bot: one panel per chat, edited in place; linking, isolation and
the web's functions."""
import json
import re
import sys
import time

import pytest

import zssk_bulk
import zssk_telegram
import zssk_users
import zssk_web
from zssk_runner import Runner

CSRF_RE = re.compile(r'name="csrf" value="([0-9a-f]+)"')
FAKE_BULK = """\
import json, sys
with open(sys.argv[1], "a") as handle:
    handle.write(json.dumps(sys.argv[2:]) + "\\n")
print("bought: 1  exists: 2")
"""


class FakeAPI:
    """Keeps the chat as Telegram would: messages by id, edits in place."""

    def __init__(self, updates=()):
        self.calls = []
        self.updates = list(updates)
        self.messages = {}            # message_id -> {"chat", "text", "buttons"}
        self.next_id = 1000

    def call(self, method, http_timeout=40, **params):
        self.calls.append((method, params))
        if method == "getUpdates":
            return self.updates
        if method == "sendMessage":
            self.next_id += 1
            self.messages[self.next_id] = self._msg(params)
            return {"message_id": self.next_id}
        if method == "editMessageText":
            mid = params["message_id"]
            if mid not in self.messages:
                raise RuntimeError("editMessageText: message to edit not found")
            self.messages[mid] = self._msg(params)
            return True
        if method == "deleteMessage":
            self.messages.pop(params["message_id"], None)
        return True

    @staticmethod
    def _msg(params):
        rows = (params.get("reply_markup") or {}).get("inline_keyboard", [])
        return {"chat": params["chat_id"], "text": params["text"],
                "buttons": {b["text"]: b["callback_data"] for r in rows for b in r}}

    def count(self, method):
        return sum(1 for m, _ in self.calls if m == method)

    def chat(self, chat):
        return {mid: m for mid, m in self.messages.items() if m["chat"] == chat}

    def panel(self, chat):
        """The newest message in the chat that has buttons."""
        mids = [mid for mid, m in self.chat(chat).items() if m["buttons"]]
        return self.messages[max(mids)] if mids else {"text": "", "buttons": {}}

    def texts(self, chat):
        return "\n".join(m["text"] for m in self.chat(chat).values())


@pytest.fixture
def env(tmp_path):
    fake = tmp_path / "fake_bulk.py"
    fake.write_text(FAKE_BULK)
    calls = tmp_path / "calls.jsonl"
    app = zssk_web.create_app(tmp_path / "etc", tmp_path / "state", runner=Runner(),
                              bulk_argv=[sys.executable, str(fake), str(calls)],
                              fail_delay=0)
    app.config["TESTING"] = True
    web = app.test_client()
    web.get("/setup")
    web.post("/setup", data={"username": "jakub", "password": "tajneheslo1",
                             "password2": "tajneheslo1"})
    app.config["USERS"].add("peter")
    api = FakeAPI()
    bot = zssk_telegram.Bot(app, api)
    return app, web, bot, api, tmp_path, calls


MID = [500]


def msg(chat, text, kind="private", mid=None):
    MID[0] += 1
    mid = mid or MID[0]
    return {"update_id": mid, "message": {"message_id": mid, "text": text,
                                          "chat": {"id": chat, "type": kind}}}


def tap(bot, api, chat, label):
    """Press the button labelled `label` (prefix match) on the current panel."""
    panel_id = max(mid for mid, m in api.chat(chat).items() if m["buttons"])
    buttons = api.messages[panel_id]["buttons"]
    data = next(v for k, v in buttons.items() if k.startswith(label))
    bot.handle_update({"update_id": 9, "callback_query": {
        "id": "q", "data": data,
        "message": {"message_id": panel_id, "chat": {"id": chat, "type": "private"}}}})


def raw_cb(bot, chat, data, message_id=None):
    bot.handle_update({"update_id": 9, "callback_query": {
        "id": "q", "data": data,
        "message": {"message_id": message_id, "chat": {"id": chat, "type": "private"}}}})


def link(bot, uid, chat):
    code = bot.store.new_code(uid)
    bot.handle_update(msg(chat, f"/start {code}"))


def person(tmp_path, uid, email="t@test.sk"):
    zssk_bulk.save_person(zssk_users.person_file(tmp_path / "etc", uid),
                          zssk_bulk.Person("Test", "Tester", email, "1234567"))


def add_route(bot, api, chat, name="Ke-SNV", time_="12:53", days=("Št",)):
    tap(bot, api, chat, "➕ Nový spoj")
    for text in (name, "Košice", "Spišská Nová Ves", time_, "Ex 618"):
        bot.handle_update(msg(chat, text))
    for d in days:
        tap(bot, api, chat, d)
    tap(bot, api, chat, "💾 Hotovo")
    bot.handle_update(msg(chat, "-"))


def routes(tmp_path, uid):
    path = zssk_users.routes_file(tmp_path / "etc", uid)
    return json.loads(path.read_text())["routes"] if path.exists() else []


def wait_idle(app):
    deadline = time.monotonic() + 10
    while app.config["RUNNER"].status()["running"] and time.monotonic() < deadline:
        time.sleep(0.05)
    time.sleep(0.1)


# ---- the panel -------------------------------------------------------------

def test_buttons_edit_one_panel_instead_of_sending_new_messages(env):
    app, web, bot, api, tmp_path, _ = env
    link(bot, "jakub", 100)
    add_route(bot, api, 100)
    sent_before = api.count("sendMessage")
    panel_before = max(mid for mid, m in api.chat(100).items() if m["buttons"])
    tap(bot, api, 100, "✏️ Upraviť")                    # panel shows the route
    tap(bot, api, 100, "« Späť")
    tap(bot, api, 100, "🔁 Automaticky")
    tap(bot, api, 100, "« Späť")
    tap(bot, api, 100, "« Späť")                         # home
    tap(bot, api, 100, "Ke-SNV")                         # route again
    tap(bot, api, 100, "« Späť")
    assert api.count("sendMessage") == sent_before       # nothing new was sent
    assert max(mid for mid, m in api.chat(100).items() if m["buttons"]) == panel_before
    assert "🚆 Moje spoje" in api.panel(100)["text"]


def test_typed_answers_are_deleted_and_the_chat_stays_clean(env):
    app, web, bot, api, tmp_path, _ = env
    link(bot, "jakub", 100)
    add_route(bot, api, 100)
    # only the welcome line and the one panel remain; every typed answer is gone
    remaining = api.chat(100)
    assert len(remaining) == 2
    assert not any(m["text"] in ("Košice", "12:53", "Ex 618") for m in remaining.values())


def test_menu_command_replaces_the_panel_at_the_bottom(env):
    app, web, bot, api, tmp_path, _ = env
    link(bot, "jakub", 100)
    old = max(api.chat(100))
    bot.handle_update(msg(100, "/menu"))
    assert old not in api.messages                       # old panel removed
    assert "🚆 Moje spoje" in api.panel(100)["text"]


def test_a_panel_that_cannot_be_edited_is_sent_again(env):
    app, web, bot, api, tmp_path, _ = env
    link(bot, "jakub", 100)
    raw_cb(bot, 100, "st", message_id=424242)            # unknown (too old) message
    assert "Teraz nič nebeží" in api.panel(100)["text"]


# ---- linking ---------------------------------------------------------------

def test_unlinked_chat_can_only_link(env):
    app, web, bot, api, tmp_path, _ = env
    bot.handle_update(msg(100, "/menu"))
    assert "Prepojiť Telegram" in api.texts(100)
    bot.handle_update(msg(100, "/start zlykod"))
    assert "neplatí" in api.texts(100)
    link(bot, "jakub", 100)
    assert "prepojený s účtom jakub" in api.texts(100)
    assert bot.store.uid_for(100) == "jakub"


def test_code_is_one_time_and_group_chats_are_ignored(env):
    app, web, bot, api, *_ = env
    code = bot.store.new_code("jakub")
    bot.handle_update(msg(100, f"/start {code}"))
    bot.handle_update(msg(200, f"/start {code}"))
    assert bot.store.uid_for(200) is None
    before = len(api.calls)
    bot.handle_update(msg(-5, "/menu", kind="group"))
    assert len(api.calls) == before


def test_unlink(env):
    app, web, bot, api, *_ = env
    link(bot, "jakub", 100)
    bot.handle_update(msg(100, "/odpojit"))
    assert bot.store.uid_for(100) is None


# ---- routes ----------------------------------------------------------------

def test_new_route_wizard_saves_through_the_web_validator(env):
    app, web, bot, api, tmp_path, _ = env
    link(bot, "jakub", 100)
    add_route(bot, api, 100)
    saved = routes(tmp_path, "jakub")
    assert len(saved) == 1
    r = saved[0]
    assert (r["departure"], r["arrival"], r["time"], r["train"]) == \
        ("Košice", "Spišská Nová Ves", "12:53", "Ex 618")
    assert r["weekdays"] == "stv" and r["enabled"] is True
    panel = api.panel(100)
    assert "Spoj pridaný" in panel["text"] and "🛒 Kúpiť lístky" in panel["buttons"]


def test_wizard_rejects_a_bad_time_on_the_same_panel(env):
    app, web, bot, api, tmp_path, _ = env
    link(bot, "jakub", 100)
    tap(bot, api, 100, "➕ Nový spoj")
    for text in ("X", "A", "B", "o druhej"):
        bot.handle_update(msg(100, text))
    assert "HH:MM" in api.panel(100)["text"]
    assert "Názov: X" in api.panel(100)["text"]
    assert routes(tmp_path, "jakub") == []


def test_users_see_only_their_own_routes(env):
    app, web, bot, api, tmp_path, _ = env
    link(bot, "jakub", 100)
    link(bot, "peter", 200)
    add_route(bot, api, 100, name="Jakubov")
    bot.handle_update(msg(200, "/menu"))
    assert "Jakubov" not in api.texts(200)
    assert not any("Jakubov" in b for b in api.panel(200)["buttons"])
    rid = routes(tmp_path, "jakub")[0]["id"]
    raw_cb(bot, 200, f"delok:{rid}")                     # peter cannot touch it
    assert routes(tmp_path, "jakub")


def test_edit_toggle_days_and_delete(env):
    app, web, bot, api, tmp_path, _ = env
    link(bot, "jakub", 100)
    add_route(bot, api, 100)
    tap(bot, api, 100, "✏️ Upraviť")
    tap(bot, api, 100, "Čas")
    bot.handle_update(msg(100, "13:53"))
    assert routes(tmp_path, "jakub")[0]["time"] == "13:53"
    assert "Čas: 13:53" in api.panel(100)["buttons"]
    tap(bot, api, 100, "Dni")
    tap(bot, api, 100, "Po")
    tap(bot, api, 100, "💾 Hotovo")
    assert routes(tmp_path, "jakub")[0]["weekdays"] == "po,stv"
    tap(bot, api, 100, "« Späť")
    tap(bot, api, 100, "⏸ Vypnúť")
    assert routes(tmp_path, "jakub")[0]["enabled"] is False
    assert "vypnutý" in api.panel(100)["text"]
    tap(bot, api, 100, "🗑 Zmazať")
    tap(bot, api, 100, "Áno, zmazať")
    assert routes(tmp_path, "jakub") == []
    assert "zmazaný" in api.panel(100)["text"]


def test_auto_schedule_on_and_off(env):
    app, web, bot, api, tmp_path, _ = env
    link(bot, "jakub", 100)
    add_route(bot, api, 100)
    tap(bot, api, 100, "🔁 Automaticky")
    tap(bot, api, 100, "Št")                             # Po (default) + Št
    tap(bot, api, 100, "⏰ Čas")
    bot.handle_update(msg(100, "07:30"))
    assert "Po, Št o 07:30" in api.panel(100)["text"]
    tap(bot, api, 100, "✅ Uložiť a zapnúť")
    r = routes(tmp_path, "jakub")[0]
    assert r["auto"] == {"weekdays": [0, 3], "time": "07:30"} and r["auto_since"]
    assert "každý pondelok a štvrtok o 07:30" in api.panel(100)["text"]
    tap(bot, api, 100, "🔁 Automaticky")
    tap(bot, api, 100, "⛔ Vypnúť")
    assert routes(tmp_path, "jakub")[0]["auto"] is None


# ---- running ---------------------------------------------------------------

def test_buy_needs_person_then_confirms_and_notifies(env):
    app, web, bot, api, tmp_path, calls = env
    link(bot, "jakub", 100)
    add_route(bot, api, 100)
    tap(bot, api, 100, "🛒 Kúpiť lístky")
    assert "osobné údaje" in api.panel(100)["text"]
    person(tmp_path, "jakub")
    tap(bot, api, 100, "« Menu")
    tap(bot, api, 100, "Ke-SNV")
    tap(bot, api, 100, "🛒 Kúpiť lístky")
    assert "✅ Áno, kúpiť" in api.panel(100)["buttons"]
    assert not calls.exists()                            # nothing before the yes
    tap(bot, api, 100, "✅ Áno, kúpiť")
    assert "Kupujem lístky" in api.panel(100)["text"]
    wait_idle(app)                                       # ends before the bot looks
    argv = json.loads(calls.read_text().splitlines()[0])
    assert "--confirm" in argv
    sent = api.count("sendMessage")
    bot.watch_runner()
    assert api.count("sendMessage") == sent + 1          # one new notice
    notice = api.messages[max(api.chat(100))]
    assert "✅ Hotovo" in notice["text"] and "bought: 1  exists: 2" in notice["text"]
    assert "📊 Detail" in notice["buttons"]
    bot.watch_runner()                                   # reported once only
    assert api.count("sendMessage") == sent + 1


def test_runs_before_the_bot_started_are_not_announced(env):
    app, web, bot, api, tmp_path, _ = env
    link(bot, "jakub", 100)
    app.config["RUNNER"].start([sys.executable, "-c", "pass"], "jakub: test (x)",
                               owner="jakub")
    wait_idle(app)
    fresh = zssk_telegram.Bot(app, api)
    sent = api.count("sendMessage")
    fresh.watch_runner()
    assert api.count("sendMessage") == sent


def test_test_run_is_a_dry_run(env):
    app, web, bot, api, tmp_path, calls = env
    link(bot, "jakub", 100)
    person(tmp_path, "jakub")
    add_route(bot, api, 100)
    tap(bot, api, 100, "🧪 Vyskúšať")
    wait_idle(app)
    assert "--dry-run" in json.loads(calls.read_text().splitlines()[0])


def test_status_and_stop_respect_ownership_and_admin(env):
    app, web, bot, api, tmp_path, _ = env
    link(bot, "jakub", 100)                              # admin
    link(bot, "peter", 200)
    app.config["USERS"].add("anna")
    link(bot, "anna", 400)
    runner = app.config["RUNNER"]
    runner.start([sys.executable, "-c", "import time; time.sleep(30)"],
                 "peter: NÁKUP (x)", owner="peter")
    try:
        bot.handle_update(msg(200, "/stav"))
        assert "Beží: NÁKUP (x)" in api.panel(200)["text"]
        bot.handle_update(msg(400, "/stav"))
        assert "iného používateľa" in api.panel(400)["text"]
        assert "peter" not in api.panel(400)["text"]
        assert not any("Zastaviť" in b for b in api.panel(400)["buttons"])
        raw_cb(bot, 400, "stopxok")
        assert runner.status()["running"]
        bot.handle_update(msg(100, "/stav"))
        assert "používateľa peter" in api.panel(100)["text"]
        tap(bot, api, 100, "⏹ Zastaviť cudzí beh")
        assert "Naozaj" in api.panel(100)["text"]
        tap(bot, api, 100, "Áno, zastaviť")
        wait_idle(app)
        assert not runner.status()["running"]
        assert "zastavený" in api.panel(100)["text"]
    finally:
        runner.stop(grace=2)


def test_busy_runner_is_reported(env):
    app, web, bot, api, tmp_path, _ = env
    link(bot, "jakub", 100)
    person(tmp_path, "jakub")
    add_route(bot, api, 100)
    runner = app.config["RUNNER"]
    runner.start([sys.executable, "-c", "import time; time.sleep(30)"], "x", owner="peter")
    try:
        tap(bot, api, 100, "🧪 Vyskúšať")
        assert "iný nákup" in api.panel(100)["text"]
    finally:
        runner.stop(grace=2)


def test_automatic_run_start_is_announced(env):
    app, web, bot, api, tmp_path, _ = env
    link(bot, "jakub", 100)
    runner = app.config["RUNNER"]
    runner.start([sys.executable, "-c", "import time; time.sleep(30)"],
                 "jakub: AUTOMATICKÝ NÁKUP (ke-snv)", owner="jakub")
    try:
        bot.watch_runner()
        assert "Spustil sa automatický nákup: AUTOMATICKÝ NÁKUP (ke-snv)" in api.texts(100)
    finally:
        runner.stop(grace=2)


# ---- personal data ---------------------------------------------------------

def test_person_flow_saves_and_deletes_the_messages(env):
    app, web, bot, api, tmp_path, _ = env
    link(bot, "jakub", 100)
    tap(bot, api, 100, "👤 Údaje")
    tap(bot, api, 100, "✏️ Upraviť údaje")
    for text in ("Jano", "Novak", "zle", "jano@test.sk", "7654321"):
        bot.handle_update(msg(100, text))
    p = zssk_bulk.load_person(zssk_users.person_file(tmp_path / "etc", "jakub"))
    assert (p.name, p.surname, p.email, p.train_card) == \
        ("Jano", "Novak", "jano@test.sk", "7654321")
    assert "7654321" not in api.texts(100) and "jano@test.sk" not in api.texts(100)
    panel = api.panel(100)["text"]
    assert "Údaje uložené" in panel and "j***@test.sk" in panel


# ---- web side --------------------------------------------------------------

def _csrf(client, path):
    return CSRF_RE.search(client.get(path).get_data(as_text=True)).group(1)


def test_admin_saves_token_and_user_gets_a_link_code(env):
    app, web, bot, api, tmp_path, _ = env
    page = web.get("/settings").get_data(as_text=True)
    assert "nie je zapnutý" in page
    r = web.post("/admin/telegram-token", data={"token": "zle",
                                                "csrf": _csrf(web, "/admin/users")},
                 follow_redirects=True)
    assert "nevyzerá" in r.get_data(as_text=True)
    token = "123456789:" + "A" * 35
    web.post("/admin/telegram-token", data={"token": token,
                                            "csrf": _csrf(web, "/admin/users")})
    assert zssk_telegram.load_token(tmp_path / "etc") == token
    assert oct(zssk_telegram.token_file(tmp_path / "etc").stat().st_mode)[-3:] == "600"
    assert token not in web.get("/admin/users").get_data(as_text=True)

    app.config["TG_BOT_NAME"] = "zssk_test_bot"
    page = web.post("/settings/telegram-link", data={"csrf": _csrf(web, "/settings")},
                    follow_redirects=True).get_data(as_text=True)
    code = re.search(r"/start ([0-9a-f]{8})", page).group(1)
    assert f"https://t.me/zssk_test_bot?start={code}" in page
    bot.handle_update(msg(100, f"/start {code}"))
    assert bot.store.uid_for(100) == "jakub"
    assert "Telegram je prepojený (1 chat)" in web.get("/settings").get_data(as_text=True)
    web.post("/settings/telegram-unlink", data={"csrf": _csrf(web, "/settings")})
    assert bot.store.uid_for(100) is None


def test_non_admin_cannot_set_the_token(env):
    app, web, bot, api, tmp_path, _ = env
    other = app.test_client()
    invite = app.config["USERS"].invite_token("peter")
    other.post("/setup-password/peter", data={"password": "petroveheslo1",
                                              "password2": "petroveheslo1",
                                              "token": invite})
    r = other.post("/admin/telegram-token",
                   data={"token": "123456789:" + "A" * 35,
                         "csrf": _csrf(other, "/settings")})
    assert r.status_code == 403
    assert zssk_telegram.load_token(tmp_path / "etc") == ""


def test_poll_once_passes_telegrams_own_timeout_and_advances_the_offset(env):
    app, web, bot, api, *_ = env
    api.updates = [msg(100, "/spoje", mid=7)]
    assert bot.poll_once(None) == 8
    method, params = api.calls[0]
    assert method == "getUpdates" and params["timeout"] == 25 and "offset" not in params
    api.updates = []
    bot.poll_once(8)
    assert [p for m, p in api.calls if m == "getUpdates"][-1]["offset"] == 8


def test_real_client_keeps_http_and_api_timeouts_apart(monkeypatch):
    seen = {}

    class Resp:
        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

        def read(self):
            return b'{"ok": true, "result": []}'

    def fake_urlopen(request, timeout):
        seen["http"] = timeout
        seen["body"] = json.loads(request.data)
        return Resp()

    monkeypatch.setattr(zssk_telegram.urllib.request, "urlopen", fake_urlopen)
    zssk_telegram.TelegramAPI("1:x").call("getUpdates", http_timeout=40, timeout=25)
    assert seen == {"http": 40, "body": {"timeout": 25}}
