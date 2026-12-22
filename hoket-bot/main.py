"""Telegram channel listener for BotHost. One polling process per bot."""
import http.client
import json
import os
import re
import sqlite3
import time
from dataclasses import dataclass, field
from decimal import Decimal, InvalidOperation
from pathlib import Path
from urllib.parse import urlencode


MAX_RATE = Decimal("0.20")
CONTENT = ("text", "photo", "video", "animation", "document", "audio",
           "voice", "video_note", "sticker", "poll", "story")


class Problem(Exception):
    """Only safe, non-secret diagnostics may be passed to the owner."""


@dataclass(frozen=True)
class Settings:
    token: str = field(repr=False)
    key: str = field(repr=False)
    owner: int
    test: bool
    service: int
    channels: dict

    @classmethod
    def load(cls):
        def positive(name, default):
            val = os.getenv(name, str(default)).strip() or str(default)
            if not re.fullmatch(r"[1-9][0-9]{0,17}", val):
                raise Problem(f"Проверь {name}. Нужно целое положительное число.")
            return int(val)

        token = os.getenv("BOT_TOKEN", "").strip()
        if not re.fullmatch(r"[0-9]+:[A-Za-z0-9_-]+", token):
            raise Problem("Укажи токен Telegram в поле Bot Token.")
        key = os.getenv("LOOKSMM_API_KEY", "").strip()
        owner = positive("ADMIN_ID", "") if os.getenv("ADMIN_ID", "").strip() else 0
        mode = os.getenv("DRY_RUN", "true").strip().lower() or "true"
        if mode not in ("true", "false"):
            raise Problem("Допустимы DRY_RUN=true и DRY_RUN=false.")
        if mode == "false" and not (owner and key):
            raise Problem("Для покупок нужны ADMIN_ID и LOOKSMM_API_KEY.")
        return cls(token, key, owner, mode == "true", positive("LOOKSMM_SERVICE_ID", 1999),
                   {"hoketmedia": positive("MEDIA_VIEWS", 40),
                    "hoketshop": positive("SHOP_VIEWS", 450)})


def post(host, path, data, timeout=15):
    # Single HTTPS request. Never follow redirects or replay a timed-out order.
    conn = http.client.HTTPSConnection(host, timeout=timeout)
    try:
        conn.request("POST", path, urlencode(data), {
            "Content-Type": "application/x-www-form-urlencoded",
            "User-Agent": "HoketBot/1.0",
        })
        res = conn.getresponse()
        body = res.read(12_000_001)
        if res.status != 200:
            hint = {
                400: "Проверь параметры и ключ API.",
                401: "Проверь токен.",
                403: "Доступ запрещён.",
                409: "Отключи webhook и оставь один экземпляр бота.",
                429: "Слишком много запросов."
            }.get(res.status, "Проверь доступность сервиса.")
            raise Problem(f"{host} HTTP {res.status}. {hint}")
        return json.loads(body, parse_float=Decimal)
    except (OSError, http.client.HTTPException, ValueError, InvalidOperation) as exc:
        raise Problem(f"{host} — ошибка соединения или ответа ({type(exc).__name__}).") from None
    finally:
        conn.close()


def decimal_value(value):
    try:
        number = Decimal(str(value).strip().replace(",", "."))
        if number.is_finite() and abs(number) < 10**15:
            return number
    except InvalidOperation:
        pass
    raise Problem("Некорректное число в ответе LookSMM.")


@dataclass(frozen=True)
class Offer:
    rate: Decimal
    minimum: int
    maximum: int
    balance: Decimal

    def quote(self, quantity):
        if not self.minimum <= quantity <= self.maximum:
            raise Problem(f"Нужно {quantity}, услуга принимает {self.minimum}–{self.maximum}.")
        cost = self.rate * quantity / 1000
        if self.balance < cost:
            raise Problem(f"Недостаточно средств. Баланс {self.balance} ₽, нужно около {cost} ₽.")
        return cost


class Look:
    def __init__(self, config):
        self.cfg = config

    def call(self, action, **params):
        if not self.cfg.key:
            raise Problem("Добавь LOOKSMM_API_KEY в BotHost.")
        answer = post("looksmm.ru", "/api/v2",
                      dict(key=self.cfg.key, action=action, **params))
        if isinstance(answer, dict) and "error" in answer:
            raise Problem("LookSMM отклонил запрос. Проверь ключ, баланс и доступ к API.")
        return answer

    def offer(self):
        account = self.call("balance")
        if not isinstance(account, dict) or str(account.get("currency")).upper() != "RUB":
            raise Problem("LookSMM не подтвердил валюту RUB. Проверь валюту аккаунта.")
        balance = decimal_value(account.get("balance"))
        services = self.call("services")
        if not isinstance(services, list):
            raise Problem("Не удалось прочитать каталог LookSMM.")
        item = next((s for s in services if isinstance(s, dict)
                     and str(s.get("service")) == str(self.cfg.service)), None)
        if not item:
            raise Problem(f"Услуга №{self.cfg.service} не найдена в API.")
        name = " ".join(str(item.get("name")).lower().split())
        if not (re.fullmatch(r"telegram просмотры на пост \[медленные\]", name)
                or re.fullmatch(r"telegram views (?:on|per) (?:a )?post \[slow\]", name)):
            raise Problem(f"Название услуги №{self.cfg.service} изменилось. Проверь каталог.")
        rate = decimal_value(item.get("rate"))
        if not 0 < rate <= MAX_RATE:
            raise Problem(f"Цена {rate} ₽ за 1000. Разрешено до {MAX_RATE} ₽ включительно.")
        limits = [str(item.get(k)) for k in ("min", "max")]
        if not all(re.fullmatch(r"[0-9]{1,15}", x) for x in limits):
            raise Problem("Нет точных лимитов услуги.")
        return Offer(rate, int(limits[0]), int(limits[1]), balance)

    def order(self, link, quantity):
        if self.cfg.test:
            raise Problem("Покупка отключена.")
        result = self.call("add", service=self.cfg.service, link=link, quantity=quantity)
        if isinstance(result, dict) and re.fullmatch(r"[1-9][0-9]{0,22}", str(result.get("order"))):
            return str(result["order"])
        raise Problem("LookSMM не вернул номер заказа.")


class Bot:
    def __init__(self, cfg, db, now):
        self.cfg, self.db, self.look = cfg, db, Look(cfg)
        db.execute("""CREATE TABLE IF NOT EXISTS posts (
            channel INTEGER, post_key TEXT, link TEXT, quantity INTEGER, outcome TEXT,
            PRIMARY KEY(channel, post_key))""")
        db.execute("CREATE TABLE IF NOT EXISTS settings (k TEXT PRIMARY KEY, v TEXT)")
        self.mode = "ТЕСТ" if cfg.test else "ПОКУПКИ"
        with db:
            if self.get("mode") != self.mode:
                self.put("since", now)
                self.put("mode", self.mode)
            db.execute("UPDATE posts SET outcome=? WHERE outcome=?",
                       ("Прервано. Сверь историю LookSMM.", "В работе"))

    def get(self, key):
        row = self.db.execute("SELECT v FROM settings WHERE k=?", (key,)).fetchone()
        return row[0] if row else ""

    def put(self, key, value):
        self.db.execute("INSERT OR REPLACE INTO settings VALUES (?,?)", (key, str(value)))

    def tg(self, method, **params):
        answer = post("api.telegram.org", f"/bot{self.cfg.token}/{method}", params, 45)
        if not isinstance(answer, dict) or not answer.get("ok") or "result" not in answer:
            raise Problem("Некорректный ответ Telegram.")
        return answer["result"]

    def send(self, chat, text):
        if not chat:
            return
        try:
            self.tg("sendMessage", chat_id=chat, text=text,
                    link_preview_options='{"is_disabled":true}')
        except Problem as exc:
            print("Не удалось отправить сообщение. Открой бота и нажми /start.", exc, flush=True)

    def status(self):
        pause = " · ПАУЗА" if self.get("paused") == "1" else ""
        return f"{self.mode}{pause} · Услуга №{self.cfg.service}"

    def check(self):
        lines = [self.status()]
        try:
            offer = self.look.offer()
            lines.append(f"Баланс {offer.balance} ₽ · {offer.rate} ₽ за 1000")
        except Problem as exc:
            offer = None
            lines.append(str(exc))
        for name, qty in self.cfg.channels.items():
            info = f"@{name} · {qty}"
            try:
                member = self.tg("getChatMember", chat_id="@"+name,
                                 user_id=self.cfg.token.split(":")[0])
                info += " · " + ("бот добавлен" if member["status"] in
                                  ("administrator", "member", "creator") else "добавь бота")
            except Problem:
                info += " · проверь доступ бота к каналу"
            if offer:
                try:
                    info += f" · ≈ {offer.quote(qty)} ₽"
                except Problem as exc:
                    info += f" · {exc}"
            lines.append(info)
        return "\n".join(lines)

    def command(self, message):
        chat = message["chat"]
        if chat["type"] != "private" or chat["id"] != message.get("from", {}).get("id"):
            return
        cmd = message.get("text", "").split("@")[0].strip().lower()
        uid = chat["id"]
        if uid != self.cfg.owner:
            if cmd in ("/id", "/start"):
                self.send(uid, f"Твой Telegram ID — {uid}")
            return
        if cmd in ("/start", "/id", "/help"):
            reply = (f"Твой Telegram ID — {uid}\n{self.status()}\n"
                     "/check — доступ, баланс и цены\n/last — последние посты\n"
                     "/pause — остановить обработку\n/resume — продолжить с новых постов")
        elif cmd == "/check":
            reply = self.check()
        elif cmd == "/last":
            rows = self.db.execute("SELECT link,quantity,outcome FROM posts ORDER BY rowid DESC LIMIT 6")
            reply = "\n\n".join(f"{url} · {qty}\n{state}" for url, qty, state in rows) or "Постов пока нет."
        elif cmd in ("/pause", "/resume"):
            with self.db:
                if cmd == "/resume" and self.get("paused") == "1":
                    self.put("since", int(time.time()))
                self.put("paused", int(cmd == "/pause"))
            reply = self.status()
        else:
            return
        self.send(uid, reply)

    def process_post(self, msg):
        chat = msg["chat"]
        name = (chat.get("username") or "").lower()
        qty = self.cfg.channels.get(name)
        mid = msg.get("message_id", 0)
        if (not qty or chat["type"] != "channel" or mid <= 0
                or not any(k in msg for k in CONTENT)
                or self.get("paused") == "1" or msg["date"] <= int(self.get("since"))):
            return
        unit = "album:" + msg["media_group_id"] if msg.get("media_group_id") else f"post:{mid}"
        link = f"https://t.me/{name}/{mid}"
        # Commit before calling the paid API. A crash must never cause a blind retry.
        with self.db:
            inserted = self.db.execute("INSERT OR IGNORE INTO posts VALUES (?,?,?,?,?)",
                                       (chat["id"], unit, link, qty, "В работе")).rowcount
        if not inserted:
            return
        try:
            cost = self.look.offer().quote(qty)
        except Problem as exc:
            result = f"Заказ не отправлен. {exc}"
        else:
            if self.cfg.test:
                result = f"ТЕСТ · ≈ {cost} ₽. Заказ не отправлен."
            else:
                try:
                    oid = self.look.order(link, qty)
                    result = f"LookSMM принял заказ №{oid} · ≈ {cost} ₽."
                except Problem as exc:
                    result = f"Заказ не подтверждён. {exc} Сверь историю LookSMM. Автоповтора нет."
        with self.db:
            self.db.execute("UPDATE posts SET outcome=? WHERE channel=? AND post_key=?",
                            (result, chat["id"], unit))
        info = f"{link} · {qty} просмотров\n{result}"
        print(info, flush=True)
        self.send(self.cfg.owner, info)

    def handle(self, update):
        if "channel_post" in update:
            self.process_post(update["channel_post"])
        elif "message" in update:
            self.command(update["message"])

    def run(self):
        print(self.status(), flush=True)
        offset = 0
        while True:
            try:
                batch = self.tg("getUpdates", timeout=25, offset=offset,
                                allowed_updates='["message","channel_post"]')
            except Problem as exc:
                print(exc, flush=True)
                time.sleep(10)
                continue
            for update in batch:
                self.handle(update)
                offset = update["update_id"] + 1


if __name__ == "__main__":
    try:
        settings = Settings.load()
    except Problem as error:
        raise SystemExit(str(error))
    directory = Path(__file__).resolve().parent / "data"
    directory.mkdir(exist_ok=True)
    Bot(settings, sqlite3.connect(directory / "hoket.sqlite"), int(time.time())).run()
