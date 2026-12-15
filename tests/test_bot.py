from datetime import timedelta

import httpx
import pytest
from fastapi.testclient import TestClient
from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.cli import provision
from app.bot import backlog_period
from app.main import create_app
from app.models import Attachment, Audit, Comment, Conversation, Feedback, Outbox, RoleAssignment, SystemState, Task, User, now


def test_private_webhook_workflow(database, settings):
    sent_documents = []

    def bale(request):
        if request.url.path.endswith("/getFile"):
            assert request.url.path == "/bot123:test/getFile"
            return httpx.Response(200, json={"ok": True, "result": {"file_path": "docs/f.pdf"}})
        if request.url.path == "/file/bot123:test/docs/f.pdf":
            return httpx.Response(200, content=b"test file")
        if request.url.path.endswith("/sendDocument"):
            sent_documents.append(request.read())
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
            assert db.scalar(select(User).where(User.bale_id == 91)).status == "AWAITING_NAME"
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
        prompt = update(200, "/start")
        assert "نام و نام خانوادگی" in prompt["text"]
        assert "نام و نام خانوادگی" in update(200, "محمد")["text"]
        with Session(database) as db:
            reporter = db.scalar(select(User).where(User.bale_id == 200))
            assert reporter.status == "AWAITING_NAME" and reporter.name == ""
            incomplete_id = reporter.id
        assert "دسترسی ندارید" in update(100, action=f"useraction:{incomplete_id}:approve:REPORTER")["text"]
        pending = update(200, "محمد احمدی")
        assert "درخواست عضویت شما ثبت شد" in pending["text"]
        with Session(database) as db:
            notice = next(item for item in db.scalars(select(Outbox).where(Outbox.method == "sendMessage"))
                          if "درخواست عضویت جدید" in item.payload["text"])
            assert notice.payload["chat_id"] == 100
            assert "محمد احمدی" in notice.payload["text"]
        update(300, "/start")
        update(300, "وحید رضایی")
        update(400, "/start")
        update(400, "مریم محمدی")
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
        choice = update(200, "توضیح خطا")
        assert all(action in str(choice["reply_markup"]) for action in (f"addfiles:{token}", f"nofiles:{token}"))
        upload_prompt = update(200, action=f"addfiles:{token}")
        assert f"confirm:{token}" not in str(upload_prompt["reply_markup"])
        update(200, document={"file_id": "file1", "file_name": "سند.pdf", "file_size": 9})
        assert "resume_draft" in str(update(200, "/menu")["reply_markup"])
        resumed = update(200, action="resume_draft")
        assert f"finishfiles:{token}" in str(resumed["reply_markup"])
        preview = update(200, action=f"finishfiles:{token}")
        assert "سند.pdf" in preview["text"]
        with Session(database) as db:
            assert db.scalar(select(func.count()).select_from(Feedback)) == 0
        confirmation = update(200, action=f"confirm:{token}")["text"]
        assert all(text in confirmation for text in ("F-000001", "پروژه: سامانه", "پیوست: دارد", "نظر فنی: ندارد"))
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
        source_files = update(300, action="attachments:task:1:0")["reply_markup"]["inline_keyboard"]
        source_file = source_files[0][0]["callback_data"]
        assert source_file.startswith("file:") and source_file.endswith(":1")
        assert "دسترسی ندارید" in update(200, action=source_file)["text"]
        assert "در صف" in update(300, action=source_file)["text"]
        with Session(database) as db:
            file_message = db.scalars(select(Outbox).where(Outbox.method == "attachment")).one()
            client.app.state.runtime.deliver_attachment(db, file_message)
        assert len(sent_documents) == 1 and b"test file" in sent_documents.pop()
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
        update(300, action="upload:1")
        update(300, document={"file_id": "file1", "file_name": "سند.pdf", "file_size": 9})
        assert "موردی پیدا نشد" in update(300, action="backloglist:task:unread:0")["text"]
        assert "task:1" in str(update(300, action="backloglist:task:open:0")["reply_markup"])
        update(300, action="ts:1:TESTING")
        assert "تغییر وضعیت مجاز نیست" in update(400, action="ts:1:READY_FOR_APPROVAL")["text"]
        selection = update(400, action="assign:1:0")
        assert f"assignee:1:{ids[200]}" in str(selection["reply_markup"])
        update(400, action=f"assignee:1:{ids[200]}")
        tester_screen = update(200, action="task:1")
        buttons = {button["text"] for row in tester_screen["reply_markup"]["inline_keyboard"] for button in row}
        assert {"تأیید تست", "نیازمند اصلاح"} <= buttons
        menu = update(200, "/menu")
        assert "mytasks:0" in str(menu["reply_markup"])
        assert "testqueue:mine:0" not in str(menu["reply_markup"])
        assert "task:1" in str(update(200, action="mytasks:0")["reply_markup"])
        assert "موردی پیدا نشد" in update(300, action="mytasks:0")["text"]
        assert "task:1" in str(update(400, action="testqueue:testing:0")["reply_markup"])
        assert "موردی پیدا نشد" in update(400, action="testqueue:approval:0")["text"]
        assert "تغییر وضعیت مجاز نیست" in update(400, action="ts:1:READY_FOR_APPROVAL")["text"]
        update(200, action="ts:1:CHANGES_REQUESTED")
        assert "نیازمند اصلاح" in update(200, "ورود هنوز خطا دارد.")["text"]
        assert "task:1" in str(update(300, action="mytasks:0")["reply_markup"])
        assert "موردی پیدا نشد" in update(200, action="mytasks:0")["text"]
        update(300, action="ts:1:IN_PROGRESS")
        update(300, action="ts:1:TESTING")
        update(400, action=f"assignee:1:{ids[200]}")
        assert "تغییر وضعیت مجاز نیست" in update(300, action="ts:1:DONE")["text"]
        update(200, action="ts:1:READY_FOR_APPROVAL")
        assert "موردی پیدا نشد" in update(400, action="testqueue:approval:0")["text"]
        assert "آمادهٔ تأیید نهایی" in update(200, "ورود با حساب آزمایشی موفق بود.")["text"]
        history = update(400, action="notes:task:1")["text"]
        assert history.count("محمد احمدی") == 2
        assert history.index("ورود هنوز خطا دارد.") < history.index("ورود با حساب آزمایشی موفق بود.")
        assert "موردی پیدا نشد" in update(400, action="testqueue:testing:0")["text"]
        assert "task:1" in str(update(400, action="testqueue:approval:0")["reply_markup"])
        assert "تغییر وضعیت مجاز نیست" in update(200, action="ts:1:DONE")["text"]
        update(400, action="ts:1:DONE")
        assert "موردی پیدا نشد" in update(400, action="testqueue:approval:0")["text"]
        for actor, kind in ((200, "feedback"), (300, "task")):
            assert f"{kind}:1" in str(update(actor, action=f"backloglist:{kind}:closed:0")["reply_markup"])
        timeline = update(200, action="history:1")["text"]
        assert all(label in timeline for label in ("ثبت فیدبک", "ساخت وظیفه", "واگذاری وظیفه", "آمادهٔ تست", "حل شده"))
        assert "وحید رضایی" not in timeline
        assert "نام و نام خانوادگی" in update(91, action="history:1")["text"]
        with Session(database) as db:
            feedback = db.scalar(select(Feedback))
            assert feedback.status == "RESOLVED"
            assert feedback.center_id == 1
            assert db.scalar(select(func.count()).select_from(Feedback)) == 1
            task = db.scalar(select(Task))
            assert task.status == "DONE"
            assert task.project_id == feedback.project_id
            assert db.scalar(select(Comment).where(Comment.feedback_id == feedback.id)).internal
            assert db.scalar(select(Comment).where(Comment.body == "ورود با حساب آزمایشی موفق بود.")).author_id == ids[200]
            file = db.scalar(select(Attachment).where(Attachment.feedback_id == feedback.id))
            assert file.feedback_id == feedback.id
            assert (settings.storage_dir / file.key).read_bytes() == b"test file"
            assert db.get(SystemState, 1).bootstrapped
            notices = [row.payload["text"] for row in db.scalars(select(Outbox).where(Outbox.method == "sendMessage"))]
            assert any(all(fragment in notice for fragment in (
                "به شما واگذار شد", "پروژه: سامانه", "پیوست: دارد", "نظر فنی: ندارد"
            )) for notice in notices)
            assert any(all(fragment in notice for fragment in (
                "به وضعیت «آمادهٔ تأیید نهایی» رسید", "پروژه: سامانه", "پیوست: دارد", "نظر فنی: دارد"
            )) for notice in notices)
        update(100, action="manual")
        update(100, "محمد احمدی | تلفنی")
        with Session(database) as db:
            assert db.get(Conversation, ids[100]).data["reporter_id"] == ids[200]
        update(100, action="new_task")
        assert "واگذار شده" in update(100, "سامانه | وحید رضایی | آزمایش | شرح")["text"]
        with Session(database) as db:
            standalone = db.scalar(select(Task).where(Task.feedback_id.is_(None)))
            assert standalone.project_id == 1
            assert standalone.assignee_id == ids[300]
        for heading in ("نظر اول", "نظر دوم", "نظر سوم"):
            update(400, action="note:task:1")
            update(400, heading + " " + "متن " * 390)
        update(400, action="notes:task:1")
        with Session(database) as db:
            export = db.scalars(select(Outbox).where(Outbox.method == "comment_history")).one()
            client.app.state.runtime.deliver_comment_history(db, export)
        assert len(sent_documents) == 1
        document = sent_documents[0]
        assert b"comment-history.txt" in document
        assert document.index("نظر اول".encode()) < document.index("نظر سوم".encode())
        assert "مریم محمدی".encode() in document
        new = update(200, action="new")
        center = new["reply_markup"]["inline_keyboard"][0][0]["callback_data"]
        new_token = center.split(":")[1]
        update(200, action=center)
        update(200, action=f"category:{new_token}:OTHER")
        update(200, "بدون شرح و فایل")
        update(200, action=f"skipdesc:{new_token}")
        no_files = update(200, action=f"nofiles:{new_token}")["text"]
        assert "توضیح: ندارد" in no_files and "پیوست‌ها:\nندارد" in no_files
        assert "F-000002" in update(200, action=f"confirm:{new_token}")["text"]
        with Session(database) as db:
            assert db.get(Feedback, 2).description == ""
        update(100, "مدیریت پروژه | فروش")
        start, end = backlog_period(1404, 1)
        with Session(database) as db, db.begin():
            db.get(Feedback, 2).created_at = start
            db.get(Task, 1).created_at = end - timedelta(microseconds=1)
        menu = update(200, "/menu")
        assert "myreports" in str(menu["reply_markup"])
        assert "mrlist:feedback:0:0:0:0" in str(update(200, action="myreports")["reply_markup"])
        backlog = update(200, action="backloglist:feedback:unread:0")["reply_markup"]
        assert "mrprojects" not in str(backlog)
        assert "محمد احمدی" in str(backlog)
        assert "ثبت‌کننده: محمد احمدی" in update(400, action="feedback:2")["text"]
        assert "موردی پیدا نشد" in update(400, action="mrlist:feedback:0:0:0:0")["text"]
        projects = update(200, action="mrprojects:feedback:0:0:0")
        assert "سامانه" in str(projects["reply_markup"])
        project = update(200, action="mrproject:feedback:0:0:1")
        assert "سامانه" in project["text"] and "feedback:2" in str(project["reply_markup"])
        years = update(200, action="mryears:feedback:1:0")
        assert "mrmonths:feedback:1:1404" in str(years["reply_markup"])
        months = update(200, action="mrmonths:feedback:1:1404")
        assert "فروردین" in str(months["reply_markup"])
        assert "feedback:2" in str(update(200, action="mrlist:feedback:1:1404:1:0")["reply_markup"])
        assert "موردی پیدا نشد" in update(200, action="mrlist:feedback:2:1404:1:0")["text"]
        assert "موردی پیدا نشد" in update(200, action="mrlist:feedback:1:1403:0:0")["text"]
        assert "task:1" in str(update(300, action="mrlist:task:1:1404:1:0")["reply_markup"])
        assert "موردی پیدا نشد" in update(300, action="mrlist:task:1:1404:2:0")["text"]
        assert "موردی پیدا نشد" in update(300, action="mrlist:feedback:1:1404:1:0")["text"]
        with Session(database) as db, db.begin():
            completed = db.scalar(select(Audit).where(Audit.action == "task_status",
                                                       Audit.details["after"].as_string() == "DONE"))
            completed.created_at = end
            db.add_all([
                Task(project_id=1, title="کار جاری", description="", priority="NORMAL", status="IN_PROGRESS"),
                Task(project_id=1, title="کار مسدود", description="", priority="NORMAL", status="BLOCKED"),
                Task(project_id=1, title="در صف تأیید", description="", priority="NORMAL",
                     status="READY_FOR_APPROVAL", tester_id=ids[200]),
                Task(project_id=2, title="مسدود در پروژهٔ دیگر", description="", priority="NORMAL", status="BLOCKED"),
            ])
        report_menu = update(400, action="reports")["reply_markup"]["inline_keyboard"]
        assert any(button["text"] == "وضعیت پروژه‌ها" for row in report_menu for button in row)
        assert "reportprojectsitem:1" in str(update(400, action="reportprojects:0")["reply_markup"])
        first_month = {button["text"] for row in update(400, action="prview:1:1404:1")["reply_markup"]["inline_keyboard"]
                       for button in row}
        for caption in ("فیدبک‌های تازه", "وظایف جاری", "وظایف مسدود", "آمادهٔ تأیید نهایی"):
            assert f"{caption} · ۱" in first_month
        assert "تکمیل‌شده در دوره · ۰" in first_month
        next_month = update(400, action="prview:1:1404:2")["reply_markup"]["inline_keyboard"]
        assert any(button["text"] == "تکمیل‌شده در دوره · ۱" for row in next_month for button in row)
        assert "task:1" in str(update(400, action="pritems:1:1404:2:done:0")["reply_markup"])
        blocked = str(update(400, action="pritems:1:1404:2:blocked:0")["reply_markup"])
        assert "کار مسدود" in blocked and "پروژهٔ دیگر" not in blocked
        assert "دسترسی ندارید" in update(200, action="prview:1:1404:2")["text"]
        with Session(database) as db, db.begin():
            resolved = db.scalar(select(Audit).where(Audit.action == "feedback_status",
                                                       Audit.details["after"].as_string() == "RESOLVED"))
            resolved.created_at = end
            for event in db.scalars(select(Audit).where(Audit.details["task_id"].as_integer() == 1)):
                if event.action in {"task_assigned", "tester_assigned"} or event.details.get("after") == "CHANGES_REQUESTED":
                    event.created_at = start
        trend = update(400, action="trendproject:1404:1:1")["text"]
        for line in ("فیدبک ثبت‌شده: ۱", "فیدبک حل‌شده: ۰", "وظیفهٔ تکمیل‌شده: ۰", "بازگشت برای اصلاح: ۱"):
            assert line in trend
        assert any("محمد احمدی" in line and line.endswith("۱ / ۱") for line in trend.splitlines())
        assert any("وحید رضایی" in line and line.endswith("۰ / ۱") for line in trend.splitlines())
        next_trend = update(400, action="trend:1:1404:2:0")["text"]
        assert "فیدبک حل‌شده: ۱" in next_trend and "وظیفهٔ تکمیل‌شده: ۱" in next_trend
        assert "بازگشت برای اصلاح: ۰" in update(400, action="trend:2:1404:1:0")["text"]
        assert "دسترسی ندارید" in update(200, action="trend:1:1404:1:0")["text"]
        with Session(database) as db, db.begin():
            old = now() - timedelta(days=8, hours=2)
            waiting = Task(project_id=1, title="تست واگذارشدهٔ قدیمی", description="", priority="NORMAL",
                           status="TESTING", created_at=old, tester_id=ids[200])
            db.add_all([waiting, Task(project_id=1, title="تست بدون مسئول", description="", priority="NORMAL",
                                      status="TESTING"),
                        Task(project_id=1, title="توسعه بدون مسئول", description="", priority="NORMAL",
                             status="OPEN")])
            db.flush()
            db.add(Audit(actor_id=ids[400], action="task_status", details={"task_id": waiting.id, "after": "TESTING"},
                         created_at=old))
            db.add(Audit(actor_id=ids[200], action="comment_added", details={"task_id": waiting.id}))
        queues = update(400, action="actionsreport")["reply_markup"]["inline_keyboard"]
        assert all(any(button["callback_data"] == f"actionitems:{key}:0" and button["text"].endswith("۱")
                       for row in queues for button in row)
                   for key in ("new", "unassigned", "accept", "test", "approval"))
        test_queue = str(update(400, action="actionitems:test:0")["reply_markup"])
        assert "تست بدون مسئول" in test_queue and "تست واگذارشده" not in test_queue
        stale = update(400, action="stale:5:0")["text"]
        assert "در انتظار تست: ۱" in stale
        assert "در انتظار تست · ۸ روز · مسئول: محمد احمدی" in stale
        assert "تست واگذارشده" not in update(400, action="stale:14:0")["text"]
        assert "دسترسی ندارید" in update(200, action="stale:5:0")["text"]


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
