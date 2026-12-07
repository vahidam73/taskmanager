import httpx
import pytest
from fastapi.testclient import TestClient
from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.cli import provision
from app.main import create_app
from app.models import Attachment, Comment, Conversation, Feedback, Outbox, RoleAssignment, SystemState, Task, User


def test_private_webhook_workflow(database, settings):
    def bale(request):
        if request.url.path.endswith("/getFile"):
            assert request.url.path == "/bot123:test/getFile"
            return httpx.Response(200, json={"ok": True, "result": {"file_path": "docs/f.pdf"}})
        if request.url.path == "/file/bot123:test/docs/f.pdf":
            return httpx.Response(200, content=b"test file")
        return httpx.Response(200, json={"ok": True, "result": {"message_id": 1}})

    seq = 0
    prefix = "/webhook/" + settings.webhook_secret.get_secret_value()
    with httpx.Client(transport=httpx.MockTransport(bale)) as transport, TestClient(
        create_app(settings, engine=database, client=transport, workers=False)
    ) as client:
        def update(user_id, body=None, *, action=None, document=None, repeat=False, chat_type="private"):
            nonlocal seq
            if not repeat:
                seq += 1
            identity = {"id": user_id, "first_name": f"کاربر {user_id}"}
            message = {"chat": {"id": user_id, "type": chat_type}, "from": identity, "text": body}
            if document:
                message["document"] = document
            payload = {"update_id": seq, "message": message}
            if action:
                payload = {"update_id": seq, "callback_query": {
                    "id": f"2{seq}", "message": message, "from": identity, "data": action,
                }}
            assert client.post(prefix, json=payload).status_code == 200
            with Session(database) as db:
                return db.scalar(select(Outbox).where(Outbox.method == "sendMessage")
                                 .order_by(Outbox.id.desc()).limit(1)).payload

        assert client.get("/health").status_code == 200
        assert client.post("/webhook/invalid", json={"update_id": 1}).status_code == 404
        assert client.post(prefix, json={"update_id": "bad"}).status_code == 400
        update(91, "/start")
        update(92, "/start", chat_type="group")
        with Session(database) as db, db.begin():
            assert db.scalar(select(User).where(User.bale_id == 91)).status == "PENDING"
            assert db.scalar(select(User).where(User.bale_id == 92)) is None
            provision(db, 100, "مالک")
        empty = update(100, action="new")
        assert empty["reply_markup"]["inline_keyboard"][0][0]["callback_data"] == "setup_project"
        update(100, action="setup_project")
        update(100, "سامانه")
        without_centers = update(100, action="new")
        assert without_centers["reply_markup"]["inline_keyboard"][0][0]["callback_data"].startswith("category:")
        update(100, action="menu")
        update(100, "مدیریت مرکز | ۱ | تهران")
        pending = update(200, "/start")
        assert "درخواست عضویت شما ثبت شد" in pending["text"]
        with Session(database) as db:
            notice = next(item for item in db.scalars(select(Outbox).where(Outbox.method == "sendMessage"))
                          if "درخواست عضویت جدید" in item.payload["text"])
            assert notice.payload["chat_id"] == 100
        update(300, "/start")
        update(400, "/start")
        with Session(database) as db:
            ids = {user.bale_id: user.id for user in db.scalars(select(User))}
        update(100, action=f"useraction:{ids[200]}:approve:REPORTER")
        with Session(database) as db:
            welcome = next(item for item in db.scalars(select(Outbox).where(Outbox.method == "sendMessage"))
                           if item.payload["chat_id"] == 200 and "عضویت شما تأیید شد" in item.payload["text"])
            assert welcome.payload["reply_markup"]["inline_keyboard"][0][0]["callback_data"] == "new"
        assert update(200, "/menu")["reply_markup"]["inline_keyboard"][0][0]["callback_data"] == "new"
        update(100, action=f"useraction:{ids[300]}:approve:DEVELOPER")
        update(100, action=f"useraction:{ids[400]}:approve:REPORTER")
        update(100, action=f"useraction:{ids[400]}:grant:DEPUTY")
        reply = update(200, "ثبت فیدبک جدید")
        center = reply["reply_markup"]["inline_keyboard"][0][0]["callback_data"]
        assert center.startswith("center:")
        reply = update(200, action=center)
        category = reply["reply_markup"]["inline_keyboard"][0][0]["callback_data"]
        token = category.split(":")[1]
        update(200, action=category)
        update(200, "خرابی سامانه")
        update(200, "توضیح خطا")
        update(200, document={"file_id": "file1", "file_name": "سند.pdf", "file_size": 9})
        update(200, action=f"preview:{token}")
        assert "F-000001" in update(200, action=f"confirm:{token}")["text"]
        update(200, action=f"confirm:{token}", repeat=True)
        assert "feedback:1" in str(update(200, action="backloglist:feedback:unread:0")["reply_markup"])
        assert "موردی پیدا نشد" in update(200, action="backloglist:feedback:open:0")["text"]
        update(200, action="feedback:1")
        assert "feedback:1" in str(update(200, action="backloglist:feedback:unread:0")["reply_markup"])
        assert "موردی پیدا نشد" in update(200, action="backloglist:feedback:open:0")["text"]
        assert "feedback:1" in str(update(400, action="backloglist:feedback:unread:0")["reply_markup"])
        assert "موردی پیدا نشد" in update(300, action="backloglist:feedback:unread:0")["text"]
        assert "دسترسی ندارید" in update(300, action="feedback:1")["text"]
        assert "دسترسی ندارید" in update(200, action="fs:1:APPROVED")["text"]
        update(400, action="fs:1:UNDER_REVIEW")
        assert "موردی پیدا نشد" in update(200, action="backloglist:feedback:unread:0")["text"]
        assert "feedback:1" in str(update(200, action="backloglist:feedback:open:0")["reply_markup"])
        update(400, action="fs:1:APPROVED")
        update(400, action="note:feedback:1")
        update(400, "یادداشت محرمانه")
        assert "یادداشت محرمانه" not in update(200, action="notes:feedback:1:0")["text"]
        update(400, action="convert:1")
        update(400, action=f"assignee:1:{ids[300]}")
        assert "task:1" in str(update(300, action="backloglist:task:unread:0")["reply_markup"])
        assert "موردی پیدا نشد" in update(300, action="backloglist:task:open:0")["text"]
        task_screen = update(300, action="task:1")
        assert any(button["text"] == "پذیرش و شروع" for row in task_screen["reply_markup"]["inline_keyboard"]
                   for button in row)
        assert "task:1" in str(update(300, action="backloglist:task:unread:0")["reply_markup"])
        assert "موردی پیدا نشد" in update(300, action="backloglist:task:open:0")["text"]
        assert "خرابی سامانه" in update(300, action="feedback:1")["text"]
        assert "دسترسی ندارید" in update(200, action="task:1")["text"]
        update(300, action="ts:1:IN_PROGRESS")
        assert "موردی پیدا نشد" in update(300, action="backloglist:task:unread:0")["text"]
        assert "task:1" in str(update(300, action="backloglist:task:open:0")["reply_markup"])
        update(300, action="ts:1:TESTING")
        assert "تغییر وضعیت مجاز نیست" in update(300, action="ts:1:DONE")["text"]
        update(400, action="ts:1:DONE")
        for actor, kind in ((200, "feedback"), (300, "task")):
            assert f"{kind}:1" in str(update(actor, action=f"backloglist:{kind}:closed:0")["reply_markup"])
        timeline = update(200, action="history:1")["text"]
        assert all(label in timeline for label in ("ثبت فیدبک", "ساخت وظیفه", "واگذاری وظیفه", "آمادهٔ آزمون", "حل شده"))
        assert "کاربر 300" not in timeline
        assert "دسترسی فعال" in update(91, action="history:1")["text"]
        with Session(database) as db:
            feedback = db.scalar(select(Feedback))
            assert feedback.status == "RESOLVED"
            assert feedback.center_id == 1
            assert db.scalar(select(func.count()).select_from(Feedback)) == 1
            task = db.scalar(select(Task))
            assert task.status == "DONE"
            assert task.project_id == feedback.project_id
            assert db.scalar(select(Comment)).internal
            file = db.scalar(select(Attachment))
            assert file.feedback_id == feedback.id
            assert (settings.storage_dir / file.key).read_bytes() == b"test file"
            assert db.get(SystemState, 1).bootstrapped
        update(100, action="manual")
        update(100, "کاربر 200 | تلفنی")
        with Session(database) as db:
            assert db.get(Conversation, ids[100]).data["reporter_id"] == ids[200]
        update(100, action="new_task")
        assert "واگذار شده" in update(100, "سامانه | کاربر 300 | آزمایش | شرح")["text"]
        with Session(database) as db:
            standalone = db.scalar(select(Task).where(Task.feedback_id.is_(None)))
            assert standalone.project_id == 1
            assert standalone.assignee_id == ids[300]


def test_owner_bootstrap_and_role_cardinality(database):
    with Session(database) as db, db.begin():
        provision(db, 10, "مالک")
        member = User(bale_id=20, name="کاربر", status="ACTIVE")
        db.add(member)
        db.flush()
        user_id = member.id
        db.add(RoleAssignment(user_id=1, role="TECH_LEAD"))
    with Session(database) as db, db.begin():
        with pytest.raises(ValueError, match="consumed"):
            provision(db, 20, "کاربر")
    with pytest.raises(IntegrityError), Session(database) as db, db.begin():
        db.add(RoleAssignment(user_id=user_id, role="TECH_LEAD"))
