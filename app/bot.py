from uuid import uuid4
from zoneinfo import ZoneInfo
from datetime import datetime, timezone

import jdatetime
from sqlalchemy import func, select

from app.models import Attachment, Audit, Center, Comment, Conversation, Feedback, Outbox, Project, Task, User, now
from app.services import (
    AWAITING_NAME, CATEGORIES, DELEGABLE, FEEDBACK_TRANSITIONS, PRIORITIES,
    SOURCES, STATUSES, DelegationService, Service, attachment_scope, audit, clean, item_message, require, send,
)

DIGITS = str.maketrans("0123456789", "۰۱۲۳۴۵۶۷۸۹")
ROLES = {"مهندس سیستم": "REPORTER", "توسعه‌دهنده": "DEVELOPER", "راهبر": "TECH_LEAD", "معاون": "DEPUTY"}
USER_STATUSES = {AWAITING_NAME: "ثبت‌نام ناقص", "PENDING": "در انتظار", "ACTIVE": "فعال",
                 "REJECTED": "رد شده", "DISABLED": "غیرفعال"}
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
    "tester_assigned": "واگذاری تست",
}
CANCEL = [[("منو", "menu")]]
DRAFT_CANCEL = [[("لغو ثبت فیدبک", "cancel_draft")]]
TEHRAN = ZoneInfo("Asia/Tehran")
MONTHS = ("فروردین", "اردیبهشت", "خرداد", "تیر", "مرداد", "شهریور",
          "مهر", "آبان", "آذر", "دی", "بهمن", "اسفند")
PROJECT_REPORT_ROWS = {
    "new": "فیدبک‌های تازه",
    "active": "وظایف جاری",
    "blocked": "وظایف مسدود",
    "approval": "آمادهٔ تأیید نهایی",
    "done": "تکمیل‌شده در دوره",
}
ACTION_QUEUE_TITLES = {
    "new": "فیدبک‌های تازه",
    "unassigned": "وظایف بدون مسئول توسعه",
    "accept": "واگذاری‌های پذیرفته‌نشده",
    "test": "تست‌های بدون مسئول",
    "approval": "منتظر تأیید نهایی",
}


def fa(value):
    return str(value).translate(DIGITS)


def jalali(value):
    local = value.replace(tzinfo=value.tzinfo or timezone.utc).astimezone(TEHRAN)
    return jdatetime.datetime.fromgregorian(datetime=local)


def date(value):
    return fa(jalali(value).strftime("%Y/%m/%d %H:%M"))


def backlog_period(year, month):
    require((year == 0 and month == 0) or (1 <= year < 9999 and 0 <= month <= 12),
            "ماه یا سال نامعتبر است.")
    if not year:
        return None
    next_year = year + (month in {0, 12})
    next_month = month + 1 if 1 <= month < 12 else 1
    dates = (jdatetime.date(year, month or 1, 1), jdatetime.date(next_year, next_month, 1))
    return tuple(datetime.combine(value.togregorian(), datetime.min.time(), TEHRAN).astimezone(timezone.utc)
                 for value in dates)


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
        current = self.state()
        draft = current is not None and "token" in current.data
        if not draft or approved:
            self.reset()
        if self.actor.status != "ACTIVE":
            if self.actor.status == AWAITING_NAME:
                self.reply("برای ثبت‌نام، نام و نام خانوادگی خود را در یک پیام بفرستید. نمونه: محمد احمدی")
            elif self.actor.status == "PENDING":
                self.reply("درخواست عضویت شما ثبت شد. بعد از تأیید مدیر، همین‌جا پیام می‌گیرید.",
                           [[("بررسی وضعیت عضویت", "menu")]])
            else:
                self.reply("وضعیت عضویت: " + USER_STATUSES[self.actor.status] + "\nبرای پیگیری با مدیر سامانه تماس بگیرید.")
            return
        permissions = self.s.permissions
        rows = [[("بک‌لاگ من", "backlog"), ("گزارش من", "myreports")], [("فیدبک‌های من", "mine:0")]]
        if "submit" in permissions and not draft:
            rows.insert(0, [("ثبت فیدبک جدید", "new")])
        if draft and not approved:
            rows.insert(0, [("ادامهٔ ثبت فیدبک", "resume_draft")])
        owns_tasks = "develop" in permissions or self.db.scalar(self.s.my_tasks().limit(1)) is not None
        if owns_tasks:
            rows.append([("وظایف من", "mytasks:0")])
        if "operate" in permissions:
            rows += [[("فیدبک‌های جدید", "incoming:0"), ("همهٔ فیدبک‌ها", "feedbacks:0")],
                     [("همهٔ وظایف", "tasks:0"), ("ثبت وظیفه", "new_task")],
                     [("در انتظار تست", "testqueue:testing:0"), ("آمادهٔ تأیید نهایی", "testqueue:approval:0")],
                     [("کاربران", "users:0")],
                     [("درخواست‌های عضویت", "pending:0")],
                     [("گزارش مدیریتی", "reports"), ("تاریخچه", "audit:0")],
                     [("ثبت فیدبک دستی", "manual"), ("راهنمای مدیریت", "help")]]
        lines = ["عضویت شما تأیید شد." if approved else "سامانهٔ فیدبک و توسعه"]
        if "submit" in permissions:
            lines.append("برای ثبت فیدبک می‌توانید «ثبت فیدبک جدید» را هم در چت بفرستید.")
        if owns_tasks:
            lines.append("برای دیدن کارهای واگذارشده می‌توانید «وظایف من» را در چت بفرستید.")
        self.reply("\n".join(lines), rows)

    def page(self, query, page, action, label, open_action, *, back=None, heading=None):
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
        prompt = "انتخاب کنید." if items else "موردی پیدا نشد."
        self.reply(f"{heading}\n{prompt}" if heading else prompt, rows + (back or CANCEL))

    def start_feedback(self, data=None, page=0):
        current = self.state()
        if data is None and current is not None and "token" in current.data:
            self.resume_feedback()
            return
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
                  lambda item: item.name, f"project:{token}", back=DRAFT_CANCEL)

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
                   [[(label, f"category:{token}:{key}")] for key, label in CATEGORIES.items()] + DRAFT_CANCEL)

    def feedback_prompt(self, step, data):
        token = data["token"]
        keys = data.get("attachments", [])
        if step == "title":
            self.reply("موضوع را در یک خط بنویسید. مثلاً «خطا در ورود به سامانه».", DRAFT_CANCEL)
        elif step == "description":
            self.reply("توضیح اختیاری است. می‌توانید آن را بفرستید یا این مرحله را رد کنید.",
                       [[("بدون توضیح", f"skipdesc:{token}")]] + DRAFT_CANCEL)
        elif step == "attachment_choice":
            self.reply("آیا فایل، تصویر یا ویدیو برای این فیدبک دارید؟",
                       [[("پیوست دارم", f"addfiles:{token}"), ("بدون پیوست", f"nofiles:{token}")]] + DRAFT_CANCEL)
        elif step == "files":
            if keys:
                body = f"{fa(len(keys))} پیوست دریافت شد. اگر فایل دیگری دارید بفرستید. در پایان «اتمام پیوست‌ها» را بزنید."
                rows = [[("اتمام پیوست‌ها", f"finishfiles:{token}")]]
            else:
                body = "فایل، تصویر یا ویدیو را همین‌جا بفرستید."
                rows = [[("ادامه بدون پیوست", f"nofiles:{token}")]]
            self.reply(body, rows + DRAFT_CANCEL)
        elif step == "confirm":
            project = self.db.get(Project, data["project_id"])
            center = self.db.get(Center, data["center_id"]) if data.get("center_id") else None
            names = [self.db.get(Attachment, key).original_name[:100] for key in keys]
            files = "\n".join(f"• {name}" for name in names) or "ندارد"
            self.reply(f"پیش‌نمایش فیدبک\nپروژه: {project.name}\nمرکز: {center.name if center else '—'}\n"
                       f"دسته: {CATEGORIES[data['category']]}\nعنوان: {data['title']}\n"
                       f"توضیح: {data.get('description') or 'ندارد'}\nپیوست‌ها:\n{files}",
                       [[("ثبت نهایی", f"confirm:{token}"), ("افزودن پیوست", f"files:{token}")]] + DRAFT_CANCEL)

    def resume_feedback(self):
        current = self.state()
        require(current is not None and "token" in current.data, "پیش‌نویسی برای ادامه وجود ندارد.")
        if current.step == "project":
            self.start_feedback(current.data)
        elif current.step == "center":
            self.centers(current.data, 0)
        elif current.step == "category":
            self.choose_center(current.data, current.data.get("center_id"))
        else:
            self.feedback_prompt(current.step, current.data)

    def wizard(self, parts, body, media):
        state = self.state()
        require(state is not None and "token" in state.data, "این فرم بسته شده است.")
        data = dict(state.data)
        if parts:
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
            self.feedback_prompt("title", data)
        elif not parts and state.step == "title" and body:
            data["title"] = clean(body, 150)
            self.step("description", data)
            self.feedback_prompt("description", data)
        elif state.step == "description" and (action == "skipdesc" or (not parts and body)):
            data["description"] = "" if action == "skipdesc" else clean(body, 2000)
            self.step("attachment_choice", data)
            self.feedback_prompt("attachment_choice", data)
        elif action == "addfiles" and state.step == "attachment_choice":
            self.step("files", data)
            self.feedback_prompt("files", data)
        elif not parts and state.step == "files" and media:
            keys = list(data.get("attachments", []))
            require(len(keys) < 5, "حداکثر ۵ پیوست برای هر فیدبک مجاز است.")
            keys.append(self.attachments.save(self.s, *media))
            data["attachments"] = keys
            self.step("files", data)
            self.feedback_prompt("files", data)
        elif (action == "nofiles" and state.step in {"attachment_choice", "files"}) or (
            action in {"finishfiles", "preview"} and state.step == "files"
        ):
            require(action != "nofiles" or not data.get("attachments"), "برای ادامه «اتمام پیوست‌ها» را بزنید.")
            require(action != "finishfiles" or data.get("attachments"), "ابتدا یک پیوست بفرستید.")
            self.step("confirm", data)
            self.feedback_prompt("confirm", data)
        elif action == "files" and state.step == "confirm":
            self.step("files", data)
            self.feedback_prompt("files", data)
        elif action == "confirm" and state.step == "confirm":
            item = self.s.new_feedback(data)
            for key in data.get("attachments", []):
                attachment = self.db.get(Attachment, key)
                require(attachment.owner_id == self.actor.id and attachment.feedback_id is None and attachment.task_id is None)
                attachment.feedback_id = item.id
                audit(self.db, self.actor, "attachment_added", feedback_id=item.id, key=key)
            self.reset()
            self.reply(item_message(self.db, item, f"فیدبک ثبت شد. شمارهٔ پیگیری: {item.ticket_number}"),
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
        self.reply("مرکز را انتخاب کنید.", rows + [[("بدون مرکز", f"center:{token}:0")]] + DRAFT_CANCEL)

    def show(self, kind, item_id):
        is_task = kind == "task"
        item = self.s.task(item_id) if is_task else self.s.feedback(item_id)
        operational = "operate" in self.s.permissions
        rows = []
        if is_task:
            heading = f"وظیفهٔ {fa(item.id)}"
            rows += [[("نظر فنی", f"note:task:{item.id}"), ("ارسال پیوست", f"upload:{item.id}")]]
            if item.feedback_id is not None and (operational or item.assignee_id == self.actor.id):
                rows.append([("فیدبک مرتبط", f"feedback:{item.feedback_id}")])
            transitions = self.s.task_transitions(item)
            if operational and item.status != "DONE" and (item.status != "READY_FOR_APPROVAL" or item.tester_id is None):
                rows.append([("واگذاری", f"assign:{item.id}:0")])
            for status in sorted(transitions):
                label = {"READY_FOR_APPROVAL": "تأیید تست", "DONE": "تأیید نهایی",
                         "CHANGES_REQUESTED": "نیازمند اصلاح"}.get(status, STATUSES[status])
                if item.status == "ASSIGNED" and status == "IN_PROGRESS":
                    label = "پذیرش و شروع"
                rows.append([(label, f"ts:{item.id}:{status}")])
        else:
            heading = f"{item.ticket_number} · {CATEGORIES[item.category]}\nثبت‌کننده: {self.s.user(item.reporter_id).name}"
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
        rows.append([("تاریخچهٔ نظرها", f"notes:{kind}:{item.id}"), ("پیوست‌ها", f"attachments:{kind}:{item.id}:0")])
        rows.append([("بک‌لاگ من", "backlog")])
        priority = f"\nاولویت: {PRIORITIES[item.priority]}" if operational or is_task else ""
        if item.project_id is not None:
            priority += f"\nپروژه: {self.db.get(Project, item.project_id).name}"
        if is_task and item.assignee_id and operational:
            priority += f"\nمسئول: {self.s.user(item.assignee_id).name}"
        if is_task and item.tester_id and operational:
            priority += f"\nمسئول تست: {self.s.user(item.tester_id).name}"
        if is_task and operational and item.tester_id is None and item.status in {"TESTING", "READY_FOR_APPROVAL"}:
            priority += "\nبرای شروع تست، از دکمهٔ «واگذاری» استفاده کنید."
        if not is_task and self.s.state.show_assignee and item.reporter_id == self.actor.id:
            assignee_id = self.db.scalar(select(Task.assignee_id).where(Task.feedback_id == item.id))
            if assignee_id:
                priority += f"\nمسئول: {self.s.user(assignee_id).name}"
        self.reply(f"{heading}\n{item.title}\n{item.description}\n"
                   f"وضعیت: {STATUSES[item.status]}{priority}\nثبت: {date(item.created_at)}", rows + CANCEL)

    def comment_history(self, kind, item_id):
        require(kind in {"task", "feedback"})
        is_task = kind == "task"
        item = self.s.task(item_id) if is_task else self.s.feedback(item_id)
        column = Comment.task_id if is_task else Comment.feedback_id
        query = select(Comment, User.name).join(User, User.id == Comment.author_id).where(column == item_id)
        if not is_task and "operate" not in self.s.permissions:
            query = query.where(Comment.internal.is_(False))
        entries = [
            f"{date(comment.created_at)} · {author}\n{comment.body}"
            for comment, author in self.db.execute(query.order_by(Comment.created_at, Comment.id))
        ]
        heading = f"تاریخچهٔ نظرهای وظیفهٔ {fa(item_id)}" if is_task else f"تاریخچهٔ نظرهای {item.ticket_number}"
        return heading, "\n\n".join(entries) or "نظری ثبت نشده است."

    def notes(self, kind, item_id):
        heading, history = self.comment_history(kind, item_id)
        message = f"{heading}\n\n{history}"
        if len(message.encode("utf-16-le")) // 2 < 4096:
            self.reply(message, [[("بازگشت", f"{kind}:{item_id}")]])
            return
        self.db.add(Outbox(method="comment_history", payload={
            "chat_id": self.actor.bale_id, "kind": kind, "item_id": item_id,
        }))

    def report(self, developer_id=None):
        feedback, tasks = self.s.report(developer_id)
        lines = ["گزارش فیدبک", *(f"{STATUSES[key]}: {fa(value)}" for key, value in feedback),
                 "گزارش وظایف", *(f"{STATUSES[key]}: {fa(value)}" for key, value in tasks)]
        self.reply("\n".join(lines), CANCEL)

    def project_dashboard(self, project_id, year, month):
        period = backlog_period(year, month)
        require(period is not None)
        project, queries = self.s.project_report(project_id, period)
        label = f"{MONTHS[month - 1]} {fa(year)}" if month else f"سال {fa(year)}"
        rows = []
        for key, title in PROJECT_REPORT_ROWS.items():
            count = self.db.scalar(select(func.count()).select_from(queries[key].subquery()))
            rows.append([(f"{title} · {fa(count)}", f"pritems:{project_id}:{year}:{month}:{key}:0")])
        rows.extend([[("تغییر دورهٔ تکمیل", f"prmonths:{project_id}:{year}")],
                     [("انتخاب پروژه", "reportprojects:0")]])
        self.reply(f"وضعیت پروژهٔ {project.name}\nدورهٔ تکمیل: {label}\n"
                   "چهار دستهٔ اول وضعیت فعلی پروژه را نشان می‌دهند.", rows)

    def project_report_items(self, project_id, year, month, category, page):
        period = backlog_period(year, month)
        require(period is not None and category in PROJECT_REPORT_ROWS)
        project, queries = self.s.project_report(project_id, period)
        kind = "feedback" if category == "new" else "task"
        model = Feedback if kind == "feedback" else Task
        self.page(queries[category].order_by(model.updated_at.desc(), model.id.desc()), page,
                  f"pritems:{project_id}:{year}:{month}:{category}",
                  lambda item: self.report_item_label(kind, item), kind,
                  back=[[("بازگشت به وضعیت پروژه", f"prview:{project_id}:{year}:{month}")]],
                  heading=f"{project.name} · {PROJECT_REPORT_ROWS[category]}")

    def project_report_months(self, project_id, year):
        self.s.check("operate")
        require(self.db.get(Project, project_id) is not None, "پروژه یافت نشد.")
        require(year > 0)
        backlog_period(year, 0)
        buttons = [(name, f"prview:{project_id}:{year}:{index}") for index, name in enumerate(MONTHS, 1)]
        rows = [buttons[index:index + 3] for index in range(0, len(buttons), 3)]
        navigation = [("سال قبل", f"prmonths:{project_id}:{year - 1}")] if year > 1 else []
        if year < jalali(now()).year:
            navigation.append(("سال بعد", f"prmonths:{project_id}:{year + 1}"))
        rows.append([("کل سال", f"prview:{project_id}:{year}:0")])
        if navigation:
            rows.append(navigation)
        rows.append([("انتخاب پروژه", "reportprojects:0")])
        self.reply(f"دورهٔ تکمیل در سال {fa(year)}", rows)

    def actions_report(self):
        queues = self.s.action_queues()
        rows = []
        for key, title in ACTION_QUEUE_TITLES.items():
            count = self.db.scalar(select(func.count()).select_from(queues[key].subquery()))
            rows.append([(f"{title} · {fa(count)}", f"actionitems:{key}:0")])
        self.reply("نیازمند اقدام", rows + [[("گزارش مدیریتی", "reports")]])

    def action_items(self, key, page):
        queues = self.s.action_queues()
        require(key in queues)
        kind = "feedback" if key == "new" else "task"
        model = Feedback if kind == "feedback" else Task
        self.page(queues[key].order_by(model.updated_at, model.id), page, f"actionitems:{key}",
                  lambda item: self.report_item_label(kind, item), kind,
                  back=[[("بازگشت به نیازمند اقدام", "actionsreport")]], heading=ACTION_QUEUE_TITLES[key])

    def stale_stage(self, item):
        if isinstance(item, Feedback):
            owner = self.s.user(item.reporter_id).name if item.status == "NEEDS_INFORMATION" else "مدیریت"
            if item.status == "CONVERTED_TO_TASK":
                task = self.db.scalar(select(Task).where(Task.feedback_id == item.id))
                if task:
                    _, owner = self.stale_stage(task)
            return f"فیدبک: {STATUSES[item.status]}", owner
        if item.status == "TESTING" or (item.status == "READY_FOR_APPROVAL" and item.tester_id is None):
            if item.tester_id:
                return "در انتظار تست", self.s.user(item.tester_id).name
            return "در انتظار واگذاری تست", "مدیریت"
        if item.status == "READY_FOR_APPROVAL":
            return "در انتظار تأیید نهایی", "مدیریت"
        if item.assignee_id is None:
            return "در انتظار واگذاری توسعه", "مدیریت"
        return f"وظیفه: {STATUSES[item.status]}", self.s.user(item.assignee_id).name

    def stale_report(self, days, page):
        require(days in {3, 5, 7, 14} and 0 <= page <= 1000000)
        items = self.s.stale_items(days)
        current = now()
        counts = {}
        for item, _ in items:
            stage, _ = self.stale_stage(item)
            counts[stage] = counts.get(stage, 0) + 1
        lines = [f"موارد بیش از {fa(days)} روز در مرحلهٔ فعلی: {fa(len(items))}"]
        lines.extend(f"{stage}: {fa(count)}" for stage, count in counts.items())
        rows = []
        for item, since in items[page * 6:page * 6 + 6]:
            kind = "feedback" if isinstance(item, Feedback) else "task"
            reference = item.ticket_number if kind == "feedback" else f"وظیفهٔ {fa(item.id)}"
            stage, owner = self.stale_stage(item)
            age = (current - since.replace(tzinfo=since.tzinfo or timezone.utc)).days
            lines.append(f"\n{reference} · {item.title}\n{stage} · {fa(age)} روز · مسئول: {owner}")
            rows.append([(f"باز کردن {reference}", f"{kind}:{item.id}")])
        navigation = [("قبلی", f"stale:{days}:{page - 1}")] if page else []
        if (page + 1) * 6 < len(items):
            navigation.append(("بعدی", f"stale:{days}:{page + 1}"))
        if navigation:
            rows.append(navigation)
        rows.append([(f"{fa(value)} روز", f"stale:{value}:0") for value in (3, 5, 7, 14)])
        self.reply("\n".join(lines), rows + [[("گزارش مدیریتی", "reports")]])

    def monthly_trend(self, project_id, year, month, page):
        period = backlog_period(year, month)
        require(period is not None and 0 <= page <= 1000000)
        project, totals, people = self.s.monthly_trend(project_id, period)
        label = f"{MONTHS[month - 1]} {fa(year)}" if month else f"سال {fa(year)}"
        lines = [f"روند ماهانه · {label}", f"پروژه: {project.name if project else 'همهٔ پروژه‌ها'}", ""]
        for title, total in zip(("فیدبک ثبت‌شده", "فیدبک حل‌شده", "وظیفهٔ تکمیل‌شده", "بازگشت برای اصلاح"), totals):
            lines.append(f"{title}: {fa(total)}")
        lines.extend(["", "آمار کاربران · فیدبک ثبت‌شده / وظیفهٔ واگذارشده برای توسعه یا تست"])
        start = page * 8
        current = people[start:start + 8]
        lines.extend(f"{user.name} · شناسهٔ {fa(user.id)}: {fa(feedback)} / {fa(tasks)}"
                     for user, feedback, tasks in current)
        if not current:
            lines.append("در این دوره موردی ثبت نشده است.")
        prefix = f"trend:{project_id}:{year}:{month}"
        navigation = [("قبلی", f"{prefix}:{page - 1}")] if page else []
        if start + 8 < len(people):
            navigation.append(("بعدی", f"{prefix}:{page + 1}"))
        rows = [navigation] if navigation else []
        rows += [[("پروژه", f"trendprojects:{year}:{month}:0"), ("ماه و سال", f"trendmonths:{project_id}:{year}")],
                 [("گزارش مدیریتی", "reports")]]
        self.reply("\n".join(lines), rows)

    def trend_months(self, project_id, year):
        self.s.check("operate")
        require(year > 0)
        backlog_period(year, 0)
        buttons = [(name, f"trend:{project_id}:{year}:{month}:0") for month, name in enumerate(MONTHS, 1)]
        rows = [buttons[index:index + 3] for index in range(0, len(buttons), 3)]
        navigation = [("سال قبل", f"trendmonths:{project_id}:{year - 1}")] if year > 1 else []
        if year < jalali(now()).year:
            navigation.append(("سال بعد", f"trendmonths:{project_id}:{year + 1}"))
        rows.append([("کل سال", f"trend:{project_id}:{year}:0:0")])
        if navigation:
            rows.append(navigation)
        self.reply(f"ماه گزارش در سال {fa(year)} را انتخاب کنید.", rows + [[("گزارش مدیریتی", "reports")]])

    def history(self, feedback_id):
        item, events = self.s.feedback_history(feedback_id)
        heading = (f"چرخهٔ پیگیری {item.ticket_number}\nثبت‌کننده: {self.s.user(item.reporter_id).name}"
                   f"\nوضعیت فعلی: {STATUSES[item.status]}")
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
        if body in {"/cancel", "لغو"}:
            self.reset()
            self.menu()
            return
        if body in {"/start", "/menu", "منو", "منوی اصلی"} or parts == ["menu"]:
            self.menu()
            return
        if self.actor.status == AWAITING_NAME:
            if body and not parts:
                self.s.request_membership(body)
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
        if action in {"projects", "project", "centers", "center", "category", "skipdesc",
                      "addfiles", "nofiles", "finishfiles", "preview", "files", "confirm"}:
            self.wizard(parts, body, media)
        elif action == "resume_draft":
            self.resume_feedback()
        elif action == "cancel_draft":
            current = self.state()
            require(current is not None and "token" in current.data, "فرم فعالی برای لغو وجود ندارد.")
            self.reset()
            self.menu()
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
            kind, category, page, *_ = args
            self.page(self.s.backlog(kind, category), int(page), f"backloglist:{kind}:{category}",
                      lambda item: self.report_item_label(kind, item),
                      kind, back=[[("بازگشت به بک‌لاگ", "backlog")]])
        elif action == "myreports":
            self.reply("گزارش من", [[("فیدبک‌های من", "mrlist:feedback:0:0:0:0"),
                                     ("وظایف من", "mrlist:task:0:0:0:0")]] + CANCEL)
        elif action == "mrlist":
            kind, project, year, month, page = args
            self.personal_report_list(kind, int(page), int(project), int(year), int(month))
        elif action == "mrprojects":
            kind, year, month, page = args
            self.s.personal_report(kind)
            self.page(select(Project).order_by(Project.name, Project.id), int(page),
                      f"mrprojects:{kind}:{year}:{month}", lambda project: project.name,
                      f"mrproject:{kind}:{year}:{month}",
                      back=[[("همهٔ پروژه‌ها", f"mrlist:{kind}:0:{year}:{month}:0")],
                            [("بازگشت به گزارش من", "myreports")]], heading="پروژه را انتخاب کنید.")
        elif action == "mrproject":
            kind, year, month, project = args
            self.personal_report_list(kind, 0, int(project), int(year), int(month))
        elif action == "mryears":
            kind, project, page = args
            self.personal_report_years(kind, int(project), int(page))
        elif action == "mrmonths":
            kind, project, year = args
            self.personal_report_months(kind, int(project), int(year))
        elif action in {"mine", "incoming", "feedbacks", "tasks", "mytasks", "users", "pending"}:
            self.list_items(action, int(args[0]))
        elif action in {"feedback", "task"}:
            self.show(action, int(args[0]))
        elif action == "notes":
            self.notes(args[0], int(args[1]))
        elif action == "attachments":
            kind, raw_id, raw_page = args
            self.attachment_list(kind, int(raw_id), int(raw_page))
        elif action == "file":
            key, *context = args
            self.attachments.deliver(self.s, key, int(context[0]) if context else None)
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
        elif action in {"assign", "testers"}:
            self.s.check("operate")
            task_id, page = map(int, args)
            task = self.s.task(task_id)
            if action == "testers":
                require(task.status in {"TESTING", "READY_FOR_APPROVAL"})
            self.page(self.s.assignment_candidates(task), page, f"assign:{task_id}",
                      lambda user: f"{user.name} · {fa(user.id)}", f"assignee:{task_id}",
                      back=[[("بازگشت به وظیفه", f"task:{task_id}")]])
        elif action in {"assignee", "tester"}:
            task_id, user_id = map(int, args)
            if action == "tester":
                require(self.s.task(task_id).status in {"TESTING", "READY_FOR_APPROVAL"})
            self.s.assign(task_id, user_id)
            self.show("task", task_id)
        elif action == "testqueue":
            category, page = args
            if category == "mine":
                self.list_items("mytasks", int(page))
            else:
                self.page(self.s.test_queue(category), int(page), f"testqueue:{category}",
                          lambda task: f"{fa(task.id)} · {task.title}", "task")
        elif action == "reports":
            self.s.check("operate")
            self.reply("گزارش مدیریتی", [[("خلاصه", "report"), ("وضعیت پروژه‌ها", "reportprojects:0"),
                                   ("توسعه‌دهندگان", "reportdevs:0")], [("روند ماهانه", "trendstart")],
                                   [("نیازمند اقدام", "actionsreport"), ("گلوگاه‌ها و موارد راکد", "stale:5:0")]] + CANCEL)
        elif action == "actionsreport":
            self.actions_report()
        elif action == "actionitems":
            key, page = args
            self.action_items(key, int(page))
        elif action == "stale":
            self.stale_report(*map(int, args))
        elif action == "trendstart":
            today = jalali(now())
            self.monthly_trend(0, today.year, today.month, 0)
        elif action == "trend":
            self.monthly_trend(*map(int, args))
        elif action == "trendmonths":
            self.trend_months(*map(int, args))
        elif action == "trendprojects":
            self.s.check("operate")
            year, month, page = map(int, args)
            self.page(select(Project).order_by(Project.name, Project.id), page, f"trendprojects:{year}:{month}",
                      lambda project: project.name, f"trendproject:{year}:{month}",
                      back=[[("همهٔ پروژه‌ها", f"trend:0:{year}:{month}:0")], [("گزارش مدیریتی", "reports")]])
        elif action == "trendproject":
            year, month, project_id = map(int, args)
            self.monthly_trend(project_id, year, month, 0)
        elif action in {"reportprojects", "reportdevs"}:
            self.s.check("operate")
            query = select(Project).order_by(Project.id) if action == "reportprojects" else self.developers()
            self.page(query, int(args[0]), action, lambda item: item.name, action + "item")
        elif action == "report":
            self.report()
        elif action == "reportprojectsitem":
            today = jalali(now())
            self.project_dashboard(int(args[0]), today.year, today.month)
        elif action == "prview":
            self.project_dashboard(*map(int, args))
        elif action == "pritems":
            project, year, month, category, page = args
            self.project_report_items(int(project), int(year), int(month), category, int(page))
        elif action == "prmonths":
            self.project_report_months(*map(int, args))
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
        if self.s.permissions & {"operate", "develop"} or self.db.scalar(self.s.my_tasks().limit(1)) is not None:
            kinds.append(("task", "وظیفه"))
        for kind, label in kinds:
            rows.extend([[(f"{label} بررسی‌نشده", f"backloglist:{kind}:unread:0")],
                         [(f"{label} جاری", f"backloglist:{kind}:open:0"),
                          (f"{label} بسته‌شده", f"backloglist:{kind}:closed:0")]])
        self.reply("بک‌لاگ من\nفیدبک تازه تا شروع بررسی در «بررسی‌نشده» می‌ماند. "
                   "وظیفه پس از پذیرش مسئول به «جاری» منتقل می‌شود.",
                   rows + [[("منوی اصلی", "menu")]])

    def feedback_label(self, item):
        return f"{item.ticket_number} · {self.s.user(item.reporter_id).name} · {item.title}"

    def report_item_label(self, kind, item):
        label = self.feedback_label(item) if kind == "feedback" else item.title
        return f"{STATUSES[item.status]} · {label}"

    def personal_report_list(self, kind, page, project_id, year, month):
        require(project_id >= 0)
        query = self.s.personal_report(kind, project_id=project_id or None, period=backlog_period(year, month))
        project = self.db.get(Project, project_id) if project_id else None
        require(not project_id or project is not None, "پروژه یافت نشد.")
        period_label = (f"{MONTHS[month - 1]} {fa(year)}" if month else f"سال {fa(year)}") if year else "همهٔ تاریخ‌ها"
        label = "وظایف من" if kind == "task" else "فیدبک‌های من"
        heading = f"{label}\n{project.name if project else 'همهٔ پروژه‌ها'} · {period_label}"
        filters = [[("نام پروژه", f"mrprojects:{kind}:{year}:{month}:0"),
                    ("ماه و سال ثبت", f"mryears:{kind}:{project_id}:0")]]
        if project_id or year:
            filters.append([("حذف فیلترها", f"mrlist:{kind}:0:0:0:0")])
        filters.append([("بازگشت به گزارش من", "myreports")])
        self.page(query, page, f"mrlist:{kind}:{project_id}:{year}:{month}",
                  lambda item: self.report_item_label(kind, item),
                  kind, back=filters, heading=heading)

    def personal_report_years(self, kind, project_id, page):
        require(0 <= page <= 1000)
        allowed = self.s.personal_report(kind, project_id=project_id or None).order_by(None).subquery()
        oldest, latest = self.db.execute(select(func.min(allowed.c.created_at), func.max(allowed.c.created_at))).one()
        current_year = jalali(now()).year
        first = jalali(oldest).year if oldest else current_year
        last = max(current_year, jalali(latest).year) if latest else current_year
        top = last - 8 * page
        years = range(top, max(first - 1, top - 8), -1)
        rows = [[(fa(year), f"mrmonths:{kind}:{project_id}:{year}")] for year in years]
        navigation = []
        if page:
            navigation.append(("سال‌های جدیدتر", f"mryears:{kind}:{project_id}:{page - 1}"))
        if top - 8 >= first:
            navigation.append(("سال‌های قدیمی‌تر", f"mryears:{kind}:{project_id}:{page + 1}"))
        if navigation:
            rows.append(navigation)
        rows.append([("همهٔ تاریخ‌ها", f"mrlist:{kind}:{project_id}:0:0:0")])
        self.reply("سال شمسیِ ثبت را انتخاب کنید.", rows)

    def personal_report_months(self, kind, project_id, year):
        self.s.personal_report(kind)
        require(year > 0)
        backlog_period(year, 0)
        prefix = f"mrlist:{kind}:{project_id}:{year}"
        buttons = [(name, f"{prefix}:{month}:0") for month, name in enumerate(MONTHS, 1)]
        rows = [buttons[index:index + 3] for index in range(0, len(buttons), 3)]
        rows.extend([[("کل سال", f"{prefix}:0:0")],
                     [("انتخاب سال", f"mryears:{kind}:{project_id}:0")]])
        self.reply(f"ماه ثبت در سال {fa(year)} را انتخاب کنید.", rows)

    def developers(self):
        from app.models import RoleAssignment

        return select(User).join(RoleAssignment).where(
            User.status == "ACTIVE", RoleAssignment.role == "DEVELOPER").order_by(User.id)

    def attachment_list(self, kind, item_id, page):
        require(0 <= page <= 1000000)
        if kind == "task":
            item = self.s.task(item_id)
            suffix = f":{item.id}"
        else:
            item = self.s.feedback(item_id)
            suffix = ""
        items = self.db.scalars(select(Attachment).where(attachment_scope(item))
                                .order_by(Attachment.created_at.desc(), Attachment.key)
                                .offset(8 * page).limit(9)).all()
        rows = [[(file.original_name[:55], f"file:{file.key}{suffix}")] for file in items[:8]]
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
                      lambda user: f"{fa(user.id)} · {user.name or 'نام ثبت نشده'} · {USER_STATUSES[user.status]}", "user")
        elif action in {"tasks", "mytasks"}:
            query = select(Task)
            if action == "mytasks":
                query = self.s.my_tasks()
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
                      self.feedback_label, "feedback")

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
                if status in {"BLOCKED", "CHANGES_REQUESTED", "READY_FOR_APPROVAL"}:
                    task = self.s.task(item_id)
                    require(status in self.s.task_transitions(task), "تغییر وضعیت مجاز نیست.")
                    self.step("task_reason", {"id": item_id, "status": status})
                    self.reply("نظر فنی و نتیجهٔ تست را بنویسید." if status == "READY_FOR_APPROVAL"
                               else "دلیل یا توضیح را بنویسید.", CANCEL)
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
            if data["status"] == "CHANGES_REQUESTED" and "operate" not in self.s.permissions:
                self.reply("نتیجهٔ «نیازمند اصلاح» ثبت شد و وظیفه به مسئول توسعه برگشت.",
                           [[("وظایف من", "mytasks:0")]])
            else:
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
        self.reply(f"{fa(user.id)} · {user.name or 'نام ثبت نشده'}\nوضعیت: {USER_STATUSES[user.status]}\nنقش‌ها: {labels}", rows + CANCEL)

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
