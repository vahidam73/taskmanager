import json
import logging
from datetime import timedelta

from sqlalchemy import select
from sqlalchemy.orm import sessionmaker

from app.attachments import AttachmentService
from app.bale import BaleError
from app.bot import Bot
from app.models import Outbox, ReceivedUpdate, SystemState, User, now
from app.services import AWAITING_NAME, RuleError, Service, send

log = logging.getLogger("bale_bot")


def event(name, **details):
    log.info(json.dumps({"event": name, **details}))


class Runtime:
    def __init__(self, engine, settings, bale):
        self.sessions = sessionmaker(engine)
        self.bale = bale
        self.attachments = AttachmentService(settings, bale)

    def update(self, update):
        callback = update.callback_query
        message = callback.message if callback else update.message
        if not message or message.chat.type != "private":
            return
        sender = callback.sender if callback else message.sender
        if not sender or sender.is_bot or message.chat.id != sender.id:
            return

        with self.sessions.begin() as db:
            state = db.scalar(select(SystemState).where(SystemState.id == 1).with_for_update())
            if db.get(ReceivedUpdate, update.update_id):
                return
            db.add(ReceivedUpdate(id=update.update_id))
            text = (message.text or "").strip() if not callback else ""
            if text.startswith("/start "):
                text = "/start"
            actor = db.scalar(select(User).where(User.bale_id == sender.id))
            if not actor:
                if text in {"/start", "/menu"}:
                    actor = User(bale_id=sender.id, name="", status=AWAITING_NAME)
                    db.add(actor)
                    db.flush()
                else:
                    return
            if callback and not callback.id.startswith("1"):
                db.add(Outbox(method="answerCallbackQuery", payload={"callback_query_id": callback.id}))
            parts = (callback.data or "").split(":") if callback else []
            try:
                with db.begin_nested():
                    bot = Bot(Service(db, actor, state), self.attachments)
                    bot.handle(parts, text, message.attachment() if not callback else None)
            except RuleError as error:
                send(db, sender.id, str(error))
            except (ValueError, IndexError, OverflowError):
                send(db, sender.id, "ورودی نامعتبر است. قالب ورودی را بررسی کنید.")

    def deliver_one(self):
        with self.sessions.begin() as db:
            item = db.scalar(select(Outbox).where(
                Outbox.sent_at.is_(None), Outbox.next_attempt <= now(),
            ).order_by(Outbox.id).limit(1).with_for_update(skip_locked=True))
            if not item:
                return False
            try:
                if item.method == "attachment":
                    self.deliver_attachment(db, item)
                elif item.method == "comment_history":
                    self.deliver_comment_history(db, item)
                else:
                    self.bale.call(item.method, item.payload)
            except (BaleError, OSError) as exc:
                item.attempts += 1
                code = getattr(exc, "code", 0)
                if item.method == "answerCallbackQuery" or code in {400, 403, 404}:
                    event("outbox_permanent_failure", id=item.id, code=code)
                    item.sent_at = now()
                else:
                    wait = max(getattr(exc, "retry_after", 0), min(2 ** min(item.attempts, 10), 900))
                    item.next_attempt = now() + timedelta(seconds=wait)
                    event("outbox_retry", id=item.id, code=code, attempts=item.attempts)
            else:
                item.sent_at = now()
            return True

    def deliver_comment_history(self, db, item):
        payload = item.payload
        actor = db.scalar(select(User).where(User.bale_id == payload["chat_id"]))
        if not actor:
            return
        service = Service(db, actor, db.get(SystemState, 1))
        try:
            heading, history = Bot(service, self.attachments).comment_history(payload["kind"], payload["item_id"])
        except RuleError:
            return
        content = f"{heading}\n\n{history}".encode("utf-8-sig")
        self.bale.call("sendDocument", {"chat_id": str(actor.bale_id), "caption": heading},
                       files={"document": ("comment-history.txt", content, "text/plain; charset=utf-8")})

    def deliver_attachment(self, db, item):
        key = item.payload["key"]
        actor = db.scalar(select(User).where(User.bale_id == item.payload["chat_id"]))
        state = db.get(SystemState, 1)
        if not actor:
            return
        service = Service(db, actor, state)
        try:
            attachment = self.attachments.accessible(service, key, item.payload.get("task_id"))
        except RuleError:
            return
        try:
            with (self.attachments.root / key).open("rb") as source:
                self.bale.call("sendDocument", {"chat_id": str(actor.bale_id)},
                               files={"document": (attachment.original_name, source, "application/octet-stream")})
        except FileNotFoundError:
            send(db, actor.bale_id, "فایل پیوست در فضای ذخیره‌سازی پیدا نشد.")
