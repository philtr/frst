import os
import re
import secrets
from datetime import date, datetime, time, timedelta, timezone
from threading import Lock
from time import monotonic
from uuid import uuid4

from dateutil.rrule import rrulestr
from flask import Flask, abort, g, redirect, render_template, request, session, url_for
from icalendar import Calendar, Todo, vRecur
from itsdangerous import BadSignature, URLSafeSerializer
from werkzeug.exceptions import HTTPException

from caldav import CalDAV, CalendarError, strong_etag
from threads import thread_posts, walk_posts

STATUSES = {
    "NEEDS-ACTION": "Needs action",
    "IN-PROCESS": "In progress",
    "COMPLETED": "Completed",
    "CANCELLED": "Cancelled",
}
CACHE_TTL = 60
app = Flask(__name__)
app.config.update(
    SECRET_KEY=secrets.token_bytes(32),
    MAX_CONTENT_LENGTH=128 * 1024,
    PERMANENT_SESSION_LIFETIME=timedelta(days=7),
    SESSION_REFRESH_EACH_REQUEST=False,
    SESSION_COOKIE_NAME="caldav_tasks_session",
    SESSION_COOKIE_HTTPONLY=True,
    SESSION_COOKIE_SAMESITE="Lax",
    SESSION_COOKIE_SECURE=os.getenv("TASKS_SECURE_COOKIE") == "1",
)


def required(name):
    value = os.getenv(name)
    if not value:
        raise RuntimeError(f"Set {name} in the local Compose override")
    return value


browser_user = required("TASKS_USERNAME").encode()
browser_password = required("TASKS_PASSWORD").encode()
dav = CalDAV(
    os.getenv("CALDAV_URL", ""), required("CALDAV_USERNAME"),
    required("CALDAV_PASSWORD"), os.getenv("CALDAV_HOME_URL"),
)
list_ids = URLSafeSerializer(app.secret_key, salt="task-lists")
task_ids = URLSafeSerializer(app.secret_key, salt="task-resources")
session_deadlines = {}
session_lock = Lock()
cached_lists_and_tasks = {}
cache_lock = Lock()


def check_csrf():
    expected = session.get("csrf")
    submitted = request.form.get("csrf", "").encode()
    if not expected or not secrets.compare_digest(submitted, expected.encode()):
        abort(403, "Open the form again before submitting it.")


@app.before_request
def authorize():
    with session_lock:
        g.authenticated = session_deadlines.get(session.get("auth_id"), 0) > monotonic()
    if not g.authenticated and request.endpoint != "login":
        session.clear()
        target = request.full_path if request.query_string else request.path
        if request.method in {"GET", "HEAD"} and request.endpoint in {
            "index", "new_task", "edit_task", "board", "thread",
        }:
            if target.startswith("/") and not target.startswith("//") and "\\" not in target and len(target) < 1024:
                session["return_to"] = target
        return redirect(url_for("login"), code=303)
    if request.method == "POST":
        check_csrf()


@app.route("/login", methods=["GET", "POST"])
def login():
    if g.authenticated:
        return redirect(url_for("index"), code=303)
    if request.method == "GET":
        return render_template("login.html")

    username = request.form.get("username", "")
    valid_user = secrets.compare_digest(username.encode(), browser_user)
    valid_password = secrets.compare_digest(request.form.get("password", "").encode(), browser_password)
    if not (valid_user and valid_password):
        return render_template("login.html", error="Invalid username or password.", username=username), 401

    target = session.get("return_to") or url_for("index")
    session.clear()
    auth_id = secrets.token_urlsafe(32)
    now = monotonic()
    with session_lock:
        expired = [key for key, deadline in session_deadlines.items() if deadline <= now]
        for key in expired:
            del session_deadlines[key]
        session_deadlines[auth_id] = now + app.permanent_session_lifetime.total_seconds()
    session["auth_id"] = auth_id
    session["csrf"] = secrets.token_urlsafe(32)
    session.permanent = True
    return redirect(target, code=303)


@app.post("/logout")
def logout():
    with session_lock:
        session_deadlines.pop(session["auth_id"], None)
    session.clear()
    return redirect(url_for("login"), code=303)


@app.after_request
def response_headers(response):
    response.headers["Cache-Control"] = "no-store"
    response.headers["Content-Security-Policy"] = "default-src 'none'; form-action 'self'; frame-ancestors 'none'; base-uri 'none'"
    response.headers["X-Content-Type-Options"] = "nosniff"
    return response


@app.context_processor
def template_helpers():
    def csrf_token():
        if "csrf" not in session:
            session["csrf"] = secrets.token_urlsafe(32)
        return session["csrf"]

    return {"csrf_token": csrf_token, "statuses": STATUSES}


@app.errorhandler(CalendarError)
def calendar_error(error):
    return render_template("error.html", message=str(error)), error.status


@app.errorhandler(HTTPException)
def http_error(error):
    return render_template("error.html", message=error.description), error.code


def decode_id(serializer, token, message):
    try:
        return serializer.loads(token)
    except BadSignature:
        abort(404, message)


def date_text(task, key):
    value = task.get(key)
    return value.dt.isoformat() if value is not None else ""


def task_fields(task):
    categories = task.get("CATEGORIES", [])
    if not isinstance(categories, list):
        categories = [categories]
    recurrence = task.get("RRULE")
    return {
        "summary": str(task.get("SUMMARY", "")),
        "description": str(task.get("DESCRIPTION", "")),
        "status": str(task.get("STATUS", "")),
        "start": date_text(task, "DTSTART"),
        "due": date_text(task, "DUE"),
        "tags": "\n".join(str(tag) for group in categories for tag in group.cats),
        "rrule": recurrence.to_ical().decode() if recurrence is not None else "",
    }


def parse_date(value, label):
    if not value:
        return None
    try:
        if re.fullmatch(r"\d{4}-\d{2}-\d{2}", value):
            return date.fromisoformat(value)
        if re.fullmatch(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}(:\d{2})?(Z|[+-]\d{2}:\d{2})?", value):
            timestamp = datetime.fromisoformat(value)
            return timestamp.astimezone(timezone.utc) if timestamp.tzinfo else timestamp
    except (ValueError, OverflowError):
        pass
    raise ValueError(f"{label} must be an ISO date or date and time.")


def parse_rule(value, start):
    if start is None:
        raise ValueError("Set a start date to use a recurrence rule.")
    try:
        rule = vRecur.from_ical(value)
        if len(rule.get("FREQ", [])) != 1 or ("COUNT" in rule and "UNTIL" in rule):
            raise ValueError
        for key in ("COUNT", "INTERVAL"):
            if key in rule and (len(rule[key]) != 1 or int(rule[key][0]) < 1):
                raise ValueError
        until = rule.get("UNTIL", [])
        if until and (len(until) != 1 or type(until[0]) is not type(start)):
            raise ValueError
        if type(start) is date and set(rule) & {"BYSECOND", "BYMINUTE", "BYHOUR"}:
            raise ValueError
        anchor = start if isinstance(start, datetime) else datetime.combine(start, time.min)
        rrulestr(value, dtstart=anchor)
        return rule
    except (ValueError, TypeError, KeyError, OverflowError) as error:
        raise ValueError("Enter a valid iCalendar RRULE for this start date.") from error


def update_task(task, calendar, form):
    original = task_fields(task)
    values = {key: form.get(key, "").strip() for key in original}
    if not values["summary"] or values["status"] not in {*STATUSES, ""}:
        raise ValueError("Enter a title and select a valid status.")

    start_changed = values["start"] != original["start"]
    due_changed = values["due"] != original["due"]
    rule_changed = values["rrule"] != original["rrule"]
    start = parse_date(values["start"], "Starts") if start_changed else task.decoded("DTSTART", None)
    due = parse_date(values["due"], "Due") if due_changed else task.decoded("DUE", None)

    if (start_changed or rule_changed) and (
        len(calendar.walk("VTODO")) > 1 or "RECURRENCE-ID" in task
    ):
        raise ValueError("This task has recurrence overrides. Use your calendar client to change its start or rule.")
    if (start_changed or due_changed) and "DURATION" in task and (due is not None or start is None):
        raise ValueError("A duration-based task requires a start and uses duration to set its due date.")
    if (start_changed or due_changed) and start is not None and due is not None:
        try:
            valid_due = type(start) is type(due) and due > start
        except TypeError:
            valid_due = False
        if not valid_due:
            raise ValueError("Due must be later than Starts and use the same date or time format.")

    rule = None
    if (rule_changed or start_changed) and values["rrule"]:
        rule = parse_rule(values["rrule"], start)

    changes = {
        "SUMMARY": ("summary", values["summary"]),
        "DESCRIPTION": ("description", values["description"]),
        "STATUS": ("status", values["status"]),
        "DTSTART": ("start", start),
        "DUE": ("due", due),
        "RRULE": ("rrule", rule),
        "CATEGORIES": ("tags", [line.strip() for line in values["tags"].splitlines() if line.strip()]),
    }
    for prop, (key, value) in changes.items():
        if values[key] != original[key]:
            task.pop(prop, None)
            if value:
                task.add(prop, value)

    now = datetime.now(timezone.utc)
    if values["status"] != original["status"]:
        task.pop("COMPLETED", None)
        if values["status"] == "COMPLETED":
            task.add("COMPLETED", now)
            task["PERCENT-COMPLETE"] = 100
        elif task.get("PERCENT-COMPLETE") == 100:
            task.pop("PERCENT-COMPLETE")

    task.pop("DTSTAMP", None)
    task.add("DTSTAMP", now)
    task.pop("LAST-MODIFIED", None)
    task.add("LAST-MODIFIED", now)


def cached(key, load):
    with cache_lock:
        expires, value = cached_lists_and_tasks.get(key, (0, None))
        if expires <= monotonic():
            value = load()
            cached_lists_and_tasks[key] = (monotonic() + CACHE_TTL, value)
        return value


def available_lists():
    collections = cached(None, dav.discover_lists)
    return [(list_ids.dumps(url), url, name) for url, name in collections]


def invalidate_tasks(collection):
    with cache_lock:
        cached_lists_and_tasks.pop(collection, None)


def completed_before(task, cutoff):
    completed = getattr(task.get("COMPLETED"), "dt", None)
    return isinstance(completed, datetime) and completed.utcoffset() is not None and completed < cutoff


@app.get("/")
def index():
    lists = available_lists()
    selected = request.args.get("list", "")
    search = request.args.get("q", "").strip()
    terms = search.casefold().split()
    if selected and selected not in {token for token, _, _ in lists}:
        abort(404, "That task list is unavailable. Return to all lists.")
    rows = []
    failures = []
    cutoff = datetime.now(timezone.utc) - timedelta(hours=72)
    for token, url, name in lists:
        if selected and token != selected:
            continue
        try:
            for resource, task in cached(url, lambda: dav.list_tasks(url)):
                if completed_before(task, cutoff):
                    continue
                fields = {**task_fields(task), "uid": str(task.get("UID", ""))}
                if terms:
                    display_status = STATUSES.get(fields["status"], fields["status"])
                    searchable = "\n".join((name, display_status, *fields.values())).casefold()
                    if not all(term in searchable for term in terms):
                        continue
                rows.append((name, task_ids.dumps([url, resource, name]), fields))
        except CalendarError as error:
            failures.append((name, str(error)))
    rows.sort(key=lambda row: (row[0].casefold(), row[2]["summary"].casefold()))
    count = 1 if selected else len(lists)
    status = 502 if failures and len(failures) == count else 200
    return render_template(
        "index.html", lists=lists, selected=selected, search=search, rows=rows, failures=failures,
    ), status


def collection_threads(collection, name):
    tasks = cached(collection, lambda: dav.list_tasks(collection))
    return thread_posts(tasks, lambda href: task_ids.dumps([collection, href, name]))


@app.get("/threads")
def board():
    lists = available_lists()
    selected = request.args.get("list", "")
    context = {"lists": lists, "selected": selected}
    if selected:
        choices = {token: (url, name) for token, url, name in lists}
        if selected not in choices:
            abort(404, "Choose an available task list.")
        collection, name = choices[selected]
        roots, _ = collection_threads(collection, name)
        context.update(roots=roots, list_name=name)
    return render_template("board.html", **context)


@app.get("/threads/<token>")
def thread(token):
    collection, href, name = decode_id(task_ids, token, "Open the thread from the message board.")
    _, posts = collection_threads(collection, name)
    root = posts.get(href)
    if root is None:
        abort(404, "This post is unavailable.")
    while root.parent is not None:
        root = root.parent
    return render_template(
        "thread.html", root=root, posts=walk_posts(root), list_name=name,
        selected=list_ids.dumps(collection),
    )


@app.route("/new", methods=["GET", "POST"])
def new_task():
    reply = request.args.get("reply", "")
    from_board = request.args.get("board") == "1"
    context = {"from_board": from_board, "reply": reply}
    if reply:
        collection, href, name = decode_id(task_ids, reply, "Open the reply form from the thread.")
        resource = dav.resource_url(collection, href)
        _, parent, _ = dav.get_task(resource)
        parent_uid = str(parent.get("UID", ""))
        if not parent_uid:
            abort(409, "The parent task has no ID for linking a reply.")
        title = str(parent.get("SUMMARY", "")) or "Untitled task"
        context.update(reply_title=title, reply_uid=parent_uid, list_name=name)
    else:
        lists = available_lists()
        selected = request.values.get("list", "")
        options = {token: (url, name) for token, url, name in lists}
        context.update(lists=lists, selected=selected)
    if request.method == "GET":
        values = {"status": "NEEDS-ACTION"}
        if reply:
            values["summary"] = title if title.lower().startswith("re: ") else f"Re: {title}"
        return render_template("task.html", values=values, **context)
    if not reply:
        if selected not in options:
            abort(400, "Select an available task list.")
        collection, name = options[selected]
    uid = str(uuid4())
    calendar = Calendar()
    calendar.add("PRODID", "-//frst//CalDAV Tasks//EN")
    calendar.add("VERSION", "2.0")
    task = Todo()
    task.add("UID", uid)
    task.add("CREATED", datetime.now(timezone.utc))
    if reply:
        task.add("RELATED-TO", parent_uid, parameters={"RELTYPE": "PARENT"})
    calendar.add_component(task)
    try:
        update_task(task, calendar, request.form)
    except ValueError as error:
        return render_template("task.html", values=request.form, error=str(error), **context), 400
    resource = dav.resource_url(collection, f"{uid}.ics")
    dav.save(resource, calendar, {"If-None-Match": "*"})
    invalidate_tasks(collection)
    if reply or from_board:
        post = task_ids.dumps([collection, resource, name])
        return redirect(url_for("thread", token=reply or post, _anchor=f"post-{post}"), code=303)
    return redirect(url_for("index", list=selected), code=303)


@app.route("/tasks/<token>", methods=["GET", "POST"])
def edit_task(token):
    collection, href, list_name = decode_id(task_ids, token, "Open the task from the current task list.")
    resource = dav.resource_url(collection, href)
    calendar, task, etag = dav.get_task(resource)
    recurring = any(key in task for key in ("RRULE", "RDATE", "RECURRENCE-ID")) or len(calendar.walk("VTODO")) > 1
    context = {
        "token": token, "list_name": list_name, "etag": etag, "writable": strong_etag(etag),
        "recurring": recurring, "selected": list_ids.dumps(collection), "uid": str(task.get("UID", "")),
    }
    if request.method == "GET":
        return render_template("task.html", values=task_fields(task), **context)
    if not strong_etag(etag):
        abort(409, "CalDAV did not provide a strong ETag for a safe update.")
    if request.form.get("etag") != etag:
        abort(409, "The task changed. Open it again before editing or deleting it.")
    action = request.form.get("action")
    if action == "delete":
        dav.delete(resource, etag)
    elif action == "save":
        try:
            update_task(task, calendar, request.form)
        except ValueError as error:
            return render_template("task.html", values=request.form, error=str(error), **context), 400
        dav.save(resource, calendar, {"If-Match": etag})
    else:
        abort(400, "Choose Save or Delete.")
    invalidate_tasks(collection)
    return redirect(url_for("index", list=list_ids.dumps(collection)), code=303)
