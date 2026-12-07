from uuid import uuid4
from zoneinfo import ZoneInfo
from datetime import timezone

import jdatetime
from sqlalchemy import select

from app.models import Attachment, Audit, Center, Comment, Conversation, Feedback, Project, Task, User
from app.services import (
    CATEGORIES, DELEGABLE, DEVELOPER_TRANSITIONS, FEEDBACK_TRANSITIONS, PRIORITIES, REVIEW_TRANSITIONS,
    SOURCES, STATUSES, DelegationService, Service, audit, clean, require, send,
)

DIGITS = str.maketrans("0123456789", "۰۱۲۳۴۵۶۷۸۹")
ROLES = {"مهندس سیستم": "REPORTER", "توسعه‌دهنده": "DEVELOPER", "راهبر": "TECH_LEAD", "معاون": "DEPUTY"}
USER_STATUSES = {"PENDING": "در انتظار", "ACTIVE": "فعال", "REJECTED": "رد شده", "DISABLED": "غیرفعال"}
AUDIT_LABELS = {
    "owner_initialized": "راه‌اندازی مالک", "identity_registered": "درخواست عضویت",
    "privileged_role_changed": "تغییر نقش مدیریتی", "user_approve": "تأیید کاربر",
    "user_reject": "رد کاربر", "user_disable": "غیرفعال‌سازی کاربر", "user_grant": "اعطای نقش",
    "user_remove": "حذف نقش", "feedback_created": "ثبت فیدبک", "feedback_status": "وضعیت فیدبک",
    "feedback_edited": "ویرایش فیدبک", "task_created": "ایجاد وظیفه", "task_assigned": "واگذاری وظیفه",
    "task_status": "وضعیت وظیفه", "task_edited": "ویرایش وظیفه", "comment_added": "ثبت نظر",
    "attachment_added": "ثبت پیوست", "attachment_requested": "درخواست پیوست",
    "catalog_updated": "به‌روزرسانی پروژه یا مرکز", "priority_changed": "تغییر اولویت",
    "delegation_start": "ثبت دورهٔ واگذاری", "delegation_stop": "پایان واگذاری",
    "delegation_emergency": "واگذاری اضطراری", "emergency_configured": "تنظیم واگذاری اضطراری",
    "policy_configured": "تنظیم سیاست سامانه", "owner_recovered": "بازیابی حساب مالک",
}
CANCEL = [[("منو", "menu")]]


def fa(value):
    return str(value).translate(DIGITS)


def date(value):
    local = value.replace(tzinfo=value.tzinfo or timezone.utc).astimezone(ZoneInfo("Asia/Tehran"))
    return fa(jdatetime.datetime.fromgregorian(datetime=local).strftime("%Y/%m/%d %H:%M"))


class Bot:
    def __init__(self, service, attachments):
        self.s = service
        self.db = service.db
        self.actor = service.actor
        self.attachments = attachments

    def reply(self, text, rows=None):
        send(self.db, self.actor.bale_id, "\u200f" + text, rows)

    def state(self):
        return self.db.get(Conversation, self.actor.id)

    def step(self, step, data=None):
        current = self.state()
        if current:
            current.step, current.data = step, data or {}
        else:
            self.db.add(Conversation(user_id=self.actor.id, step=step, data=data or {}))

    def reset(self):
        current = self.state()
        if current:
            self.db.delete(current)

    def menu(self, *, approved=False):
        self.reset()
        if self.actor.status != "ACTIVE":
            if self.actor.status == "PENDING":
                self.reply("درخواست عضویت شما ثبت شد. بعد از تأیید مدیر، همین‌جا پیام می‌گیرید.",
                           [[("بررسی وضعیت عضویت", "menu")]])
            else:
                self.reply("وضعیت عضویت: " + USER_STATUSES[self.actor.status] + "\nبرای پیگیری با مدیر سامانه تماس بگیرید.")
            return
        permissions = self.s.permissions
        rows = [[("بک‌لاگ من", "backlog")], [("فیدبک‌های من", "mine:0")]]
        if "submit" in permissions:
            rows.insert(0, [("ثبت فیدبک جدید", "new")])
        if "develop" in permissions:
            rows.append([("وظایف من", "mytasks:0")])
        if "operate" in permissions:
            rows += [[("فیدبک‌های جدید", "incoming:0"), ("همهٔ فیدبک‌ها", "feedbacks:0")],
                     [("همهٔ وظایف", "tasks:0"), ("ثبت وظیفه", "new_task")],
                     [("کاربران", "users:0")],
                     [("درخواست‌های عضویت", "pending:0")],
                     [("گزارش", "reports"), ("تاریخچه", "audit:0")],
                     [("ثبت فیدبک دستی", "manual"), ("راهنمای مدیریت", "help")]]
        lines = ["عضویت شما تأیید شد." if approved else "سامانهٔ فیدبک و توسعه"]
        if "submit" in permissions:
            lines.append("برای ثبت فیدبک می‌توانید «ثبت فیدبک جدید» را هم در چت بفرستید.")
        if "develop" in permissions:
            lines.append("برای دیدن کارهای واگذارشده می‌توانید «وظایف من» را در چت بفرستید.")
        self.reply("\n".join(lines), rows)

    def page(self, query, page, action, label, open_action, *, back=None):
        require(0 <= page <= 1000000)
        items = self.db.scalars(query.offset(page * 8).limit(9)).all()
        rows = [[(label(item)[:65], f"{open_action}:{item.id}")] for item in items[:8]]
        navigation = []
        if page:
            navigation.append(("قبلی", f"{action}:{page-1}"))
        if len(items) > 8:
            navigation.append(("بعدی", f"{action}:{page+1}"))
        if navigation:
            rows.append(navigation)
        self.reply("انتخاب کنید." if items else "موردی پیدا نشد.", rows + (back or CANCEL))

    def start_feedback(self, data=None, page=0):
        data = data or {"source": "BALE_BOT"}
        token = data.get("token") or uuid4().hex[:12]
        data = {**data, "token": token}
        self.s.check("submit" if data["source"] == "BALE_BOT" else "manual")
        projects = select(Project).order_by(Project.id)
        first = self.db.scalars(projects.limit(2)).all()
        if not first:
            rows = [[("ساخت اولین پروژه", "setup_project")]] if "projects" in self.s.permissions else []
            self.reply("هنوز پروژه‌ای برای ثبت فیدبک تعریف نشده است.", rows + CANCEL)
            return
        if len(first) == 1:
            self.choose_project(first[0], data)
            return
        self.step("project", data)
        self.page(projects, page, f"projects:{token}",
                  lambda item: item.name, f"project:{token}")

    def choose_project(self, project, data):
        data = {**data, "project_id": project.id}
        has_centers = self.db.scalar(select(Center.id).where(Center.project_id == project.id).limit(1))
        if has_centers is None:
            self.choose_center(data, None)
            return
        self.step("center", data)
        self.centers(data, 0)

    def choose_center(self, data, center_id):
        data = {**data, "center_id": center_id}
        token = data["token"]
        self.step("category", data)
        project = self.db.get(Project, data["project_id"])
        self.reply(f"پروژه: {project.name}\nموضوع فیدبک چیست؟",
                   [[(label, f"category:{token}:{key}")] for key, label in CATEGORIES.items()] + CANCEL)

    def wizard(self, parts, body, media):
        state = self.state()
        require(state is not None, "این فرم بسته شده است.")
        data = dict(state.data)
        if parts and state.step in {"project", "center", "category", "files", "confirm"}:
            require(len(parts) >= 2 and parts[1] == data["token"], "این دکمه مربوط به فرم قبلی است.")
        token = data["token"]
        action = parts[0] if parts else ""
        if action == "projects" and state.step == "project":
            self.start_feedback(data, int(parts[2]))
        elif action == "project" and state.step == "project":
            project = self.db.get(Project, int(parts[2]))
            require(project is not None, "پروژه یافت نشد.")
            self.choose_project(project, data)
        elif action == "centers" and state.step == "center":
            self.centers(data, int(parts[2]))
        elif action == "center" and state.step == "center":
            self.choose_center(data, int(parts[2]) or None)
        elif action == "category" and state.step == "category" and parts[2] in CATEGORIES:
            data["category"] = parts[2]
            self.step("title", data)
            self.reply("موضوع را در یک خط بنویسید. مثلاً «خطا در ورود به سامانه».", CANCEL)
        elif not parts and state.step == "title" and body:
            data["title"] = clean(body, 150)
            self.step("description", data)
            self.reply("چه اتفاقی افتاده یا چه تغییری لازم است؟ توضیح را در یک پیام بفرستید.", CANCEL)
        elif not parts and state.step == "description" and body:
            data["description"] = clean(body, 2000)
            self.step("files", data)
            self.reply("اگر فایل یا تصویری دارید، همین‌جا بفرستید. هر وقت آماده بودید، پیش‌نمایش را باز کنید.",
                       [[("پیش‌نمایش و ثبت", f"preview:{token}")]] + CANCEL)
        elif not parts and state.step == "files" and media:
            keys = list(data.get("attachments", []))
            require(len(keys) < 5, "حداکثر ۵ پیوست برای هر فیدبک مجاز است.")
            keys.append(self.attachments.save(self.s, *media))
            self.step("files", {**data, "attachments": keys})
            self.reply("پیوست دریافت شد.", [[("بازبینی", f"preview:{token}")]] + CANCEL)
        elif action == "preview" and state.step == "files":
            self.step("confirm", data)
            project = self.db.get(Project, data["project_id"])
            center = self.db.get(Center, data["center_id"]) if data.get("center_id") else None
            self.reply(f"پروژه: {project.name}\nمرکز: {center.name if center else '—'}\n"
                       f"دسته: {CATEGORIES[data['category']]}\n{data['title']}\n{data['description']}\n"
                       f"تعداد پیوست: {fa(len(data.get('attachments', [])))}",
                       [[("تأیید ثبت", f"confirm:{token}"), ("بازگشت به پیوست‌ها", f"files:{token}")]] + CANCEL)
        elif action == "files" and state.step == "confirm":
            self.step("files", data)
            self.reply("پیوست‌ها را ارسال کنید.", [[("بازبینی", f"preview:{token}")]] + CANCEL)
        elif action == "confirm" and state.step == "confirm":
            item = self.s.new_feedback(data)
            for key in data.get("attachments", []):
                attachment = self.db.get(Attachment, key)
                require(attachment.owner_id == self.actor.id and attachment.feedback_id is None and attachment.task_id is None)
                attachment.feedback_id = item.id
                audit(self.db, self.actor, "attachment_added", feedback_id=item.id, key=key)
            self.reset()
            self.reply(f"فیدبک ثبت شد. شمارهٔ پیگیری: {item.ticket_number}",
                       [[("مشاهدهٔ فیدبک", f"feedback:{item.id}"), ("منوی اصلی", "menu")]])
        else:
            require(False, "ورودی با مرحلهٔ فعلی فرم سازگار نیست.")

    def centers(self, data, page):
        require(0 <= page <= 1000000)
        token = data["token"]
        items = self.db.scalars(select(Center).where(Center.project_id == data["project_id"])
                                .order_by(Center.id).offset(page * 8).limit(9)).all()
        rows = [[(item.name[:65], f"center:{token}:{item.id}")] for item in items[:8]]
        if page:
            rows.append([("قبلی", f"centers:{token}:{page-1}")])
        if len(items) > 8:
            rows.append([("بعدی", f"centers:{token}:{page+1}")])
        self.reply("مرکز را انتخاب کنید.", rows + [[("بدون مرکز", f"center:{token}:0")]] + CANCEL)

    def show(self, kind, item_id):
        is_task = kind == "task"
        item = self.s.task(item_id) if is_task else self.s.feedback(item_id)
        operational = "operate" in self.s.permissions
        rows = []
        if is_task:
            heading = f"وظیفهٔ {fa(item.id)}"
            rows += [[("نظر فنی", f"note:task:{item.id}"), ("ارسال پیوست", f"upload:{item.id}")]]
            if item.feedback_id is not None:
                rows.append([("فیدبک مرتبط", f"feedback:{item.feedback_id}")])
            transitions = set()
            if item.assignee_id == self.actor.id and "develop" in self.s.permissions:
                transitions |= DEVELOPER_TRANSITIONS.get(item.status, set())
            if operational:
                transitions |= REVIEW_TRANSITIONS.get(item.status, set())
                rows.append([("واگذاری", f"assign:{item.id}:0")])
            for status in sorted(transitions):
                label = "پذیرش و شروع" if item.status == "ASSIGNED" and status == "IN_PROGRESS" else STATUSES[status]
                rows.append([(label, f"ts:{item.id}:{status}")])
        else:
            heading = f"{item.ticket_number} · {CATEGORIES[item.category]}"
            rows.append([("چرخهٔ پیگیری", f"history:{item.id}")])
            if operational:
                rows.append([("نظر داخلی", f"note:feedback:{item.id}")])
                for status in sorted(FEEDBACK_TRANSITIONS.get(item.status, set())):
                    if status != "ARCHIVED" or "archive" in self.s.permissions:
                        label = "شروع بررسی" if item.status == "NEW" and status == "UNDER_REVIEW" else STATUSES[status]
                        rows.append([(label, f"fs:{item.id}:{status}")])
                if item.status == "APPROVED":
                    rows.append([("تبدیل به وظیفه", f"convert:{item.id}")])
            if item.reporter_id == self.actor.id:
                rows.append([("افزودن اطلاعات", f"supplement:{item.id}")])
        if operational:
            rows.append([("اولویت", f"prior:{kind}:{item.id}")])
        rows.append([("نظرها", f"notes:{kind}:{item.id}:0"), ("پیوست‌ها", f"attachments:{kind}:{item.id}:0")])
        rows.append([("بک‌لاگ من", "backlog")])
        priority = f"\nاولویت: {PRIORITIES[item.priority]}" if operational or is_task else ""
        if item.project_id is not None:
            priority += f"\nپروژه: {self.db.get(Project, item.project_id).name}"
        if is_task and item.assignee_id and operational:
            priority += f"\nمسئول: {self.s.user(item.assignee_id).name}"
        if not is_task and self.s.state.show_assignee and item.reporter_id == self.actor.id:
            assignee_id = self.db.scalar(select(Task.assignee_id).where(Task.feedback_id == item.id))
            if assignee_id:
                priority += f"\nمسئول: {self.s.user(assignee_id).name}"
        self.reply(f"{heading}\n{item.title}\n{item.description}\n"
                   f"وضعیت: {STATUSES[item.status]}{priority}\nثبت: {date(item.created_at)}", rows + CANCEL)

    def notes(self, kind, item_id, page):
        require(0 <= page <= 1000000)
        is_task = kind == "task"
        if is_task:
            self.s.task(item_id)
        else:
            self.s.feedback(item_id)
        column = Comment.task_id if is_task else Comment.feedback_id
        query = select(Comment).where(column == item_id)
        if not is_task and "operate" not in self.s.permissions:
            query = query.where(Comment.internal.is_(False))
        items = self.db.scalars(query.order_by(Comment.id.desc()).offset(page).limit(2)).all()
        rows = [[("بازگشت", f"{kind}:{item_id}")]]
        if page:
            rows.append([("نظر جدیدتر", f"notes:{kind}:{item_id}:{page-1}")])
        if len(items) > 1:
            rows.append([("نظر قدیمی‌تر", f"notes:{kind}:{item_id}:{page+1}")])
        self.reply(f"{date(items[0].created_at)}\n{items[0].body}" if items else "نظری ثبت نشده است.", rows)

    def report(self, project_id=None, developer_id=None):
        feedback, tasks = self.s.report(project_id, developer_id)
        lines = ["گزارش فیدبک", *(f"{STATUSES[key]}: {fa(value)}" for key, value in feedback),
                 "گزارش وظایف", *(f"{STATUSES[key]}: {fa(value)}" for key, value in tasks)]
        self.reply("\n".join(lines), CANCEL)

    def history(self, feedback_id):
        item, events = self.s.feedback_history(feedback_id)
        heading = f"چرخهٔ پیگیری {item.ticket_number}\nوضعیت فعلی: {STATUSES[item.status]}"
        lines = [f"{date(item.created_at)} · ثبت فیدبک"]
        for event in events:
            if event.action in {"feedback_status", "task_status"}:
                status = STATUSES[event.details["after"]]
                label = f"وظیفه: {status}" if event.action == "task_status" else status
            else:
                label = {"task_created": "ساخت وظیفه", "task_assigned": "واگذاری وظیفه"}[event.action]
                if event.action == "task_assigned" and "operate" in self.s.permissions:
                    label += f" به {self.s.user(event.details['assignee']).name}"
            lines.append(f"{date(event.created_at)} · {label}")
        if len(heading) + sum(len(line) + 1 for line in lines) > 4000:
            retained = []
            size = len(heading) + len(lines[0]) + 100
            for line in reversed(lines[1:]):
                size += len(line) + 1
                if size > 4000:
                    break
                retained.append(line)
            omitted = len(lines) - len(retained) - 1
            lines = [lines[0], f"… {fa(omitted)} رویداد قدیمی‌تر", *reversed(retained)]
        self.reply("\n".join([heading, *lines]), [[("بازگشت به فیدبک", f"feedback:{item.id}")]])

    def handle(self, parts, body, media):
        if body in {"/start", "/menu", "/cancel", "منو", "منوی اصلی", "لغو"} or parts == ["menu"]:
            self.menu()
            return
        require(self.actor.status == "ACTIVE", "حساب شما هنوز دسترسی فعال ندارد.")
        if not parts:
            if body == "بک‌لاگ من":
                self.backlog_menu()
            elif body == "ثبت فیدبک جدید":
                self.start_feedback()
            elif body == "فیدبک‌های من":
                self.list_items("mine", 0)
            elif body == "وظایف من":
                self.list_items("mytasks", 0)
            elif body and body.startswith("مدیریت "):
                self.admin(body.removeprefix("مدیریت ").split("|"))
            elif body and body.startswith("پیگیری "):
                self.show("feedback", int(body.removeprefix("پیگیری ").strip().upper().removeprefix("F-")))
            else:
                self.input(body, media)
            return
        action, *args = parts
        if action in {"projects", "project", "centers", "center", "category", "preview", "files", "confirm"}:
            self.wizard(parts, body, media)
        elif action == "new":
            self.start_feedback()
        elif action == "setup_project":
            self.s.check("projects")
            self.step("setup_project")
            self.reply("نام پروژه را بفرستید.", CANCEL)
        elif action == "new_task":
            self.s.check("operate")
            self.step("new_task")
            self.reply("این چهار مورد را با | جدا کنید.\nنام پروژه | نام توسعه‌دهنده | عنوان | شرح\n"
                       "نمونه: سامانه | وحید | اصلاح ورود | خطای ورود بررسی شود.\n"
                       "برای ثبت بدون مسئول، به‌جای نام توسعه‌دهنده «-» بگذارید.", CANCEL)
        elif action == "history":
            self.history(int(args[0]))
        elif action == "backlog":
            self.backlog_menu()
        elif action == "backloglist":
            kind, category, page = args
            query = self.s.backlog(kind, category)
            self.page(query, int(page), f"backloglist:{kind}:{category}",
                      lambda item: f"{STATUSES[item.status]} · {item.title}", kind,
                      back=[[("بازگشت به بک‌لاگ", "backlog")]])
        elif action in {"mine", "incoming", "feedbacks", "tasks", "mytasks", "users", "pending"}:
            self.list_items(action, int(args[0]))
        elif action in {"feedback", "task"}:
            self.show(action, int(args[0]))
        elif action == "notes":
            self.notes(args[0], int(args[1]), int(args[2]))
        elif action == "attachments":
            kind, raw_id, raw_page = args
            self.attachment_list(kind, int(raw_id), int(raw_page))
        elif action == "file":
            self.attachments.deliver(self.s, args[0])
            self.reply("ارسال پیوست در صف قرار گرفت.")
        elif action == "convert":
            task = self.s.convert(int(args[0]))
            self.show("task", task.id)
        elif action in {"fs", "ts", "note", "supplement", "upload"}:
            self.item_action(action, args)
        elif action == "prior":
            self.s.check("operate")
            kind, item_id = args
            self.reply("اولویت را انتخاب کنید.",
                       [[(label, f"setprior:{kind}:{item_id}:{key}")] for key, label in PRIORITIES.items()] + CANCEL)
        elif action == "setprior":
            self.s.priority(args[0], int(args[1]), args[2])
            self.show(args[0], int(args[1]))
        elif action == "assign":
            self.s.check("operate")
            task_id, page = map(int, args)
            self.s.task(task_id)
            self.page(self.developers(), page, f"assign:{task_id}", lambda user: user.name, f"assignee:{task_id}")
        elif action == "assignee":
            task_id, user_id = map(int, args)
            self.s.assign(task_id, user_id)
            self.show("task", task_id)
        elif action == "reports":
            self.s.check("operate")
            self.reply("گزارش", [[("خلاصه", "report"), ("پروژه‌ها", "reportprojects:0"),
                                   ("توسعه‌دهندگان", "reportdevs:0")]] + CANCEL)
        elif action in {"reportprojects", "reportdevs"}:
            self.s.check("operate")
            query = select(Project).order_by(Project.id) if action == "reportprojects" else self.developers()
            self.page(query, int(args[0]), action, lambda item: item.name, action + "item")
        elif action == "report":
            self.report()
        elif action == "reportprojectsitem":
            self.report(project_id=int(args[0]))
        elif action == "reportdevsitem":
            self.report(developer_id=int(args[0]))
        elif action == "audit":
            self.audit_page(int(args[0]))
        elif action == "catalog":
            self.s.check("projects")
            self.page(select(Project).order_by(Project.id), int(args[0]), action,
                      lambda item: f"{fa(item.id)} · {item.name}", "catalogproject")
        elif action == "catalogproject":
            self.s.check("projects")
            project_id = int(args[0])
            page = int(args[1]) if len(args) > 1 else 0
            self.page(select(Center).where(Center.project_id == project_id).order_by(Center.id), page,
                      f"catalogproject:{project_id}", lambda item: f"{fa(item.id)} · {item.name}", "catalogcenter")
        elif action == "catalogcenter":
            self.s.check("projects")
            center = self.db.get(Center, int(args[0]))
            require(center is not None, "مرکز یافت نشد.")
            self.reply(f"{fa(center.id)} · {center.name}", CANCEL)
        elif action == "user":
            self.user_menu(int(args[0]))
        elif action == "useraction":
            user_id, operation, *role = args
            user_id = int(user_id)
            self.s.manage_user(user_id, operation, role[0] if role else None)
            if operation == "approve":
                target = self.s.user(user_id)
                self.db.flush()
                Bot(Service(self.db, target, self.s.state), self.attachments).menu(approved=True)
            self.user_menu(user_id)
        elif action == "manual":
            self.s.check("manual")
            self.step("manual", {})
            self.reply("نام کاربر و منبع را با | جدا کنید. نمونه: وحید | تلفنی", CANCEL)
        elif action == "help":
            self.help()
        else:
            require(False, "گزینه نامعتبر است.")

    def backlog_menu(self):
        rows = []
        kinds = [("feedback", "فیدبک")]
        if self.s.permissions & {"operate", "develop"}:
            kinds.append(("task", "وظیفه"))
        for kind, label in kinds:
            rows.extend([[(f"{label} بررسی‌نشده", f"backloglist:{kind}:unread:0")],
                         [(f"{label} باز", f"backloglist:{kind}:open:0"),
                          (f"{label} بسته", f"backloglist:{kind}:closed:0")]])
        self.reply("بک‌لاگ من\nفیدبک تازه تا شروع بررسی در «بررسی‌نشده» می‌ماند. "
                   "وظیفه پس از پذیرش مسئول به «باز» منتقل می‌شود.",
                   rows + [[("منوی اصلی", "menu")]])

    def developers(self):
        from app.models import RoleAssignment

        return select(User).join(RoleAssignment).where(
            User.status == "ACTIVE", RoleAssignment.role == "DEVELOPER").order_by(User.id)

    def attachment_list(self, kind, item_id, page):
        require(0 <= page <= 1000000)
        if kind == "task":
            self.s.task(item_id)
            column = Attachment.task_id
        else:
            self.s.feedback(item_id)
            column = Attachment.feedback_id
        items = self.db.scalars(select(Attachment).where(column == item_id)
                                .order_by(Attachment.created_at.desc(), Attachment.key)
                                .offset(8 * page).limit(9)).all()
        rows = [[(file.original_name[:55], f"file:{file.key}")] for file in items[:8]]
        if page:
            rows.append([("قبلی", f"attachments:{kind}:{item_id}:{page-1}")])
        if len(items) > 8:
            rows.append([("بعدی", f"attachments:{kind}:{item_id}:{page+1}")])
        self.reply("پیوست را انتخاب کنید." if items else "پیوستی ثبت نشده است.",
                   rows + [[("بازگشت", f"{kind}:{item_id}")]])

    def list_items(self, action, page):
        if action in {"users", "pending"}:
            self.s.check("operate")
            query = select(User).order_by(User.id)
            if action == "pending":
                query = query.where(User.status == "PENDING")
            self.page(query, page, action,
                      lambda user: f"{fa(user.id)} · {user.name} · {USER_STATUSES[user.status]}", "user")
        elif action in {"tasks", "mytasks"}:
            query = select(Task)
            if action == "mytasks":
                self.s.check("develop")
                query = query.where(Task.assignee_id == self.actor.id)
            else:
                self.s.check("operate")
            self.page(query.order_by(Task.id.desc()), page, action,
                      lambda item: f"{fa(item.id)} · {item.title}", "task")
        else:
            query = select(Feedback)
            if action == "mine":
                query = query.where(Feedback.reporter_id == self.actor.id)
            else:
                self.s.check("operate")
            if action == "incoming":
                query = query.where(Feedback.status.in_({"NEW", "UNDER_REVIEW", "NEEDS_INFORMATION"}))
            self.page(query.order_by(Feedback.id.desc()), page, action,
                      lambda item: f"{item.ticket_number} · {item.title}", "feedback")

    def item_action(self, action, args):
        if action in {"fs", "ts"}:
            item_id, status = int(args[0]), args[1]
            if action == "fs":
                if status == "DUPLICATE":
                    self.s.check("operate")
                    self.s.feedback(item_id)
                    self.step("duplicate", {"id": item_id})
                    self.reply("شمارهٔ پیگیری فیدبک مرجع را وارد کنید.", CANCEL)
                else:
                    self.s.feedback_change(item_id, status)
                    self.show("feedback", item_id)
            else:
                if status in {"BLOCKED", "CHANGES_REQUESTED"}:
                    self.s.task(item_id)
                    self.step("task_reason", {"id": item_id, "status": status})
                    self.reply("دلیل یا توضیح را بنویسید.", CANCEL)
                else:
                    self.s.task_change(item_id, status)
                    self.show("task", item_id)
        elif action == "upload":
            task = self.s.task(int(args[0]))
            self.step("upload", {"id": task.id})
            self.reply("تصویر، فایل یا ویدیو را ارسال کنید.", CANCEL)
        else:
            kind, item_id = ("feedback", int(args[0])) if action == "supplement" else (args[0], int(args[1]))
            if kind == "task":
                self.s.task(item_id)
            else:
                self.s.feedback(item_id)
            self.step("comment", {"id": item_id, "kind": kind, "internal": action == "note"})
            self.reply("متن را بنویسید.", CANCEL)

    def input(self, body, media):
        state = self.state()
        require(state is not None, "برای باز کردن منو «منو» را بفرستید.")
        data = state.data
        if "token" in data:
            self.wizard([], body, media)
        elif state.step == "setup_project" and body:
            self.s.catalog(body)
            self.reset()
            self.reply("پروژه ساخته شد.", [[("ثبت فیدبک جدید", "new"), ("منوی اصلی", "menu")]])
        elif state.step == "manual" and body:
            reference, source_label = [value.strip() for value in body.split("|")]
            source = next((key for key, label in SOURCES.items() if label == source_label and key != "BALE_BOT"), None)
            require(source is not None, "منبع را از میان تلفنی، حضوری، بازدید پروژه و سایر انتخاب کنید.")
            reference = f"#{reference}" if reference.isdecimal() else reference
            self.start_feedback({"source": source, "reporter_id": self.s.named_user(reference).id})
        elif state.step == "new_task" and body:
            self.named_task([field.strip() for field in body.split("|", 3)])
        elif state.step == "duplicate" and body:
            self.s.feedback_change(data["id"], "DUPLICATE", int(body.strip().upper().removeprefix("F-")))
            self.reset()
            self.show("feedback", data["id"])
        elif state.step == "task_reason" and body:
            self.s.task_change(data["id"], data["status"], body)
            self.reset()
            self.show("task", data["id"])
        elif state.step == "comment" and body:
            item = self.s.task(data["id"]) if data["kind"] == "task" else self.s.feedback(data["id"])
            self.s.comment(item, body, data["internal"])
            self.reset()
            self.show(data["kind"], item.id)
        elif state.step == "upload" and media:
            task = self.s.task(data["id"])
            self.attachments.save(self.s, *media, task=task)
            self.reset()
            self.show("task", task.id)
        else:
            require(False, "ورودی با مرحلهٔ فعلی سازگار نیست.")

    def user_menu(self, user_id):
        from app.models import RoleAssignment

        self.s.check("operate")
        user = self.s.user(user_id)
        assigned = set(self.db.scalars(select(RoleAssignment.role).where(RoleAssignment.user_id == user.id)))
        rows = []
        if user.status in {"PENDING", "REJECTED", "DISABLED"}:
            rows.extend([[(f"تأیید به‌عنوان {label}", f"useraction:{user_id}:approve:{role}")]
                         for label, role in list(ROLES.items())[:2]])
        if user.status == "PENDING":
            rows.append([("رد عضویت", f"useraction:{user_id}:reject")])
        if user.status == "ACTIVE":
            rows.append([("غیرفعال‌سازی", f"useraction:{user_id}:disable")])
            for label, role in ROLES.items():
                if role not in assigned and (role in {"REPORTER", "DEVELOPER"} or "owner" in self.s.permissions):
                    rows.append([(f"اعطای نقش {label}", f"useraction:{user_id}:grant:{role}")])
                if role in assigned and len(assigned) > 1 and (
                    role in {"REPORTER", "DEVELOPER"} or "owner" in self.s.permissions
                ):
                    rows.append([(f"حذف نقش {label}", f"useraction:{user_id}:remove:{role}")])
        names = {**{role: label for label, role in ROLES.items()}, "OWNER": "مالک"}
        labels = "، ".join(names[role] for role in sorted(assigned)) or "—"
        self.reply(f"{fa(user.id)} · {user.name}\nوضعیت: {USER_STATUSES[user.status]}\nنقش‌ها: {labels}", rows + CANCEL)

    def audit_page(self, page):
        self.s.check("operate")
        require(0 <= page <= 1000000)
        query = select(Audit, User.name).join(User, Audit.actor_id == User.id)
        if "owner" not in self.s.permissions:
            query = query.where(~Audit.action.in_({
                "owner_initialized", "privileged_role_changed", "emergency_configured", "policy_configured",
            }))
        events = self.db.execute(query.order_by(Audit.id.desc()).offset(page * 8).limit(9)).all()
        lines = []
        for event, actor in events[:8]:
            label = AUDIT_LABELS.get(event.action, "به‌روزرسانی سامانه")
            reference = next((event.details[key] for key in ("feedback_id", "task_id", "user_id", "item_id")
                              if key in event.details), None)
            suffix = f" · شناسهٔ {fa(reference)}" if reference else ""
            lines.append(f"{date(event.created_at)} · {actor} · {label}{suffix}")
        rows = []
        if page:
            rows.append([("قبلی", f"audit:{page-1}")])
        if len(events) > 8:
            rows.append([("بعدی", f"audit:{page+1}")])
        self.reply("\n".join(lines) or "رویدادی ثبت نشده است.", rows + CANCEL)

    def help(self):
        self.s.check("operate")
        lines = ["هر دستور را با «مدیریت» شروع کنید.",
                 "مدیریت ساخت وظیفه | نام پروژه | نام توسعه‌دهنده | عنوان | شرح",
                 "مدیریت ویرایش وظیفه | شناسه | عنوان | شرح"]
        if "projects" in self.s.permissions:
            lines += ["مدیریت پروژه | نام", "مدیریت مرکز | شناسه پروژه | نام",
                      "مدیریت ویرایش پروژه | شناسه | نام",
                      "مدیریت ویرایش مرکز | شناسه پروژه | شناسه مرکز | نام"]
        if "owner" in self.s.permissions:
            lines += ["مدیریت ویرایش فیدبک | شماره پیگیری | عنوان | شرح",
                      "مدیریت واگذاری | دقیقه تا شروع | مدت به دقیقه | بایگانی،پروژه",
                      "مدیریت پایان واگذاری", "مدیریت تنظیم اضطراری | حداکثر دقیقه | بایگانی،پروژه",
                      "مدیریت سیاست | روز نگهداری پشتیبان | نمایش مسئول (۰ یا ۱)"]
        if "DEPUTY" in self.s.roles:
            lines.append("مدیریت اضطراری | مدت به دقیقه")
        if "projects" in self.s.permissions:
            lines += ["شناسهٔ پروژه و مرکز در فهرست زیر نمایش داده می‌شود."]
            self.reply("\n".join(lines), [[("فهرست پروژه و مرکز", "catalog:0")]] + CANCEL)
        else:
            self.reply("\n".join(lines), CANCEL)

    def named_task(self, fields):
        require(len(fields) == 4, "قالب ثبت: نام پروژه | نام توسعه‌دهنده | عنوان | شرح")
        project, assignee, title, description = fields
        task = self.s.create_task(title, description, project_name=project,
                                  assignee=None if assignee == "-" else clean(assignee, 120))
        self.reset()
        self.show("task", task.id)

    def admin(self, fields):
        action, *args = [field.strip() for field in fields]
        delegation = DelegationService(self.s)
        if action == "پروژه":
            name, = args
            self.s.catalog(name)
        elif action == "مرکز":
            project_id, name = args
            self.s.catalog(name, int(project_id))
        elif action == "ویرایش پروژه":
            item_id, name = args
            self.s.catalog(name, item_id=int(item_id))
        elif action == "ویرایش مرکز":
            project_id, item_id, name = args
            self.s.catalog(name, int(project_id), int(item_id))
        elif action == "ویرایش فیدبک":
            item_id, title, description = args
            self.s.edit_feedback(int(item_id.upper().removeprefix("F-")), title, description)
        elif action == "ویرایش وظیفه":
            item_id, title, description = args
            self.s.edit_task(int(item_id), title, description)
        elif action == "ساخت وظیفه":
            if len(args) == 2:
                task = self.s.create_task(*args)
                self.show("task", task.id)
            else:
                self.named_task(args)
            return
        elif action == "واگذاری":
            delay, minutes, grants = args
            labels = {"بایگانی": "archive", "پروژه": "projects"}
            mapped = [labels.get(value.strip()) for value in grants.split("،") if value.strip()]
            require(set(mapped) <= DELEGABLE, "مجوز واگذاری نامعتبر است.")
            delegation.change("start", int(minutes), int(delay), mapped)
        elif action == "پایان واگذاری":
            require(not args)
            delegation.change("stop")
        elif action == "اضطراری":
            minutes, = args
            delegation.change("emergency", int(minutes))
        elif action == "تنظیم اضطراری":
            self.s.check("owner")
            duration, grants = args
            minutes = int(duration)
            labels = {"بایگانی": "archive", "پروژه": "projects"}
            mapped = [labels.get(value.strip()) for value in grants.split("،") if value.strip()]
            require(set(mapped) <= DELEGABLE and (minutes == 0 or bool(mapped)), "مجوز اضطراری نامعتبر است.")
            require(0 <= minutes <= 1440, "حداکثر مدت باید بین ۰ تا ۱۴۴۰ دقیقه باشد.")
            self.s.state.emergency_minutes = minutes
            self.s.state.emergency_grants = mapped
            audit(self.db, self.actor, "emergency_configured", minutes=minutes, grants=mapped)
        elif action == "سیاست":
            self.s.check("owner")
            days, show_assignee = map(int, args)
            require(1 <= days <= 365 and show_assignee in {0, 1})
            self.s.state.backup_retention_days = days
            self.s.state.show_assignee = bool(show_assignee)
            audit(self.db, self.actor, "policy_configured", backup_retention_days=days,
                  show_assignee=bool(show_assignee))
        else:
            require(False, "دستور مدیریتی نامعتبر است.")
        self.reply("عملیات ثبت شد.", CANCEL)
