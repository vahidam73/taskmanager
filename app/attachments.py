from uuid import uuid4

from app.bale import BaleError, FileLimitExceeded
from app.models import Attachment, Outbox, now
from app.services import audit, require


class AttachmentService:
    def __init__(self, settings, bale):
        self.root = settings.storage_dir
        self.limit = settings.attachment_limit
        self.bale = bale

    def save(self, service, media, kind, task=None):
        if task:
            service.task(task.id)
        self.root.mkdir(parents=True, exist_ok=True)
        key = uuid4().hex
        temporary = self.root / (key + ".part")
        try:
            with temporary.open("xb") as output:
                self.bale.download(media, output, self.limit)
            temporary.replace(self.root / key)
        except FileLimitExceeded:
            require(False, "حجم پیوست بیش از حد مجاز است.")
        except BaleError as error:
            if error.code not in {400, 403, 404}:
                raise
            require(False, "دریافت پیوست ممکن نشد. لطفاً آن را دوباره بفرستید.")
        finally:
            temporary.unlink(missing_ok=True)
        attachment = Attachment(key=key, owner_id=service.actor.id, task_id=task.id if task else None,
                                original_name=(media.file_name or {"photo": "تصویر.jpg", "video": "ویدیو.mp4",
                                                                   "document": "پیوست"}[kind])[:180])
        service.db.add(attachment)
        if task:
            task.updated_at = now()
            audit(service.db, service.actor, "attachment_added", task_id=task.id, key=key)
        return key

    def deliver(self, service, key):
        attachment = service.db.get(Attachment, key)
        require(attachment and (attachment.task_id or attachment.feedback_id), "پیوست یافت نشد.")
        if attachment.task_id:
            service.task(attachment.task_id)
        else:
            service.feedback(attachment.feedback_id)
        service.db.add(Outbox(method="attachment", payload={"chat_id": service.actor.bale_id, "key": key}))
        audit(service.db, service.actor, "attachment_requested", key=key)
