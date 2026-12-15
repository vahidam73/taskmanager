from datetime import datetime, timedelta
from unicodedata import category

from sqlalchemy import and_, case, delete, func, or_, select

from app.models import (
    Attachment, Audit, Center, Comment, Feedback, Outbox, Project, RoleAssignment,
    RolePermission, SystemState, Task, User, now,
)

ROLE_PERMISSIONS = {
    "OWNER": {"operate", "owner", "submit", "develop", "archive", "projects", "manual"},
    "TECH_LEAD": {"operate", "manual"},
    "DEPUTY": {"operate", "manual"},
    "DEVELOPER": {"develop"},
    "REPORTER": {"submit"},
}
PRIVILEGED = {"OWNER", "TECH_LEAD", "DEPUTY"}
AWAITING_NAME = "AWAITING_NAME"
DELEGABLE = {"archive", "projects"}
CATEGORIES = {
    "BUG": "گزارش خطا", "FEATURE": "درخواست قابلیت جدید",
    "IMPROVEMENT": "پیشنهاد بهبود", "QUESTION": "سؤال یا ابهام", "OTHER": "سایر",
}
SOURCES = {"BALE_BOT": "بله", "PHONE": "تلفنی", "IN_PERSON": "حضوری",
           "PROJECT_VISIT": "بازدید پروژه", "OTHER": "سایر"}
PRIORITIES = {"LOW": "کم", "NORMAL": "عادی", "HIGH": "زیاد", "URGENT": "فوری"}
STATUSES = {
    "NEW": "جدید", "UNDER_REVIEW": "در حال بررسی", "NEEDS_INFORMATION": "نیازمند اطلاعات",
    "APPROVED": "تأیید شده", "REJECTED": "رد شده", "CONVERTED_TO_TASK": "تبدیل به وظیفه",
    "DUPLICATE": "تکراری", "RESOLVED": "حل شده", "ARCHIVED": "بایگانی شده",
    "OPEN": "باز", "ASSIGNED": "واگذار شده", "IN_PROGRESS": "در حال انجام",
    "BLOCKED": "دارای مانع", "TESTING": "آمادهٔ تست", "CHANGES_REQUESTED": "نیازمند اصلاح",
    "READY_FOR_APPROVAL": "آمادهٔ تأیید نهایی", "DONE": "تکمیل شده",
}
FEEDBACK_TRANSITIONS = {
    "NEW": {"UNDER_REVIEW", "NEEDS_INFORMATION", "APPROVED", "REJECTED", "DUPLICATE"},
    "UNDER_REVIEW": {"NEEDS_INFORMATION", "APPROVED", "REJECTED", "DUPLICATE"},
    "NEEDS_INFORMATION": {"UNDER_REVIEW", "APPROVED", "REJECTED", "DUPLICATE"},
    "APPROVED": {"RESOLVED", "ARCHIVED"},
    "REJECTED": {"ARCHIVED"}, "DUPLICATE": {"ARCHIVED"}, "RESOLVED": {"ARCHIVED"},
}
DEVELOPER_TRANSITIONS = {
    "ASSIGNED": {"IN_PROGRESS"}, "IN_PROGRESS": {"BLOCKED", "TESTING"},
    "BLOCKED": {"IN_PROGRESS", "TESTING"}, "CHANGES_REQUESTED": {"IN_PROGRESS", "BLOCKED", "TESTING"},
}
TEST_HANDOFF = {"TESTING", "READY_FOR_APPROVAL"}


class RuleError(ValueError):
    pass


def require(condition, message="دسترسی ندارید."):
    if not condition:
        raise RuleError(message)


def clean(value, limit):
    value = value.strip()
    require(0 < len(value) <= limit, f"متن باید بین ۱ تا {limit} نویسه باشد.")
    return value


def audit(db, actor, action, **details):
    db.add(Audit(actor_id=actor.id, action=action, details=details))


def send(db, chat_id, message, rows=None):
    payload = {"chat_id": chat_id, "text": message}
    if rows:
        payload["reply_markup"] = {"inline_keyboard": [
            [{"text": title, "callback_data": data} for title, data in row] for row in rows
        ]}
    db.add(Outbox(method="sendMessage", payload=payload))


def notify(db, user_id, message):
    send(db, db.get(User, user_id).bale_id, message)


def attachment_scope(item):
    if isinstance(item, Feedback):
        return Attachment.feedback_id == item.id
    own_files = Attachment.task_id == item.id
    if item.feedback_id is None:
        return own_files
    return or_(own_files, Attachment.feedback_id == item.feedback_id)


def item_message(db, item, message):
    comment_item = Comment.task_id if isinstance(item, Task) else Comment.feedback_id
    has_attachment = db.scalar(select(select(Attachment.key).where(attachment_scope(item)).exists()))
    has_note = db.scalar(select(select(Comment.id).where(
        comment_item == item.id, Comment.internal.is_(True)
    ).exists()))
    project = db.get(Project, item.project_id) if item.project_id is not None else None
    heading = [message]
    if isinstance(item, Feedback):
        heading.append(f"ثبت‌کننده: {db.get(User, item.reporter_id).name}")
    return "\n".join((
        *heading, f"پروژه: {project.name if project else 'تعیین نشده'}",
        f"پیوست: {'دارد' if has_attachment else 'ندارد'}",
        f"نظر فنی: {'دارد' if has_note else 'ندارد'}",
    ))


def notify_item(db, user_id, item, message, rows=None):
    send(db, db.get(User, user_id).bale_id, item_message(db, item, message), rows)


class DelegationService:
    def __init__(self, service):
        self.service = service

    def change(self, action, minutes=0, delay=0, grants=()):
        service = self.service
        state = service.state
        current = now()
        if action == "emergency":
            require("DEPUTY" in service.roles)
            require(0 < minutes <= state.emergency_minutes, "مدت اضطراری مجاز نیست.")
            require(not state.delegation or datetime.fromisoformat(state.delegation["end"]) <= current,
                    "یک دورهٔ واگذاری ثبت شده است.")
            grants = state.emergency_grants
            require(bool(grants), "مجوز اضطراری پیکربندی نشده است.")
            delay = 0
        else:
            service.check("owner")
        previous = state.delegation
        if action == "stop":
            state.delegation = None
        else:
            require(0 < minutes <= 10080 and 0 <= delay <= 43200 and set(grants) <= DELEGABLE,
                    "مدت، زمان شروع یا مجوز واگذاری نامعتبر است.")
            start = current + timedelta(minutes=delay)
            state.delegation = {"start": start.isoformat(),
                                "end": (start + timedelta(minutes=minutes)).isoformat(),
                                "grants": list(grants)}
        audit(service.db, service.actor, "delegation_" + action, previous=previous, current=state.delegation)
        if action == "emergency":
            owner = service.db.scalar(select(RoleAssignment.user_id).where(RoleAssignment.role == "OWNER"))
            notify(service.db, owner, "معاون واگذاری اضطراری را فعال کرد.")


class Service:
    def __init__(self, db, actor, state):
        self.db = db
        self.actor = actor
        self.state = state
        self.roles = set()
        self.permissions = set()
        if actor.status == "ACTIVE":
            self.roles = set(db.scalars(select(RoleAssignment.role).where(RoleAssignment.user_id == actor.id)))
            self.permissions = set(db.scalars(
                select(RolePermission.permission).where(RolePermission.role.in_(self.roles))
            ))
            delegation = state.delegation
            if "DEPUTY" in self.roles and delegation:
                current = now()
                if datetime.fromisoformat(delegation["start"]) <= current < datetime.fromisoformat(delegation["end"]):
                    self.permissions.update(set(delegation["grants"]) & DELEGABLE)

    def check(self, permission):
        require(permission in self.permissions)

    def user(self, user_id):
        user = self.db.get(User, user_id)
        require(user is not None, "کاربر یافت نشد.")
        return user

    def request_membership(self, text):
        require(self.actor.status == AWAITING_NAME)
        parts = text.split()
        name = " ".join(parts)
        require(len(parts) >= 2 and len(name) <= 120 and all(
            any(char.isalpha() for char in part) and all(
                char.isalpha() or char in "-'’\u200c" or category(char).startswith("M") for char in part
            ) for part in parts
        ), "نام و نام خانوادگی را با حروف وارد کنید. نمونه: محمد احمدی")
        self.actor.name = name
        self.actor.status = "PENDING"
        audit(self.db, self.actor, "identity_registered")
        operators = self.db.scalars(select(User.bale_id).join(RoleAssignment).where(
            User.status == "ACTIVE", RoleAssignment.role.in_(PRIVILEGED)
        ).distinct())
        for operator in operators:
            send(self.db, operator, f"درخواست عضویت جدید از {name}.",
                 [[("بررسی درخواست", f"user:{self.actor.id}")]])

    def manage_user(self, user_id, action, role=None):
        self.check("operate")
        user = self.user(user_id)
        target_roles = set(self.db.scalars(select(RoleAssignment.role).where(RoleAssignment.user_id == user_id)))
        require("OWNER" not in target_roles or (
            action in {"grant", "remove"} and role == "TECH_LEAD" and "OWNER" in self.roles
        ))
        if role in PRIVILEGED or target_roles & PRIVILEGED:
            self.check("owner")
        require(role != "OWNER")
        previous = user.status
        if action == "approve":
            require(user.status in {"PENDING", "REJECTED", "DISABLED"} and role in {"REPORTER", "DEVELOPER"})
            user.status = "ACTIVE"
        elif action == "reject":
            require(user.status == "PENDING")
            user.status = "REJECTED"
        elif action == "disable":
            require(not target_roles & PRIVILEGED)
            user.status = "DISABLED"
        elif action == "remove":
            require(role in target_roles and role != "OWNER")
            require(len(target_roles) > 1, "کاربر فعال باید حداقل یک نقش داشته باشد.")
            self.db.execute(delete(RoleAssignment).where(RoleAssignment.user_id == user_id, RoleAssignment.role == role))
            if role == "DEPUTY":
                self.cancel_deputy_delegation()
        else:
            require(action == "grant" and user.status == "ACTIVE" and role in ROLE_PERMISSIONS)
        if action in {"approve", "grant"}:
            if role in PRIVILEGED:
                prior = self.db.scalar(select(RoleAssignment.user_id).where(RoleAssignment.role == role))
                if prior != user_id:
                    self.db.execute(delete(RoleAssignment).where(RoleAssignment.role == role))
                    self.db.add(RoleAssignment(user_id=user_id, role=role))
                    if role == "DEPUTY":
                        self.cancel_deputy_delegation()
                    audit(self.db, self.actor, "privileged_role_changed", user_id=user_id, previous_id=prior, role=role)
            elif role not in target_roles:
                self.db.add(RoleAssignment(user_id=user_id, role=role))
        audit(self.db, self.actor, "user_" + action, user_id=user_id, role=role, previous=previous, status=user.status)
        if action in {"reject", "disable"}:
            notify(self.db, user_id, {"reject": "درخواست عضویت رد شد.",
                                     "disable": "دسترسی شما غیرفعال شد."}[action])

    def cancel_deputy_delegation(self):
        if self.state.delegation:
            audit(self.db, self.actor, "delegation_stop",
                  previous=self.state.delegation, current=None, reason="deputy_changed")
            self.state.delegation = None

    def catalog(self, name, project_id=None, item_id=None):
        self.check("projects")
        kind = Center if project_id else Project
        name = clean(name, 120)
        query = select(kind.id).where(kind.name == name)
        if project_id:
            require(self.db.get(Project, project_id) is not None, "پروژه یافت نشد.")
            query = query.where(Center.project_id == project_id)
        existing_id = self.db.scalar(query)
        require(existing_id in {None, item_id}, "این نام قبلاً ثبت شده است.")
        if item_id:
            item = self.db.get(kind, item_id)
            require(item is not None and (not project_id or item.project_id == project_id))
            item.name = name
        else:
            item = kind(name=name, **({"project_id": project_id} if project_id else {}))
            self.db.add(item)
        self.db.flush()
        audit(self.db, self.actor, "catalog_updated", kind=kind.__tablename__, item_id=item.id, name=name)

    def feedback(self, feedback_id):
        item = self.db.get(Feedback, feedback_id)
        require(item is not None, "فیدبک یافت نشد.")
        assigned = self.db.scalar(select(Task.id).where(
            Task.feedback_id == item.id, Task.assignee_id == self.actor.id))
        require("operate" in self.permissions or
                (self.actor.status == "ACTIVE" and item.reporter_id == self.actor.id) or
                ("develop" in self.permissions and assigned is not None))
        return item

    def new_feedback(self, data):
        source = data.get("source", "BALE_BOT")
        self.check("submit" if source == "BALE_BOT" else "manual")
        require(source in SOURCES and data["category"] in CATEGORIES)
        require(self.db.get(Project, data["project_id"]) is not None, "پروژه یافت نشد.")
        center_id = data.get("center_id")
        if center_id:
            center = self.db.get(Center, center_id)
            require(center and center.project_id == data["project_id"], "مرکز نامعتبر است.")
        reporter_id = data.get("reporter_id", self.actor.id)
        require(source != "BALE_BOT" or reporter_id == self.actor.id)
        require(self.user(reporter_id).status == "ACTIVE")
        item = Feedback(reporter_id=reporter_id, project_id=data["project_id"], center_id=center_id,
                        category=data["category"], title=clean(data["title"], 150),
                        description=clean(data["description"], 2000) if data.get("description") else "", source=source)
        self.db.add(item)
        self.db.flush()
        audit(self.db, self.actor, "feedback_created", feedback_id=item.id, source=source)
        return item

    def feedback_change(self, feedback_id, status, duplicate_id=None):
        self.check("operate")
        item = self.feedback(feedback_id)
        require(status in FEEDBACK_TRANSITIONS.get(item.status, set()), "تغییر وضعیت مجاز نیست.")
        if status == "ARCHIVED":
            self.check("archive")
        if status == "DUPLICATE":
            match = self.db.get(Feedback, duplicate_id) if duplicate_id else None
            require(match and match.id != item.id and match.project_id == item.project_id
                    and match.status != "DUPLICATE", "شمارهٔ فیدبک مرجع نامعتبر است.")
            item.duplicate_of_id = duplicate_id
        self.set_feedback_status(item, status)

    def set_feedback_status(self, item, status, *, reviewed=True):
        before = item.status
        item.status = status
        if reviewed:
            item.reviewed_by = self.actor.id
            item.reviewed_at = now()
        if status == "RESOLVED":
            item.resolved_at = now()
        audit(self.db, self.actor, "feedback_status", feedback_id=item.id, before=before, after=status)
        notify_item(self.db, item.reporter_id, item,
                    f"وضعیت {item.ticket_number} به «{STATUSES[status]}» تغییر کرد.")

    def edit_feedback(self, feedback_id, title, description):
        self.check("owner")
        item = self.feedback(feedback_id)
        previous = {"title": item.title, "description": item.description}
        item.title, item.description = clean(title, 150), clean(description, 2000)
        audit(self.db, self.actor, "feedback_edited", feedback_id=item.id, previous=previous)

    def convert(self, feedback_id):
        self.check("operate")
        item = self.feedback(feedback_id)
        require(item.status == "APPROVED", "ابتدا فیدبک را تأیید کنید.")
        task = Task(feedback_id=item.id, project_id=item.project_id, title=item.title,
                    description=item.description, priority=item.priority)
        self.db.add(task)
        self.set_feedback_status(item, "CONVERTED_TO_TASK")
        self.db.flush()
        audit(self.db, self.actor, "task_created", task_id=task.id, feedback_id=item.id)
        return task

    def named_user(self, reference, *, developer=False):
        self.check("operate")
        query = select(User).where(User.status == "ACTIVE")
        if developer:
            query = query.join(RoleAssignment).where(RoleAssignment.role == "DEVELOPER")
        if reference.startswith("#"):
            query = query.where(User.id == int(reference[1:]))
        else:
            query = query.where(func.lower(User.name) == reference.lower())
        matches = self.db.scalars(query.order_by(User.id).limit(2)).all()
        require(matches, "کاربر فعال با این نام پیدا نشد.")
        require(len(matches) == 1, "چند کاربر با این نام هستند. از شناسهٔ فهرست کاربران با # استفاده کنید، مثل #۱۲.")
        return matches[0]

    def create_task(self, title, description, *, project_name=None, assignee=None):
        self.check("operate")
        project = None
        if project_name is not None:
            project = self.db.scalar(select(Project).where(Project.name == project_name))
            require(project is not None, "پروژه با این نام پیدا نشد.")
        developer = self.named_user(assignee, developer=True) if assignee else None
        task = Task(title=clean(title, 150), description=clean(description, 2000), priority="NORMAL",
                    project_id=project.id if project else None)
        self.db.add(task)
        self.db.flush()
        audit(self.db, self.actor, "task_created", task_id=task.id, project_id=task.project_id)
        if developer:
            self.assign(task.id, developer.id)
        return task

    def feedback_history(self, feedback_id):
        item = self.feedback(feedback_id)
        query = select(Audit).where(Audit.action.in_({
            "feedback_status", "task_created", "task_assigned", "task_status",
        }))
        related = Audit.details["feedback_id"].as_integer() == item.id
        task_id = self.db.scalar(select(Task.id).where(Task.feedback_id == item.id))
        if task_id is not None:
            related = or_(related, Audit.details["task_id"].as_integer() == task_id)
        events = self.db.scalars(query.where(related).order_by(Audit.id)).all()
        return item, events

    def task(self, task_id):
        task = self.db.get(Task, task_id)
        require(task is not None, "وظیفه یافت نشد.")
        require("operate" in self.permissions or
                ("develop" in self.permissions and task.assignee_id == self.actor.id) or
                (self.actor.status == "ACTIVE" and task.tester_id == self.actor.id))
        return task

    def backlog(self, kind, category):
        require(self.actor.status == "ACTIVE")
        require(kind in {"feedback", "task"} and category in {"unread", "open", "closed"})
        if kind == "task":
            model, pending, closed = Task, {"OPEN", "ASSIGNED"}, {"DONE"}
            query = select(Task)
            if "operate" not in self.permissions:
                query = self.my_tasks()
        else:
            model, pending, closed = Feedback, {"NEW"}, {"RESOLVED", "ARCHIVED", "REJECTED", "DUPLICATE"}
            query = select(Feedback)
            if "operate" not in self.permissions:
                own = Feedback.reporter_id == self.actor.id
                if "develop" in self.permissions:
                    assigned = select(Task.id).where(
                        Task.feedback_id == Feedback.id, Task.assignee_id == self.actor.id
                    ).exists()
                    own = or_(own, assigned)
                query = query.where(own)
        if category == "unread":
            query = query.where(model.status.in_(pending))
        elif category == "closed":
            query = query.where(model.status.in_(closed))
        else:
            query = query.where(model.status.not_in(pending | closed))
        return query.order_by(model.updated_at.desc(), model.id.desc())

    def personal_report(self, kind, *, project_id=None, period=None):
        require(self.actor.status == "ACTIVE" and kind in {"feedback", "task"})
        if kind == "feedback":
            model = Feedback
            query = select(Feedback).where(Feedback.reporter_id == self.actor.id)
        else:
            model = Task
            mine = Task.tester_id == self.actor.id
            if "develop" in self.permissions:
                mine = or_(mine, Task.assignee_id == self.actor.id)
            query = select(Task).where(mine)
        if project_id is not None:
            query = query.where(model.project_id == project_id)
        if period is not None:
            start, end = period
            query = query.where(model.created_at >= start, model.created_at < end)
        return query.order_by(model.created_at.desc(), model.id.desc())

    def my_tasks(self):
        require(self.actor.status == "ACTIVE")
        mine = Task.tester_id == self.actor.id
        if "develop" in self.permissions:
            mine = or_(mine, and_(Task.assignee_id == self.actor.id, Task.status.not_in(TEST_HANDOFF)))
        return select(Task).where(mine)

    def assignment_candidates(self, task):
        self.check("operate")
        query = select(User).where(User.status == "ACTIVE").order_by(User.name, User.id)
        if task.status in TEST_HANDOFF:
            if task.assignee_id is not None:
                query = query.where(User.id != task.assignee_id)
            return query
        return query.join(RoleAssignment).where(RoleAssignment.role == "DEVELOPER")

    def assign(self, task_id, user_id):
        self.check("operate")
        task = self.task(task_id)
        user = self.user(user_id)
        if task.status in TEST_HANDOFF:
            self.assign_testing(task, user)
            return
        require(user.status == "ACTIVE" and self.db.get(RoleAssignment, (user_id, "DEVELOPER")),
                "کاربر باید توسعه‌دهندهٔ فعال باشد.")
        require(task.status != "DONE", "وظیفه تکمیل شده است.")
        require(user_id != task.tester_id, "مسئول اجرا و تست باید دو نفر متفاوت باشند.")
        previous = task.assignee_id
        if previous == user_id:
            return
        task.assignee_id, task.status = user_id, "ASSIGNED"
        audit(self.db, self.actor, "task_assigned", task_id=task.id, previous=previous, assignee=user_id)
        notify_item(self.db, user_id, task, f"وظیفهٔ {task.id} به شما واگذار شد.")
        if previous:
            notify_item(self.db, previous, task, f"مسئول وظیفهٔ {task.id} تغییر کرد.")

    def assign_testing(self, task, user):
        require(user.status == "ACTIVE" and user.id != task.assignee_id,
                "تست را به یک کاربر فعال دیگر واگذار کنید.")
        require(task.status == "TESTING" or (task.status == "READY_FOR_APPROVAL" and task.tester_id is None),
                "تست این وظیفه پایان یافته است.")
        if task.tester_id == user.id:
            return
        previous = task.tester_id
        task.tester_id = user.id
        audit(self.db, self.actor, "tester_assigned", task_id=task.id, previous=previous, tester_id=user.id)
        if task.status == "READY_FOR_APPROVAL":
            task.status = "TESTING"
            audit(self.db, self.actor, "task_status", task_id=task.id,
                  before="READY_FOR_APPROVAL", after="TESTING")
        if task.status == "TESTING":
            notify_item(self.db, user.id, task, f"تست وظیفهٔ {task.id} به شما واگذار شد.",
                        [[("باز کردن وظیفه", f"task:{task.id}")]])
        if previous:
            notify_item(self.db, previous, task, f"مسئول تست وظیفهٔ {task.id} تغییر کرد.")

    def task_transitions(self, task):
        allowed = set()
        if task.assignee_id == self.actor.id and "develop" in self.permissions:
            allowed.update(DEVELOPER_TRANSITIONS.get(task.status, set()))
        if task.status == "TESTING" and task.tester_id == self.actor.id:
            allowed.update({"READY_FOR_APPROVAL", "CHANGES_REQUESTED"})
        if task.status == "READY_FOR_APPROVAL" and task.tester_id is not None and "operate" in self.permissions:
            allowed.update({"DONE", "CHANGES_REQUESTED"})
        return allowed

    def task_change(self, task_id, status, reason=None):
        task = self.task(task_id)
        require(status in self.task_transitions(task), "تغییر وضعیت مجاز نیست.")
        if status in {"BLOCKED", "CHANGES_REQUESTED", "READY_FOR_APPROVAL"}:
            self.comment(task, reason or "", True)
        before = task.status
        task.status = status
        if status == "CHANGES_REQUESTED":
            task.tester_id = None
        audit(self.db, self.actor, "task_status", task_id=task.id, before=before, after=status)
        if status == "DONE" and task.feedback_id is not None:
            self.set_feedback_status(self.db.get(Feedback, task.feedback_id), "RESOLVED")
        if task.assignee_id and task.assignee_id != self.actor.id:
            notify_item(self.db, task.assignee_id, task,
                        f"وضعیت وظیفهٔ {task.id} به «{STATUSES[status]}» تغییر کرد.")
        if status == "TESTING" and task.tester_id:
            notify_item(self.db, task.tester_id, task, f"وظیفهٔ {task.id} آمادهٔ تست است.",
                        [[("بررسی تست", f"task:{task.id}")]])
        if status in {"TESTING", "BLOCKED", "READY_FOR_APPROVAL"}:
            operators = self.db.scalars(select(User).join(RoleAssignment).where(
                User.status == "ACTIVE", RoleAssignment.role.in_(PRIVILEGED)).distinct())
            for operator in operators:
                user_id = operator.id
                if user_id != self.actor.id:
                    notify_item(self.db, user_id, task, f"وظیفهٔ {task.id} به وضعیت «{STATUSES[status]}» رسید.",
                                [[("باز کردن وظیفه", f"task:{task.id}")]])

    def test_queue(self, category):
        query = select(Task)
        if category == "testing":
            self.check("operate")
            query = query.where(or_(Task.status == "TESTING", (
                (Task.status == "READY_FOR_APPROVAL") & Task.tester_id.is_(None)
            )))
        else:
            self.check("operate")
            require(category == "approval")
            query = query.where(Task.status == "READY_FOR_APPROVAL", Task.tester_id.is_not(None))
        return query.order_by(Task.updated_at.asc(), Task.id)

    def edit_task(self, task_id, title, description):
        self.check("operate")
        task = self.task(task_id)
        require(task.status != "DONE")
        previous = {"title": task.title, "description": task.description}
        task.title, task.description = clean(title, 150), clean(description, 2000)
        audit(self.db, self.actor, "task_edited", task_id=task.id, previous=previous)

    def priority(self, kind, item_id, priority):
        self.check("operate")
        require(priority in PRIORITIES, "اولویت نامعتبر است.")
        item = self.task(item_id) if kind == "task" else self.feedback(item_id)
        previous = item.priority
        item.priority = priority
        audit(self.db, self.actor, "priority_changed", kind=kind, item_id=item_id, before=previous, after=priority)

    def comment(self, item, body, internal):
        if isinstance(item, Feedback):
            self.feedback(item.id)
            require("operate" in self.permissions or (not internal and item.reporter_id == self.actor.id))
            reference = {"feedback_id": item.id}
            if not internal:
                item.updated_at = now()
            if not internal and item.status == "NEEDS_INFORMATION" and item.reporter_id == self.actor.id:
                self.set_feedback_status(item, "UNDER_REVIEW", reviewed=False)
        else:
            self.task(item.id)
            internal = True
            reference = {"task_id": item.id}
            item.updated_at = now()
        self.db.add(Comment(author_id=self.actor.id, body=clean(body, 2000), internal=internal, **reference))
        audit(self.db, self.actor, "comment_added", internal=internal, **reference)

    def action_queues(self):
        self.check("operate")
        tasks = select(Task)
        return {
            "new": select(Feedback).where(Feedback.status == "NEW"),
            "unassigned": tasks.where(Task.status == "OPEN", Task.assignee_id.is_(None)),
            "accept": tasks.where(Task.status == "ASSIGNED"),
            "test": tasks.where(Task.tester_id.is_(None), Task.status.in_(TEST_HANDOFF)),
            "approval": tasks.where(Task.status == "READY_FOR_APPROVAL", Task.tester_id.is_not(None)),
        }

    def stale_items(self, days):
        self.check("operate")
        cutoff = now() - timedelta(days=days)
        rows = []
        for model, id_key, stage_actions, closed in (
            (Feedback, "feedback_id", {"feedback_status"}, {"RESOLVED", "ARCHIVED", "REJECTED", "DUPLICATE"}),
            (Task, "task_id", {"task_status", "task_assigned", "tester_assigned"}, {"DONE"}),
        ):
            last_move = select(func.max(Audit.created_at)).where(
                Audit.action.in_(stage_actions), Audit.details[id_key].as_integer() == model.id,
            ).correlate(model).scalar_subquery()
            since = func.coalesce(last_move, model.created_at)
            rows.extend(self.db.execute(select(model, since).where(model.status.not_in(closed), since < cutoff)))
        return sorted(rows, key=lambda row: (row[1], row[0].__tablename__, row[0].id))

    def project_report(self, project_id, period):
        self.check("operate")
        project = self.db.get(Project, project_id)
        require(project is not None, "پروژه یافت نشد.")
        tasks = select(Task).where(Task.project_id == project_id)
        start, end = period
        completion = select(Audit.id).where(
            Audit.action == "task_status",
            Audit.details["task_id"].as_integer() == Task.id,
            Audit.details["after"].as_string() == "DONE",
            Audit.created_at >= start,
            Audit.created_at < end,
        ).exists()
        return project, {
            "new": select(Feedback).where(Feedback.project_id == project_id, Feedback.status == "NEW"),
            "active": tasks.where(Task.status.in_({"IN_PROGRESS", "CHANGES_REQUESTED", "TESTING"})),
            "blocked": tasks.where(Task.status == "BLOCKED"),
            "approval": tasks.where(Task.status == "READY_FOR_APPROVAL", Task.tester_id.is_not(None)),
            "done": tasks.where(Task.status == "DONE", completion),
        }

    def monthly_trend(self, project_id, period):
        self.check("operate")
        project = self.db.get(Project, project_id) if project_id else None
        require(not project_id or project is not None, "پروژه یافت نشد.")
        start, end = period
        feedback = select(Feedback.reporter_id.label("user_id")).where(
            Feedback.created_at >= start, Feedback.created_at < end
        )
        events = select(Audit).where(Audit.created_at >= start, Audit.created_at < end)
        task_events = events.join(Task, Task.id == Audit.details["task_id"].as_integer())
        resolved = events.join(Feedback, Feedback.id == Audit.details["feedback_id"].as_integer()).where(
            Audit.action == "feedback_status", Audit.details["after"].as_string() == "RESOLVED"
        )
        if project is not None:
            feedback = feedback.where(Feedback.project_id == project.id)
            task_events = task_events.where(Task.project_id == project.id)
            resolved = resolved.where(Feedback.project_id == project.id)

        registered = dict(self.db.execute(feedback.group_by(Feedback.reporter_id).with_only_columns(
            Feedback.reporter_id, func.count()
        )).all())
        by_status = Audit.details["after"].as_string()
        counts = dict(self.db.execute(task_events.where(
            Audit.action == "task_status", by_status.in_({"DONE", "CHANGES_REQUESTED"})
        ).with_only_columns(by_status, func.count()).group_by(by_status)).all())
        recipient = case((Audit.action == "task_assigned", Audit.details["assignee"].as_integer()),
                         else_=Audit.details["tester_id"].as_integer())
        assigned = dict(self.db.execute(task_events.where(
            Audit.action.in_({"task_assigned", "tester_assigned"})
        ).with_only_columns(recipient, func.count(func.distinct(Task.id))).group_by(recipient)).all())
        users = self.db.scalars(select(User).where(User.id.in_(registered.keys() | assigned.keys()))
                                .order_by(User.name, User.id)).all()
        return project, (
            sum(registered.values()), self.db.scalar(select(func.count()).select_from(resolved.subquery())),
            counts.get("DONE", 0), counts.get("CHANGES_REQUESTED", 0),
        ), [(user, registered.get(user.id, 0), assigned.get(user.id, 0)) for user in users]

    def report(self, assignee_id=None):
        self.check("operate")
        feedback = select(Feedback.status, func.count()).group_by(Feedback.status)
        tasks = select(Task.status, func.count()).group_by(Task.status)
        if assignee_id:
            tasks = tasks.where(Task.assignee_id == assignee_id)
            feedback = feedback.join(Task).where(Task.assignee_id == assignee_id)
        return self.db.execute(feedback).all(), self.db.execute(tasks).all()
