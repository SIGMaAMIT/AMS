
import os
import calendar
from io import BytesIO
from fastapi import FastAPI, Form, HTTPException, Request, Depends
from fastapi.templating import Jinja2Templates
from fastapi.staticfiles import StaticFiles
from fastapi.responses import HTMLResponse, RedirectResponse, StreamingResponse, FileResponse
from starlette.middleware.sessions import SessionMiddleware
from passlib.context import CryptContext
from sqlalchemy.orm import Session
from sqlalchemy import func, text
from datetime import date, datetime, timedelta
from collections import defaultdict
import json
from urllib.parse import quote_plus
from pydantic import BaseModel
from typing import Optional, Dict, Any, List

from reportlab.lib import colors
from reportlab.lib.pagesizes import A4, landscape
from reportlab.lib.styles import ParagraphStyle, getSampleStyleSheet
from reportlab.lib.units import inch
from reportlab.pdfgen import canvas
from reportlab.platypus import Paragraph, SimpleDocTemplate, Spacer, Table, TableStyle

import models
from database import engine, SessionLocal

# ================= CREATE TABLES ================= #
models.Base.metadata.create_all(bind=engine)


# ================= SQLITE SCHEMA MIGRATIONS ================= #
def ensure_attendance_subject_column():
    """
    Make `attendance.subject_id` exist (safe for existing DB).
    This project doesn't use migrations, so we add the column at startup.
    """
    with engine.begin() as conn:
        cols = conn.execute(text("PRAGMA table_info(attendance)")).fetchall()
        col_names = {c[1] for c in cols}  # PRAGMA returns: (cid, name, type, ...)
        if "subject_id" not in col_names:
            conn.execute(text("ALTER TABLE attendance ADD COLUMN subject_id INTEGER"))


ensure_attendance_subject_column()


def _pragma_columns(conn, table: str) -> set:
    return {c[1] for c in conn.execute(text(f"PRAGMA table_info({table})")).fetchall()}


def ensure_schema_patches():
    """Lightweight SQLite ALTERs for new columns (no Alembic in this project)."""
    with engine.begin() as conn:
        subs = _pragma_columns(conn, "subjects")
        if "code" not in subs:
            conn.execute(text("ALTER TABLE subjects ADD COLUMN code VARCHAR"))
        if "credit" not in subs:
            conn.execute(text("ALTER TABLE subjects ADD COLUMN credit VARCHAR"))

        tsa = _pragma_columns(conn, "teacher_subject_assignments")
        if "faculty_name" not in tsa:
            conn.execute(text("ALTER TABLE teacher_subject_assignments ADD COLUMN faculty_name VARCHAR"))

        stu = _pragma_columns(conn, "students")
        if "batch" not in stu:
            conn.execute(text("ALTER TABLE students ADD COLUMN batch VARCHAR"))
        if "program" not in stu:
            conn.execute(text("ALTER TABLE students ADD COLUMN program VARCHAR"))

        # Remove assignments whose teacher row was deleted without CASCADE (legacy DBs).
        conn.execute(
            text(
                "DELETE FROM teacher_subject_assignments WHERE teacher_id NOT IN (SELECT id FROM users)"
            )
        )


ensure_schema_patches()

app = FastAPI()

BRANCH_DEPARTMENTS = {
    "CSE": "Computer Science",
    "EEE": "Electrical & Electronic Engineering",
    "MECH": "Mechanical Engineering",
    "CIVIL": "Civil Engineering",
}

# Presets for faculty display name (admin edit modal / datalist).
FACULTY_NAME_PRESETS = [
    "Dr. A.H Khan",
    "Dr. Mostafa Zaman",
    "Dr. S. Anwar",
    "Asif Mahmud",
    "Prof. R. Karim",
]

ADMIN_REPORT_BRANCHES = ("CSE", "EEE", "MECH", "CIVIL")


def _attendance_status_letter(status: Optional[str]) -> str:
    if status == "Present":
        return "P"
    if status == "Absent":
        return "A"
    if status == "Leave":
        return "L"
    if status == "WeekOff":
        # WeekOff is treated as Sunday in student reports.
        return "S"
    return "L"


def _record_date(rec) -> date:
    d = rec.date
    if isinstance(d, date):
        return d
    return datetime.strptime(str(d), "%Y-%m-%d").date()


def _student_initials_report(name: str) -> str:
    parts = (name or "").strip().split()
    if not parts:
        return "?"
    if len(parts) == 1:
        return parts[0][:2].upper()
    return (parts[0][0] + parts[-1][0]).upper()


def build_student_attendance_report_context(
    db: Session,
    student: models.Student,
    selected_year: int,
    report_month: int,
) -> Dict[str, Any]:
    """Shared context for student HTML report and PDF download."""
    year_start = f"{selected_year}-01-01"
    year_end = f"{selected_year}-12-31"

    records_y = (
        db.query(models.Attendance)
        .filter(
            models.Attendance.student_id == student.id,
            models.Attendance.date >= year_start,
            models.Attendance.date <= year_end,
            models.Attendance.subject_id.isnot(None),
        )
        .all()
    )

    present_m = sum(1 for r in records_y if r.status == "Present")
    absent_m = sum(1 for r in records_y if r.status == "Absent")
    late_m = sum(1 for r in records_y if r.status == "Leave")
    # WeekOff rows exist in DB, but should NOT affect attendance percentage.
    total_m = present_m + absent_m + late_m
    attendance_pct = round((present_m / total_m) * 100) if total_m else 0

    weekday_present = [0] * 7
    weekday_absent = [0] * 7
    for r in records_y:
        if r.subject_id is None:
            continue
        wd = _record_date(r).weekday()
        if r.status == "Present":
            weekday_present[wd] += 1
        elif r.status in ("Absent", "Leave", "WeekOff"):
            weekday_absent[wd] += 1

    wd_labels = ["Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday", "Sunday"]
    weekday_rows = []
    for i in range(7):
        weekday_rows.append(
            {
                "label": wd_labels[i],
                "short": wd_labels[i][:3],
                "present": weekday_present[i],
                "absent": weekday_absent[i],
            }
        )

    weekly_chart_json = json.dumps(
        {
            "labels": [w["short"] for w in weekday_rows],
            "present": weekday_present,
            "absent": weekday_absent,
        }
    )

    donut_json = json.dumps(
        {
            "labels": ["Present", "Absent", "Late"],
            "data": [present_m, absent_m, late_m],
            "colors": ["#4a3728", "#c4a574", "#d97706"],
        }
    )

    ndays = calendar.monthrange(selected_year, report_month)[1]

    month_recs = []
    for r in records_y:
        if r.subject_id is None:
            continue
        rd = _record_date(r)
        if rd.year == selected_year and rd.month == report_month:
            month_recs.append(r)
    by_sub_day: Dict[int, Dict[int, str]] = defaultdict(dict)
    for r in month_recs:
        day = _record_date(r).day
        by_sub_day[r.subject_id][day] = _attendance_status_letter(r.status)

    subjects = (
        db.query(models.Subject)
        .filter(models.Subject.branch == student.branch)
        .order_by(models.Subject.name)
        .all()
    )

    assign_rows = (
        db.query(models.TeacherSubjectAssignment, models.User)
        .join(models.User, models.TeacherSubjectAssignment.teacher_id == models.User.id)
        .join(models.Subject, models.TeacherSubjectAssignment.subject_id == models.Subject.id)
        .filter(models.Subject.branch == student.branch)
        .all()
    )
    faculty_by_subject: Dict[int, str] = {}
    for asg, user in assign_rows:
        fn = (asg.faculty_name or "").strip()
        if not fn:
            fn = user.username.replace("_", " ").title()
        faculty_by_subject[asg.subject_id] = fn

    month_names = [
        "January",
        "February",
        "March",
        "April",
        "May",
        "June",
        "July",
        "August",
        "September",
        "October",
        "November",
        "December",
    ]

    subject_rows: List[Dict[str, Any]] = []
    for idx, subj in enumerate(subjects, start=1):
        day_map = by_sub_day.get(subj.id, {})
        cells = []
        for d in range(1, ndays + 1):
            cells.append(day_map.get(d, ""))
        tp = sum(1 for c in cells if c == "P")
        ta = sum(1 for c in cells if c == "A")
        tl = sum(1 for c in cells if c == "L")
        th = sum(1 for c in cells if c == "H")
        den = tp + ta + tl + th
        subj_pct = round(100 * tp / den) if den else 0
        code = (subj.code or "").strip() or f"SUB{subj.id}"
        credit = (subj.credit or "").strip() or "3.0"
        subject_rows.append(
            {
                "i": idx,
                "code": code,
                "name": subj.name,
                "faculty": faculty_by_subject.get(subj.id, "—"),
                "credit": credit,
                "cells": cells,
                "tp": tp,
                "ta": ta,
                "tl": tl,
                "th": th,
                "pct": subj_pct,
            }
        )

    working_days = total_m
    dept = BRANCH_DEPARTMENTS.get(student.branch, student.branch or "—")
    session_label = f"{selected_year}-{selected_year + 1}"
    batch_disp = (student.batch or "").strip() or "—"
    program_disp = (student.program or "").strip() or "B.Sc. Engineering (1st Year)"

    return {
        "student": student,
        "selected_year": selected_year,
        "report_month": report_month,
        "month_name": month_names[report_month - 1],
        "ndays": ndays,
        "session_label": session_label,
        "department_name": dept,
        "batch_display": batch_disp,
        "program_display": program_disp,
        "initials": _student_initials_report(student.name),
        "total_subjects": len(subjects),
        "present_marks": present_m,
        "absent_marks": absent_m,
        "late_marks": late_m,
        "half_marks": 0,
        "attendance_percentage": attendance_pct,
        "weekday_rows": weekday_rows,
        "weekly_chart_json": weekly_chart_json,
        "donut_json": donut_json,
        "subject_rows": subject_rows,
        "working_days": working_days,
        "report_date": date.today().strftime("%B %d, %Y"),
    }

# ================= SESSION ================= #
app.add_middleware(
    SessionMiddleware,
    secret_key=os.getenv("SESSION_SECRET_KEY", "supersecretkey"),
)


@app.middleware("http")
async def static_css_no_store(request: Request, call_next):
    """Dev-friendly: browsers often cache /static/*.css hard; this forces revalidation."""
    response = await call_next(request)
    path = request.url.path
    if path.startswith("/static/") and path.endswith(".css"):
        response.headers["Cache-Control"] = "no-cache, must-revalidate"
    return response


# ================= STATIC FILES ================= #
app.mount("/static", StaticFiles(directory="static"), name="static")


@app.get("/service-worker.js", include_in_schema=False)
def service_worker():
    # Must be served from app root so SW can control whole origin.
    return FileResponse("static/service-worker.js", media_type="application/javascript")


@app.get("/.well-known/assetlinks.json", include_in_schema=False)
def assetlinks():
    return FileResponse("static/.well-known/assetlinks.json", media_type="application/json")

# ================= TEMPLATES ================= #
templates = Jinja2Templates(directory="templates")

# ================= PASSWORD HASH ================= #
pwd_context = CryptContext(schemes=["bcrypt"], deprecated="auto")


def hash_password(password: str):
    return pwd_context.hash(password)


def verify_password(plain_password, hashed_password):
    return pwd_context.verify(plain_password, hashed_password)


def _login_error_redirect(message: str):
    return RedirectResponse(f"/login?error={quote_plus(message)}", status_code=303)


# ================= DATABASE ================= #
def get_db():
    db = SessionLocal()
    try:
        yield db
    finally:
        db.close()


# ================= ROLE CHECK ================= #
def role_required(request: Request, roles: list):
    role = request.session.get("role")

    if not role:
        raise HTTPException(status_code=403, detail="Not logged in")

    if role not in roles:
        raise HTTPException(status_code=403, detail="Access denied")


# ================= HOME ================= #
@app.get("/", response_class=HTMLResponse)
def home():
    return """
    <!DOCTYPE html>
    <html>
    <head>
        <meta http-equiv="refresh" content="0; url=/login" />
    </head>
    <body>
        Redirecting...
    </body>
    </html>
    """


# ================= REGISTER ================= #
@app.get("/register", response_class=HTMLResponse)
def register_page(request: Request):
    return templates.TemplateResponse(
        "register.html",
        {
            "request": request,
            "error": None,
        },
    )


@app.post("/register")
def register(
    request: Request,
    username: str = Form(...),
    password: str = Form(...),
    db: Session = Depends(get_db)
):
    # Bootstrap: allow registering the first (and only) admin.
    existing_admin = db.query(models.User).filter(models.User.role == "admin").first()
    if existing_admin:
        return templates.TemplateResponse(
            "register.html",
            {
                "request": request,
                "error": "Admin already exists. Teacher/Student accounts are created by admin dashboard.",
            },
            status_code=400,
        )

    existing = db.query(models.User).filter(models.User.username == username).first()
    if existing:
        return templates.TemplateResponse(
            "register.html",
            {
                "request": request,
                "error": "Username already exists. Please choose a different one.",
            },
            status_code=400,
        )

    user = models.User(
        username=username,
        password=hash_password(password),
        role="admin",
    )
    db.add(user)
    db.commit()

    return RedirectResponse("/login?registered=1", status_code=303)


# ================= LOGIN ================= #
@app.get("/login", response_class=HTMLResponse)
def login_page(request: Request):
    return templates.TemplateResponse(
        "login.html",
        {
            "request": request,
            "registered": request.query_params.get("registered") == "1",
            "error": request.query_params.get("error"),
        },
    )


@app.get("/logout")
def logout(request: Request):
    # Clear all auth context before returning to login.
    request.session.clear()
    return RedirectResponse("/login", status_code=303)


@app.get("/api/teacher/subjects")
def api_teacher_subjects(username: str, branch: str, db: Session = Depends(get_db)):
    """
    Used by the login page: after selecting branch (and entering username),
    show subjects assigned to this teacher in that branch.
    """
    teacher = (
        db.query(models.User)
        .filter(models.User.username == username, models.User.role == "teacher")
        .first()
    )
    if not teacher:
        return {"ok": True, "subjects": []}

    subjects = (
        db.query(models.Subject)
        .join(
            models.TeacherSubjectAssignment,
            models.TeacherSubjectAssignment.subject_id == models.Subject.id,
        )
        .filter(
            models.TeacherSubjectAssignment.teacher_id == teacher.id,
            models.Subject.branch == branch,
        )
        .order_by(models.Subject.name)
        .all()
    )
    return {
        "ok": True,
        "subjects": [{"id": s.id, "name": s.name} for s in subjects],
    }


@app.post("/login")
def login(
    request: Request,
    username: str = Form(...),
    password: str = Form(...),
    role: str = Form(...),
    branch: str = Form(None),
    subject_id: str = Form(None),
    db: Session = Depends(get_db)
):
    if role not in {"admin", "teacher", "student"}:
        return _login_error_redirect("Invalid role selected.")

    if role == "admin":
        user = (
            db.query(models.User)
            .filter(models.User.username == username, models.User.role == role)
            .first()
        )

        if not user or not verify_password(password, user.password):
            return _login_error_redirect("Invalid admin credentials.")

        request.session["user"] = user.username
        request.session["role"] = user.role
        request.session.pop("student_id", None)
        request.session.pop("student_branch", None)
        request.session.pop("teacher_branch", None)
        request.session.pop("teacher_subject_id", None)
        return RedirectResponse("/dashboard", status_code=303)

    # Teacher login (branch + subject selection on login page).
    if role == "teacher":
        if not branch:
            return _login_error_redirect("Branch is required for teacher login.")
        if not subject_id:
            return _login_error_redirect("Subject is required for teacher login.")

        user = (
            db.query(models.User)
            .filter(models.User.username == username, models.User.role == "teacher")
            .first()
        )

        if not user or not verify_password(password, user.password):
            return _login_error_redirect("Invalid teacher credentials.")

        # Validate that subject belongs to branch and is assigned to teacher.
        subj = (
            db.query(models.Subject)
            .join(
                models.TeacherSubjectAssignment,
                models.TeacherSubjectAssignment.subject_id == models.Subject.id,
            )
            .filter(
                models.TeacherSubjectAssignment.teacher_id == user.id,
                models.Subject.id == int(subject_id),
                models.Subject.branch == branch,
            )
            .first()
        )
        if not subj:
            return _login_error_redirect("Selected subject is not assigned to this teacher and branch.")

        request.session["user"] = user.username
        request.session["role"] = "teacher"
        request.session.pop("student_id", None)
        request.session.pop("student_branch", None)
        request.session["teacher_branch"] = branch
        request.session["teacher_subject_id"] = int(subject_id)

        return RedirectResponse("/dashboard", status_code=303)

    # Student login:
    # username => student.name
    # password => student.roll_no
    # branch filter is mandatory
    if not branch:
        return _login_error_redirect("Branch is required for student login.")

    student = (
        db.query(models.Student)
        .filter(
            models.Student.name == username,
            models.Student.roll_no == password,
            models.Student.branch == branch,
        )
        .first()
    )
    if not student:
        return _login_error_redirect("Invalid student credentials.")

    request.session["role"] = "student"
    request.session["user"] = student.name
    request.session["student_id"] = student.id
    request.session["student_branch"] = student.branch

    return RedirectResponse("/student-dashboard", status_code=303)


# ================= DASHBOARD ================= #
@app.get("/dashboard", response_class=HTMLResponse)
def dashboard(
    request: Request,
    branch: str = None,
    subject_id: str = None,
    selected_date: str = None,
    week_start: str = None,
    year: str = None,
    student_id: str = None,
    db: Session = Depends(get_db)
):
    role = request.session.get("role")

    if not role:
        return RedirectResponse("/login", status_code=303)

    if role == "admin":
        total_attendance = db.query(models.Attendance).count()
        users = db.query(models.User).all()
        teachers = db.query(models.User).filter(models.User.role == "teacher").all()
        subjects = db.query(models.Subject).all()

        # Subject IDs assigned to a real teacher row (orphan assignments are ignored).
        assigned_subject_ids = {
            row[0]
            for row in (
                db.query(models.TeacherSubjectAssignment.subject_id)
                .join(
                    models.User,
                    models.TeacherSubjectAssignment.teacher_id == models.User.id,
                )
                .filter(models.User.role == "teacher")
                .distinct()
                .all()
            )
            if row and row[0] is not None
        }

        total_subjects = int(db.query(func.count(models.Subject.id)).scalar() or 0)
        subj_att_filter = (models.Attendance.subject_id.isnot(None),)
        total_classes = int(
            db.query(func.count(models.Attendance.id)).filter(*subj_att_filter).scalar() or 0
        )
        class_present = int(
            db.query(func.count(models.Attendance.id))
            .filter(*subj_att_filter, models.Attendance.status == "Present")
            .scalar()
            or 0
        )
        class_absent = max(0, total_classes - class_present)
        overall_pct = (
            round((class_present / total_classes) * 100, 2) if total_classes else 0.0
        )
        if overall_pct >= 75:
            standing = "Good Standing"
        elif overall_pct >= 50:
            standing = "Fair"
        else:
            standing = "At risk"

        admin_summary = {
            "total_subjects": total_subjects,
            "total_classes": total_classes,
            "class_present": class_present,
            "class_absent": class_absent,
            "overall_pct": overall_pct,
            "standing": standing,
        }

        subjects_by_branch = defaultdict(list)
        unassigned_subjects_by_branch = defaultdict(list)
        for s in subjects:
            if not s.branch:
                continue
            entry = {"id": s.id, "name": s.name, "code": s.code or ""}
            subjects_by_branch[s.branch].append(entry)
            if s.id not in assigned_subject_ids:
                unassigned_subjects_by_branch[s.branch].append(entry)
        # Deterministic ordering for dropdowns.
        for b in subjects_by_branch:
            subjects_by_branch[b] = sorted(subjects_by_branch[b], key=lambda x: x["name"].lower())
        for b in unassigned_subjects_by_branch:
            unassigned_subjects_by_branch[b] = sorted(
                unassigned_subjects_by_branch[b], key=lambda x: x["name"].lower()
            )

        subjects_by_branch_json = json.dumps(subjects_by_branch)
        unassigned_subjects_by_branch_json = json.dumps(unassigned_subjects_by_branch)

        assignment_admin_rows = (
            db.query(
                models.TeacherSubjectAssignment,
                models.User,
                models.Subject,
            )
            .join(models.User, models.TeacherSubjectAssignment.teacher_id == models.User.id)
            .join(models.Subject, models.TeacherSubjectAssignment.subject_id == models.Subject.id)
            .filter(models.User.role == "teacher")
            .order_by(models.User.username, models.Subject.name)
            .all()
        )
        teacher_roster = [
            {
                "row_num": i,
                "assignment_id": a.id,
                "teacher_id": u.id,
                "username": u.username,
                "branch": s.branch,
                "subject_code": (s.code or "").strip() or "—",
                "subject_name": s.name,
                "faculty_name": (a.faculty_name or ""),
                "faculty_display": (a.faculty_name or "").strip()
                or u.username.replace("_", " ").title(),
            }
            for i, (a, u, s) in enumerate(assignment_admin_rows, start=1)
        ]

        return templates.TemplateResponse(
            "admin_dashboard.html",
            {
                "request": request,
                "total_attendance": total_attendance,
                "admin_username": request.session.get("user") or "Admin",
                "admin_summary": admin_summary,
                "users": users,
                "teachers": teachers,
                "subjects_by_branch_json": subjects_by_branch_json,
                "unassigned_subjects_by_branch_json": unassigned_subjects_by_branch_json,
                "subjects_by_branch": subjects_by_branch,
                "teacher_roster": teacher_roster,
                "faculty_presets_json": json.dumps(FACULTY_NAME_PRESETS),
                "admin_branch_list": list(ADMIN_REPORT_BRANCHES),
            },
        )

    if role == "student":
        # Student dashboards are separate.
        return RedirectResponse(
            f"/student-dashboard?year={year or date.today().year}",
            status_code=303,
        )

    if role != "teacher":
        raise HTTPException(status_code=403, detail="Access denied")

    # ================= TEACHER ================= #
    # UI passes:
    # - `branch` via branch filter form
    # - `selected_date` via date filter form
    # - `year` and `student_id` via monthly analytics filter form
    teacher_username = request.session.get("user")
    teacher = (
        db.query(models.User)
        .filter(models.User.username == teacher_username, models.User.role == "teacher")
        .first()
    )
    if not teacher:
        raise HTTPException(status_code=403, detail="Teacher profile not found")

    # Teacher subjects are assigned by admin and are branch-scoped.
    teacher_subjects_all = (
        db.query(models.Subject)
        .join(
            models.TeacherSubjectAssignment,
            models.TeacherSubjectAssignment.subject_id == models.Subject.id,
        )
        .filter(models.TeacherSubjectAssignment.teacher_id == teacher.id)
        .all()
    )
    teacher_branches = sorted({s.branch for s in teacher_subjects_all if s.branch})
    if not teacher_branches:
        raise HTTPException(status_code=400, detail="No subjects assigned to this teacher")

    session_branch = request.session.get("teacher_branch")
    selected_branch = session_branch if (session_branch in teacher_branches) else (branch if (branch in teacher_branches) else teacher_branches[0])

    subjects_for_branch = [s for s in teacher_subjects_all if s.branch == selected_branch]
    if not subjects_for_branch:
        raise HTTPException(status_code=400, detail="No subjects for selected branch")

    session_subject_id = request.session.get("teacher_subject_id")
    selected_subject_id = int(session_subject_id) if session_subject_id else (int(subject_id) if subject_id else subjects_for_branch[0].id)
    valid_subject_ids = {s.id for s in subjects_for_branch}
    if selected_subject_id not in valid_subject_ids:
        # If teacher changed branch, keep UI simple by auto-selecting the first subject.
        selected_subject_id = subjects_for_branch[0].id

    selected_subject_name = next((s.name for s in subjects_for_branch if s.id == selected_subject_id), "")

    # UI selections
    selected_year = int(year) if year else date.today().year
    selected_student_id = int(student_id) if student_id else None

    query = db.query(models.Student).filter(models.Student.branch == selected_branch)
    if selected_student_id:
        query = query.filter(models.Student.id == selected_student_id)
    students = query.all()
    total_students = len(students)

    today = selected_date if selected_date else date.today().strftime("%Y-%m-%d")
    year_start = f"{selected_year}-01-01"
    year_end = f"{selected_year}-12-31"

    # ================= TODAY PRESENT / ABSENT ================= #
    present_query = db.query(models.Attendance).join(models.Student).filter(
        models.Attendance.date == today,
        models.Attendance.status == "Present",
        models.Attendance.subject_id == selected_subject_id,
        models.Student.branch == selected_branch,
    )
    absent_query = db.query(models.Attendance).join(models.Student).filter(
        models.Attendance.date == today,
        models.Attendance.status == "Absent",
        models.Attendance.subject_id == selected_subject_id,
        models.Student.branch == selected_branch,
    )
    if selected_student_id:
        present_query = present_query.filter(models.Attendance.student_id == selected_student_id)
        absent_query = absent_query.filter(models.Attendance.student_id == selected_student_id)

    present_today = present_query.count()
    absent_today = absent_query.count()

    # ================= MONTHLY ANALYSIS (Jan-Dec) ================= #
    months = [
        "January",
        "February",
        "March",
        "April",
        "May",
        "June",
        "July",
        "August",
        "September",
        "October",
        "November",
        "December",
    ]
    # Monthly counts for teacher dashboard (Present/Absent/Leave).
    # WeekOff is intentionally ignored here since the request asks only these 3.
    monthly_data = defaultdict(lambda: {"present": 0, "absent": 0, "leave": 0})

    monthly_records_q = (
        db.query(models.Attendance)
        .join(models.Student)
        .filter(
            models.Attendance.date >= year_start,
            models.Attendance.date <= year_end,
            models.Attendance.subject_id == selected_subject_id,
            models.Student.branch == selected_branch,
        )
    )
    if selected_student_id:
        monthly_records_q = monthly_records_q.filter(models.Attendance.student_id == selected_student_id)

    monthly_records = monthly_records_q.all()
    for r in monthly_records:
        record_date = r.date
        if isinstance(record_date, str):
            record_date = datetime.strptime(record_date, "%Y-%m-%d").date()
        month_idx = record_date.month - 1
        if r.status == "Present":
            monthly_data[month_idx]["present"] += 1
        elif r.status == "Absent":
            monthly_data[month_idx]["absent"] += 1
        elif r.status == "Leave":
            monthly_data[month_idx]["leave"] += 1

    monthly_analysis = []
    for i in range(12):
        present = monthly_data[i]["present"]
        absent = monthly_data[i]["absent"]
        leave = monthly_data[i]["leave"]

        total = present + absent + leave
        if total > 0:
            present_percent = round((present / total) * 100)
            absent_percent = round((absent / total) * 100)
            leave_percent = max(0, 100 - present_percent - absent_percent)
        else:
            present_percent = 0
            absent_percent = 0
            leave_percent = 0

        monthly_analysis.append(
            {
                "month": months[i],
                # Percentages for the existing month bar rows
                "present": present_percent,
                "absent": absent_percent,
                "leave": leave_percent,
                # Counts for the hover tooltips/graph
                "present_count": present,
                "absent_count": absent,
                "leave_count": leave,
            }
        )

    # ================= WEEKLY ANALYSIS (month -> weeks) ================= #
    # Week buckets inside month: 1-7, 8-14, 15-21, 22-28, 29-31
    weekly_counts = defaultdict(lambda: defaultdict(lambda: {"present": 0, "absent": 0}))
    for r in monthly_records:
        record_date = r.date
        if isinstance(record_date, str):
            record_date = datetime.strptime(record_date, "%Y-%m-%d").date()
        month_idx = record_date.month - 1
        week_idx = min(((record_date.day - 1) // 7) + 1, 5)
        if r.status == "Present":
            weekly_counts[month_idx][week_idx]["present"] += 1
        elif r.status == "Absent":
            weekly_counts[month_idx][week_idx]["absent"] += 1

    weekly_analysis = {}
    for month_idx in range(12):
        weekly_analysis[month_idx] = []
        for week_idx in range(1, 6):
            present = weekly_counts[month_idx][week_idx]["present"]
            absent = weekly_counts[month_idx][week_idx]["absent"]
            total = present + absent
            present_percent = round((present / total) * 100) if total > 0 else 0
            weekly_analysis[month_idx].append(
                {
                    "week": week_idx,
                    "label": f"Week {week_idx}",
                    "present": present_percent,
                    "absent": 100 - present_percent if total > 0 else 0,
                    "total": total,
                }
            )

    # Arrays for client-side chart rendering (avoid templating inside <script> blocks).
    monthly_months = [m["month"] for m in monthly_analysis]
    monthly_present = [m["present"] for m in monthly_analysis]
    monthly_absent = [m["absent"] for m in monthly_analysis]
    monthly_leave = [m["leave"] for m in monthly_analysis]

    monthly_present_counts = [m["present_count"] for m in monthly_analysis]
    monthly_absent_counts = [m["absent_count"] for m in monthly_analysis]
    monthly_leave_counts = [m["leave_count"] for m in monthly_analysis]

    # ================= STUDENT DATA (attendance % within selected year) ================= #
    student_ids = [s.id for s in students]
    today_attendance_rows = {}
    if student_ids:
        today_rows = db.query(models.Attendance).filter(
            models.Attendance.student_id.in_(student_ids),
            models.Attendance.date == today,
            models.Attendance.subject_id == selected_subject_id,
        ).all()
        for row in today_rows:
            today_attendance_rows[row.student_id] = row.status

    students_data = []
    for student in students:
        student_records = db.query(models.Attendance).filter(
            models.Attendance.student_id == student.id,
            models.Attendance.date >= year_start,
            models.Attendance.date <= year_end,
            models.Attendance.subject_id == selected_subject_id,
        ).all()

        total_records = len(student_records)
        if total_records > 0:
            present_count = sum(1 for r in student_records if r.status == "Present")
            percentage = round((present_count / total_records) * 100, 2)
        else:
            percentage = 0

        students_data.append(
            {
                "id": student.id,
                "name": student.name,
                "roll_no": student.roll_no,
                "branch": student.branch,
                "attendance_percentage": percentage,
                "marked_today": True if today_attendance_rows.get(student.id) else False,
                "today_status": today_attendance_rows.get(student.id, ""),
            }
        )

    # ================= WEEKLY SHEET (Mon-Sun) ================= #
    status_code_map = {
        "Present": "P",
        "Absent": "A",
        "Leave": "L",
        "WeekOff": "WO",
    }
    status_class_map = {
        "P": "status-present",
        "A": "status-absent",
        "L": "status-leave",
        "WO": "status-weekoff",
        "DM": "status-dm",
    }

    selected_date_obj = datetime.strptime(today, "%Y-%m-%d").date()
    if week_start:
        week_start_obj = datetime.strptime(week_start, "%Y-%m-%d").date()
    else:
        week_start_obj = selected_date_obj - timedelta(days=selected_date_obj.weekday())

    week_dates = [week_start_obj + timedelta(days=i) for i in range(7)]
    week_start_str = week_start_obj.strftime("%d %B %Y")

    weekly_attendance_map = defaultdict(dict)
    if student_ids:
        week_start_iso = week_dates[0].strftime("%Y-%m-%d")
        week_end_iso = week_dates[-1].strftime("%Y-%m-%d")
        weekly_rows = (
            db.query(models.Attendance)
            .filter(
                models.Attendance.student_id.in_(student_ids),
                models.Attendance.date >= week_start_iso,
                models.Attendance.date <= week_end_iso,
                models.Attendance.subject_id == selected_subject_id,
            )
            .all()
        )
        for row in weekly_rows:
            weekly_attendance_map[row.student_id][row.date] = row.status

    weekly_day_headers = [
        {
            "label": d.strftime("%a"),
            "display_date": d.strftime("%d %b"),
            "iso_date": d.strftime("%Y-%m-%d"),
        }
        for d in week_dates
    ]

    weekly_rows = []
    overall_present = overall_absent = overall_leave = overall_marked = 0
    for s in students_data:
        day_cells = []
        present_count = absent_count = leave_count = total_marked = 0
        for d in week_dates:
            d_iso = d.strftime("%Y-%m-%d")
            raw_status = weekly_attendance_map.get(s["id"], {}).get(d_iso, "")
            code = status_code_map.get(raw_status, "DM")
            # Ignore WO in percentage denominators.
            if code in ("P", "A", "L"):
                total_marked += 1
                if code == "P":
                    present_count += 1
                elif code == "A":
                    absent_count += 1
                elif code == "L":
                    leave_count += 1

            day_cells.append(
                {
                    "date_iso": d_iso,
                    "code": code,
                    "status": raw_status if raw_status else "DM",
                    "css": status_class_map.get(code, "status-dm"),
                }
            )

        present_percent = round((present_count / total_marked) * 100) if total_marked else 0
        absent_percent = round((absent_count / total_marked) * 100) if total_marked else 0
        leave_percent = round((leave_count / total_marked) * 100) if total_marked else 0

        weekly_rows.append(
            {
                "student_id": s["id"],
                "roll_no": s["roll_no"],
                "name": s["name"],
                "section": s["branch"],
                "days": day_cells,
                "total_count": total_marked,
                "present_percent": present_percent,
                "absent_percent": absent_percent,
                "leave_percent": leave_percent,
            }
        )

        overall_present += present_count
        overall_absent += absent_count
        overall_leave += leave_count
        overall_marked += total_marked

    overall_present_percent = round((overall_present / overall_marked) * 100) if overall_marked else 0
    overall_absent_percent = round((overall_absent / overall_marked) * 100) if overall_marked else 0
    overall_leave_percent = round((overall_leave / overall_marked) * 100) if overall_marked else 0

    # ================= RANKING ================= #
    top_5 = sorted(students_data, key=lambda x: x["attendance_percentage"], reverse=True)[:5]
    low_5 = sorted(
        [s for s in students_data if s["attendance_percentage"] < 75],
        key=lambda x: x["attendance_percentage"],
    )[:5]

    # All students list for dropdowns (filtered by branch, so it stays relevant)
    all_students = db.query(models.Student).filter(models.Student.branch == selected_branch).all()

    return templates.TemplateResponse(
        "teacher_dashboard.html",
        {
            "request": request,
            "students": students_data,
            "students_json": students_data,
            "all_students": all_students,
            "total_students": total_students,
            "present_today": present_today,
            "absent_today": absent_today,
            "today": today,
            "selected_branch": selected_branch,
            "teacher_branches": teacher_branches,
            "subjects": [{"id": s.id, "name": s.name} for s in subjects_for_branch],
            "selected_subject_id": str(selected_subject_id),
            "selected_subject_name": selected_subject_name,
            "selected_date": today,
            "selected_year": str(selected_year),
            "selected_student_id": str(selected_student_id or ""),
            "top_5": top_5,
            "low_5": low_5,
            "monthly_analysis": monthly_analysis,
            "monthly_months": monthly_months,
            "monthly_present": monthly_present,
            "monthly_absent": monthly_absent,
            "monthly_leave": monthly_leave,
            "monthly_present_counts": monthly_present_counts,
            "monthly_absent_counts": monthly_absent_counts,
            "monthly_leave_counts": monthly_leave_counts,
            "weekly_analysis_json": json.dumps(weekly_analysis),
            "weekly_sheet_headers": weekly_day_headers,
            "weekly_sheet_rows": weekly_rows,
            "weekly_week_start": week_start_str,
            "weekly_present_percent": overall_present_percent,
            "weekly_absent_percent": overall_absent_percent,
            "weekly_leave_percent": overall_leave_percent,
        },
    )


def _student_initials(name: str) -> str:
    parts = (name or "").strip().split()
    if not parts:
        return "?"
    if len(parts) == 1:
        return parts[0][:2].upper()
    return (parts[0][0] + parts[-1][0]).upper()


def _attendance_ring_color(pct: int) -> str:
    if pct > 90:
        return "#22c55e"
    if pct >= 75:
        return "#84cc16"
    if pct >= 50:
        return "#eab308"
    return "#ef4444"


@app.get("/admin/attendance-report", response_class=HTMLResponse)
def admin_attendance_report(
    request: Request,
    branch: str,
    student_name: str = "",
    student_roll: str = "",
    db: Session = Depends(get_db),
):
    role = request.session.get("role")
    if not role:
        return RedirectResponse("/login", status_code=303)
    if role != "admin":
        return RedirectResponse("/dashboard", status_code=303)

    if branch not in ADMIN_REPORT_BRANCHES:
        return RedirectResponse("/dashboard", status_code=303)

    subjects = (
        db.query(models.Subject)
        .filter(models.Subject.branch == branch)
        .order_by(models.Subject.name)
        .all()
    )

    students_q = (
        db.query(models.Student)
        .filter(models.Student.branch == branch)
        .order_by(models.Student.name)
    )
    qn = (student_name or "").strip()
    qr = (student_roll or "").strip()
    if qn:
        students_q = students_q.filter(models.Student.name.ilike(f"%{qn}%"))
    if qr:
        students_q = students_q.filter(models.Student.roll_no.ilike(f"%{qr}%"))
    students = students_q.all()

    student_ids = [s.id for s in students]
    attendance_rows: List[models.Attendance] = []
    if student_ids:
        attendance_rows = (
            db.query(models.Attendance)
            .filter(
                models.Attendance.student_id.in_(student_ids),
                models.Attendance.subject_id.isnot(None),
            )
            .all()
        )

    cell: Dict[int, Dict[int, Dict[str, int]]] = defaultdict(
        lambda: defaultdict(lambda: {"p": 0, "a": 0})
    )
    for att in attendance_rows:
        sub_id = att.subject_id
        if sub_id is None:
            continue
        sid = att.student_id
        if att.status == "Present":
            cell[sid][sub_id]["p"] += 1
        else:
            cell[sid][sub_id]["a"] += 1

    buckets = {"gt90": 0, "75_90": 0, "50_75": 0, "lt50": 0}
    report_rows: List[Dict[str, Any]] = []

    for stu in students:
        tp = 0
        ta = 0
        subj_cells: Dict[int, Dict[str, Any]] = {}
        for subj in subjects:
            p = cell[stu.id][subj.id]["p"]
            a = cell[stu.id][subj.id]["a"]
            tp += p
            ta += a
            den = p + a
            pct = round(100 * p / den) if den else 0
            subj_cells[subj.id] = {
                "name": subj.name,
                "present": p,
                "absent": a,
                "pct": pct,
                "ring_color": _attendance_ring_color(pct),
            }
        den_tot = tp + ta
        total_pct = round(100 * tp / den_tot) if den_tot else 0

        if den_tot == 0:
            buckets["lt50"] += 1
        elif total_pct > 90:
            buckets["gt90"] += 1
        elif total_pct >= 75:
            buckets["75_90"] += 1
        elif total_pct >= 50:
            buckets["50_75"] += 1
        else:
            buckets["lt50"] += 1

        report_rows.append(
            {
                "id": stu.id,
                "name": stu.name,
                "roll_no": stu.roll_no,
                "initials": _student_initials(stu.name),
                "total_pct": total_pct,
                "total_present": tp,
                "total_absent": ta,
                "total_ring_color": _attendance_ring_color(total_pct),
                "subjects": subj_cells,
            }
        )

    total_students = len(students)
    donut_chart_json = json.dumps(
        {
            "labels": [
                ">90% Attendance",
                "75–90% Attendance",
                "50–75% Attendance",
                "<50% Attendance",
            ],
            "data": [
                buckets["gt90"],
                buckets["75_90"],
                buckets["50_75"],
                buckets["lt50"],
            ],
            "colors": ["#3b82f6", "#22c55e", "#eab308", "#ef4444"],
            "legend_counts": [
                buckets["gt90"],
                buckets["75_90"],
                buckets["50_75"],
                buckets["lt50"],
            ],
        }
    )

    return templates.TemplateResponse(
        "admin_attendance_report.html",
        {
            "request": request,
            "branch": branch,
            "subjects": subjects,
            "report_rows": report_rows,
            "total_students": total_students,
            "donut_chart_json": donut_chart_json,
            "filter_name": qn,
            "filter_roll": qr,
            "buckets": buckets,
        },
    )


# ================= MARK ATTENDANCE ================= #
@app.post("/mark-attendance")
def mark_attendance(
    request: Request,
    student_id: int = Form(...),
    status: str = Form(...),
    selected_date: str = Form(None),
    branch: str = Form(None),
    subject_id: int = Form(...),
    year: str = Form(None),
    filter_student_id: str = Form(None),
    db: Session = Depends(get_db)
):

    role_required(request, ["teacher"])

    today = selected_date if selected_date else date.today().strftime("%Y-%m-%d")

    # Enforce subject permission: teacher can mark only their assigned subject.
    teacher_username = request.session.get("user")
    teacher = (
        db.query(models.User)
        .filter(models.User.username == teacher_username, models.User.role == "teacher")
        .first()
    )
    if not teacher:
        raise HTTPException(status_code=403, detail="Teacher profile not found")

    assignment = (
        db.query(models.TeacherSubjectAssignment)
        .filter(
            models.TeacherSubjectAssignment.teacher_id == teacher.id,
            models.TeacherSubjectAssignment.subject_id == subject_id,
        )
        .first()
    )
    if not assignment:
        raise HTTPException(status_code=403, detail="Subject not assigned to this teacher")

    allowed_statuses = {"Present", "Absent", "Leave", "WeekOff"}
    if status not in allowed_statuses:
        raise HTTPException(status_code=400, detail="Invalid attendance status")

    existing = db.query(models.Attendance).filter(
        models.Attendance.student_id == student_id,
        models.Attendance.date == today,
        models.Attendance.subject_id == subject_id,
    ).first()

    if existing:
        # Allow edit: update the status if already present for that day.
        existing.status = status
    else:
        db.add(
            models.Attendance(
                student_id=student_id,
                date=today,
                status=status,
                subject_id=subject_id,
            )
        )
    db.commit()

    redirect_url = f"/dashboard?selected_date={today}&subject_id={subject_id}"
    if branch:
        redirect_url += f"&branch={branch}"
    if year:
        redirect_url += f"&year={year}"
    if filter_student_id:
        redirect_url += f"&student_id={filter_student_id}"
    return RedirectResponse(redirect_url, status_code=303)


# ================= LIVE ATTENDANCE (REAL-TIME UI) ================= #
class LiveMarkRequest(BaseModel):
    student_id: int
    status_code: str  # P, A, L, WO, DM
    date: str
    branch: Optional[str] = None
    subject_id: Optional[int] = None


def _status_code_from_db_status(db_status: Optional[str]) -> str:
    if db_status == "Present":
        return "P"
    if db_status == "Absent":
        return "A"
    if db_status == "Leave":
        return "L"
    if db_status == "WeekOff":
        return "WO"
    # Legacy / removed types: treat as not marked
    return "DM"


def _db_status_from_code(code: str) -> Optional[str]:
    if code == "P":
        return "Present"
    if code == "A":
        return "Absent"
    if code == "L":
        return "Leave"
    if code == "WO":
        return "WeekOff"
    return None  # DM => delete


@app.get("/live-attendance", response_class=HTMLResponse)
def live_attendance_page(
    request: Request,
    selected_date: str = None,
    branch: str = None,
    db: Session = Depends(get_db),
):
    role_required(request, ["teacher"])

    selected = selected_date if selected_date else date.today().strftime("%Y-%m-%d")

    students_q = db.query(models.Student)
    if branch:
        students_q = students_q.filter(models.Student.branch == branch)
    students = students_q.order_by(models.Student.id).all()

    sections_rows = db.query(models.Student.branch).distinct().all()
    sections = sorted({row[0] for row in sections_rows if row and row[0]})

    student_ids = [s.id for s in students]
    attendance_rows = []
    if student_ids:
        attendance_rows = (
            db.query(models.Attendance)
            .filter(models.Attendance.student_id.in_(student_ids), models.Attendance.date == selected)
            .all()
        )
    attendance_map = {r.student_id: r.status for r in attendance_rows}

    counts = {"P": 0, "A": 0, "L": 0, "WO": 0, "DM": 0}
    students_payload = []
    for s in students:
        code = _status_code_from_db_status(attendance_map.get(s.id))
        counts[code] += 1
        students_payload.append(
            {
                "id": s.id,
                "roll_no": s.roll_no,
                "name": s.name,
                "section": s.branch,
                "code": code,
            }
        )

    total_students = len(students_payload)
    # Percentages should ignore WeekOff (WO).
    total_marked = max(0, counts["P"] + counts["A"] + counts["L"])
    present_pct = round((counts["P"] / total_marked) * 100, 2) if total_marked else 0
    absent_pct = round((counts["A"] / total_marked) * 100, 2) if total_marked else 0
    leave_pct = round((counts["L"] / total_marked) * 100, 2) if total_marked else 0

    return templates.TemplateResponse(
        "live_attendance.html",
        {
            "request": request,
            "selected_date": selected,
            "selected_branch": branch or "",
            "sections": sections,
            "students": students_payload,
            "counts": counts,
            "total_students": total_students,
            "present_pct": present_pct,
            "absent_pct": absent_pct,
            "leave_pct": leave_pct,
        },
    )


@app.post("/api/live/attendance/mark")
def api_live_mark_attendance(payload: LiveMarkRequest, request: Request, db: Session = Depends(get_db)):
    role_required(request, ["teacher"])

    # Resolve subject_id (required for subject-specific attendance).
    teacher_username = request.session.get("user")
    teacher = (
        db.query(models.User)
        .filter(models.User.username == teacher_username, models.User.role == "teacher")
        .first()
    )
    if not teacher:
        raise HTTPException(status_code=403, detail="Teacher profile not found")

    subject_id = payload.subject_id
    if not subject_id:
        subj_q = (
            db.query(models.Subject)
            .join(
                models.TeacherSubjectAssignment,
                models.TeacherSubjectAssignment.subject_id == models.Subject.id,
            )
            .filter(models.TeacherSubjectAssignment.teacher_id == teacher.id)
        )
        if payload.branch:
            subj_q = subj_q.filter(models.Subject.branch == payload.branch)
        first_subj = subj_q.order_by(models.Subject.id).first()
        if not first_subj:
            raise HTTPException(status_code=400, detail="No subject found for teacher/branch")
        subject_id = first_subj.id
    else:
        # Enforce permission: teacher can only mark their assigned subject.
        assignment = (
            db.query(models.TeacherSubjectAssignment)
            .filter(
                models.TeacherSubjectAssignment.teacher_id == teacher.id,
                models.TeacherSubjectAssignment.subject_id == subject_id,
            )
            .first()
        )
        if not assignment:
            raise HTTPException(status_code=403, detail="Subject not assigned to this teacher")

    allowed_codes = {"P", "A", "L", "WO", "DM"}
    if payload.status_code not in allowed_codes:
        raise HTTPException(status_code=400, detail="Invalid status code")

    day = payload.date
    code = payload.status_code

    # Upsert or delete for DM reset.
    if code == "DM":
        existing = (
            db.query(models.Attendance)
            .filter(
                models.Attendance.student_id == payload.student_id,
                models.Attendance.date == day,
                models.Attendance.subject_id == subject_id,
            )
            .first()
        )
        if existing:
            db.delete(existing)
            db.commit()
    else:
        db_status = _db_status_from_code(code)
        existing = (
            db.query(models.Attendance)
            .filter(
                models.Attendance.student_id == payload.student_id,
                models.Attendance.date == day,
                models.Attendance.subject_id == subject_id,
            )
            .first()
        )
        if existing:
            existing.status = db_status
        else:
            db.add(
                models.Attendance(
                    student_id=payload.student_id,
                    date=day,
                    status=db_status,
                    subject_id=subject_id,
                )
            )
        db.commit()

    # Recompute stats for currently visible students (branch filter).
    students_q = db.query(models.Student)
    if payload.branch:
        students_q = students_q.filter(models.Student.branch == payload.branch)
    students = students_q.order_by(models.Student.id).all()
    student_ids = [s.id for s in students]

    attendance_rows = []
    if student_ids:
        attendance_rows = (
            db.query(models.Attendance)
            .filter(
                models.Attendance.student_id.in_(student_ids),
                models.Attendance.date == day,
                models.Attendance.subject_id == subject_id,
            )
            .all()
        )
    attendance_map = {r.student_id: r.status for r in attendance_rows}

    counts = {"P": 0, "A": 0, "L": 0, "WO": 0, "DM": 0}
    for s in students:
        c = _status_code_from_db_status(attendance_map.get(s.id))
        counts[c] += 1

    # Percentages should ignore WeekOff (WO).
    total_marked = max(0, counts["P"] + counts["A"] + counts["L"])
    present_pct = round((counts["P"] / total_marked) * 100, 2) if total_marked else 0
    absent_pct = round((counts["A"] / total_marked) * 100, 2) if total_marked else 0
    leave_pct = round((counts["L"] / total_marked) * 100, 2) if total_marked else 0

    # Updated code for the specific student.
    updated_row = (
        db.query(models.Attendance)
        .filter(
            models.Attendance.student_id == payload.student_id,
            models.Attendance.date == day,
            models.Attendance.subject_id == subject_id,
        )
        .first()
    )
    updated_code = _status_code_from_db_status(updated_row.status if updated_row else None)

    return {
        "ok": True,
        "selected_student_id": payload.student_id,
        "student_code": updated_code,
        "counts": counts,
        "total_students": len(students),
        "present_pct": present_pct,
        "absent_pct": absent_pct,
        "leave_pct": leave_pct,
    }


# ================= LOGOUT ================= #
@app.get("/")
def home():
    return RedirectResponse("/login", status_code=303)
# ================= TEACHER: ADD STUDENT ================= #
@app.post("/add-student")
def add_student(
    request: Request,
    name: str = Form(...),
    roll_no: str = Form(...),
    branch: str = Form(...),
    batch: str = Form(""),
    program: str = Form(""),
    db: Session = Depends(get_db),
):
    role_required(request, ["teacher"])

    existing = db.query(models.Student).filter(models.Student.roll_no == roll_no).first()
    if existing:
        raise HTTPException(status_code=400, detail="Student already exists")

    b = (batch or "").strip() or None
    p = (program or "").strip() or None
    student = models.Student(name=name, roll_no=roll_no, branch=branch, batch=b, program=p)
    db.add(student)
    db.commit()

    # Send teacher back to dashboard; keep branch context.
    return RedirectResponse(f"/dashboard?branch={branch}", status_code=303)


def _build_student_full_report_pdf(ctx: Dict[str, Any]) -> StreamingResponse:
    buffer = BytesIO()
    doc = SimpleDocTemplate(
        buffer,
        pagesize=landscape(A4),
        rightMargin=28,
        leftMargin=28,
        topMargin=30,
        bottomMargin=36,
    )
    styles = getSampleStyleSheet()
    brown = colors.HexColor("#4a3728")
    beige = colors.HexColor("#e8dcc8")
    h = ParagraphStyle("RepH1", parent=styles["Heading1"], fontSize=13, textColor=brown)

    story: List[Any] = []
    story.append(Paragraph("<b>STUDENT ALL ATTENDANCE REPORT</b>", h))
    story.append(Spacer(1, 8))

    st = ctx["student"]
    info_data = [
        ["Student Name", st.name.upper()],
        ["Student ID", str(st.roll_no)],
        ["Batch", ctx["batch_display"]],
        ["Department", ctx["department_name"]],
        ["Class/Year", ctx["program_display"]],
        ["Session", ctx["session_label"]],
        [
            "Session totals",
            f"Subjects: {ctx['total_subjects']} | Present: {ctx['present_marks']} | "
            f"Absent: {ctx['absent_marks']} | Late: {ctx['late_marks']} | "
            f"Half day: {ctx['half_marks']} | Overall %: {ctx['attendance_percentage']}%",
        ],
    ]
    t_info = Table(info_data, colWidths=[1.2 * inch, 9.3 * inch])
    t_info.setStyle(
        TableStyle(
            [
                ("BACKGROUND", (0, 0), (0, -1), beige),
                ("TEXTCOLOR", (0, 0), (-1, -1), brown),
                ("BOX", (0, 0), (-1, -1), 0.75, brown),
                ("INNERGRID", (0, 0), (-1, -1), 0.5, brown),
                ("FONTSIZE", (0, 0), (-1, -1), 8),
                ("VALIGN", (0, 0), (-1, -1), "MIDDLE"),
            ]
        )
    )
    story.append(t_info)
    story.append(Spacer(1, 8))

    wd_header = ["Day of week", "Present", "Absent"]
    wd_rows = [[w["label"], str(w["present"]), str(w["absent"])] for w in ctx["weekday_rows"]]
    t_wd = Table([wd_header] + wd_rows, colWidths=[3.2 * inch, 1.1 * inch, 1.1 * inch])
    t_wd.setStyle(
        TableStyle(
            [
                ("BACKGROUND", (0, 0), (-1, 0), beige),
                ("BOX", (0, 0), (-1, -1), 0.5, brown),
                ("INNERGRID", (0, 0), (-1, -1), 0.25, brown),
                ("FONTSIZE", (0, 0), (-1, -1), 8),
            ]
        )
    )
    story.append(t_wd)
    story.append(Spacer(1, 10))

    sub_h = ParagraphStyle("RepH2", parent=styles["Heading2"], fontSize=11, textColor=brown)
    story.append(
        Paragraph(
            f"<b>Subject attendance — {ctx['month_name']} {ctx['selected_year']}</b>",
            sub_h,
        )
    )
    story.append(Spacer(1, 6))

    ndays = ctx["ndays"]
    sr = ctx["subject_rows"]
    header = ["#", "Code", "Subject", "Faculty", "Cr"] + [str(d) for d in range(1, ndays + 1)] + ["TP", "TA", "TL", "%"]
    dat: List[List[Any]] = [header]
    day_w = 0.128 * inch
    col_widths = (
        [0.2 * inch, 0.55 * inch, 1.05 * inch, 1.05 * inch, 0.26 * inch]
        + [day_w] * ndays
        + [0.2 * inch, 0.2 * inch, 0.2 * inch, 0.28 * inch]
    )
    for row in sr:
        line: List[Any] = [
            str(row["i"]),
            (row["code"] or "")[:12],
            (row["name"] or "")[:34],
            (row["faculty"] or "")[:28],
            str(row["credit"] or ""),
        ]
        line += row["cells"]
        line += [str(row["tp"]), str(row["ta"]), str(row["tl"]), f"{row['pct']}%"]
        dat.append(line)

    t_grid = Table(dat, colWidths=col_widths, repeatRows=1)
    t_grid.setStyle(
        TableStyle(
            [
                ("BACKGROUND", (0, 0), (-1, 0), beige),
                ("TEXTCOLOR", (0, 0), (-1, -1), brown),
                ("BOX", (0, 0), (-1, -1), 0.5, brown),
                ("INNERGRID", (0, 0), (-1, -1), 0.2, brown),
                ("FONTSIZE", (0, 0), (-1, -1), 6),
            ]
        )
    )
    story.append(t_grid)
    story.append(Spacer(1, 10))

    sum_header = ["Subject", "Faculty", "Present", "Absent", "Late", "%"]
    sum_body = [
        [
            (row["name"] or "")[:42],
            (row["faculty"] or "")[:36],
            str(row["tp"]),
            str(row["ta"]),
            str(row["tl"]),
            f"{row['pct']}%",
        ]
        for row in sr
    ]
    t_sum = Table([sum_header] + sum_body, colWidths=[2.2 * inch, 2 * inch, 0.7 * inch, 0.7 * inch, 0.7 * inch, 0.6 * inch])
    t_sum.setStyle(
        TableStyle(
            [
                ("BACKGROUND", (0, 0), (-1, 0), beige),
                ("BOX", (0, 0), (-1, -1), 0.5, brown),
                ("INNERGRID", (0, 0), (-1, -1), 0.25, brown),
                ("FONTSIZE", (0, 0), (-1, -1), 7),
            ]
        )
    )
    story.append(Paragraph("<b>Subject-wise summary</b>", sub_h))
    story.append(Spacer(1, 4))
    story.append(t_sum)
    story.append(Spacer(1, 12))
    story.append(
        Paragraph(
            f"<i>Working sessions (year): {ctx['working_days']} | "
            f"Authorized signature: ___________________________ | Date: {ctx['report_date']}</i>",
            styles["Normal"],
        )
    )

    doc.build(story)
    buffer.seek(0)
    safe_name = f"attendance_report_{st.roll_no}_{ctx['selected_year']}.pdf".replace(" ", "_")
    return StreamingResponse(
        buffer,
        media_type="application/pdf",
        headers={"Content-Disposition": f'attachment; filename="{safe_name}"'},
    )


# ================= STUDENT DASHBOARD ================= #
@app.get("/student-dashboard", response_class=HTMLResponse)
def student_dashboard(
    request: Request,
    year: str = None,
    month: str = None,
    db: Session = Depends(get_db),
):
    role_required(request, ["student"])

    student_id = request.session.get("student_id")
    if not student_id:
        return RedirectResponse("/login", status_code=303)

    student = db.query(models.Student).filter(models.Student.id == int(student_id)).first()

    if not student:
        raise HTTPException(status_code=404, detail="Student profile not found")

    selected_year = int(year) if year else date.today().year
    today = date.today()
    if month is not None and str(month).strip() != "":
        report_month = max(1, min(12, int(month)))
    else:
        report_month = today.month if selected_year == today.year else 1

    ctx = build_student_attendance_report_context(db, student, selected_year, report_month)

    years = list(range(date.today().year - 4, date.today().year + 1))
    if selected_year not in years:
        years.append(selected_year)
        years = sorted(years)

    return templates.TemplateResponse(
        "student_dashboard.html",
        {
            "request": request,
            **ctx,
            "years": years,
        },
    )


@app.get("/student/full-report.pdf")
def student_full_report_pdf(
    request: Request,
    year: str = None,
    month: str = None,
    db: Session = Depends(get_db),
):
    role_required(request, ["student"])
    student_id = request.session.get("student_id")
    if not student_id:
        return RedirectResponse("/login", status_code=303)
    student = db.query(models.Student).filter(models.Student.id == int(student_id)).first()
    if not student:
        raise HTTPException(status_code=404, detail="Student profile not found")

    selected_year = int(year) if year else date.today().year
    today = date.today()
    if month is not None and str(month).strip() != "":
        report_month = max(1, min(12, int(month)))
    else:
        report_month = today.month if selected_year == today.year else 1

    ctx = build_student_attendance_report_context(db, student, selected_year, report_month)
    return _build_student_full_report_pdf(ctx)


# ================= PDF REPORT ================= #
def _build_pdf_response(title: str, lines: list[str], filename: str) -> StreamingResponse:
    buffer = BytesIO()
    page = canvas.Canvas(buffer, pagesize=A4)
    width, height = A4

    y = height - 60
    page.setFont("Helvetica-Bold", 16)
    page.drawString(50, y, title[:110])
    y -= 28

    page.setFont("Helvetica", 10)
    for line in lines:
        if y < 50:
            page.showPage()
            page.setFont("Helvetica", 10)
            y = height - 60
        page.drawString(50, y, line[:160])
        y -= 14

    page.showPage()
    page.save()
    buffer.seek(0)

    return StreamingResponse(
        buffer,
        media_type="application/pdf",
        headers={"Content-Disposition": f'attachment; filename="{filename}"'},
    )


@app.get("/download-pdf")
def download_pdf(
    request: Request,
    branch: str = None,
    year: str = None,
    student_id: str = None,
    db: Session = Depends(get_db),
):
    role = request.session.get("role")
    if not role:
        return RedirectResponse("/login", status_code=303)

    selected_year = int(year) if year else date.today().year
    year_start = f"{selected_year}-01-01"
    year_end = f"{selected_year}-12-31"

    months = [
        "January",
        "February",
        "March",
        "April",
        "May",
        "June",
        "July",
        "August",
        "September",
        "October",
        "November",
        "December",
    ]

    students = []
    if role == "student":
        student_id_from_session = request.session.get("student_id")
        if not student_id_from_session:
            raise HTTPException(status_code=403, detail="Student session not found")
        student = db.query(models.Student).filter(models.Student.id == int(student_id_from_session)).first()
        if not student:
            raise HTTPException(status_code=404, detail="Student profile not found")
        students = [student]
    else:
        students_q = db.query(models.Student)
        if branch:
            students_q = students_q.filter(models.Student.branch == branch)
        if student_id:
            students_q = students_q.filter(models.Student.id == int(student_id))
        students = students_q.all()

    student_ids = [s.id for s in students]
    if not student_ids:
        return _build_pdf_response(
            title=f"Attendance Report {selected_year}",
            lines=["No student data found for the selected filters."],
            filename=f"attendance_{selected_year}.pdf",
        )

    # Per-student attendance percentage
    student_lines = []
    for s in students:
        recs = db.query(models.Attendance).filter(
            models.Attendance.student_id == s.id,
            models.Attendance.date >= year_start,
            models.Attendance.date <= year_end,
        ).all()
        total = len(recs)
        present_count = sum(1 for r in recs if r.status == "Present")
        percent = round((present_count / total) * 100, 2) if total else 0
        student_lines.append(
            f"- {s.name} (Roll: {s.roll_no}, Branch: {s.branch}) => {percent}%"
        )

    # Monthly present/absent %
    monthly_counts = defaultdict(lambda: {"present": 0, "absent": 0})
    monthly_recs = db.query(models.Attendance).filter(
        models.Attendance.student_id.in_(student_ids),
        models.Attendance.date >= year_start,
        models.Attendance.date <= year_end,
    ).all()
    for r in monthly_recs:
        record_date = r.date
        if isinstance(record_date, str):
            record_date = datetime.strptime(record_date, "%Y-%m-%d").date()
        month_idx = record_date.month - 1
        if r.status == "Present":
            monthly_counts[month_idx]["present"] += 1
        else:
            monthly_counts[month_idx]["absent"] += 1

    monthly_lines = []
    for i in range(12):
        present = monthly_counts[i]["present"]
        absent = monthly_counts[i]["absent"]
        total = present + absent
        present_percent = round((present / total) * 100) if total > 0 else 0
        absent_percent = 100 - present_percent
        monthly_lines.append(
            f"{months[i]}: Present {present_percent}% | Absent {absent_percent}%"
        )

    filter_bits = [f"Year: {selected_year}"]
    if role != "student":
        if branch:
            filter_bits.append(f"Branch: {branch}")
        if student_id:
            filter_bits.append(f"Student ID: {student_id}")

    role_title = "Student" if role == "student" else "Teacher/Admin"
    title = f"Attendance Report ({role_title})"
    lines = []
    lines.append(title)
    lines.append(" | ".join(filter_bits))
    lines.append("")
    lines.append("Monthly Summary (Jan-Dec)")
    lines.extend(monthly_lines)
    lines.append("")
    lines.append("Student Attendance Percentage")
    lines.extend(student_lines)

    safe_filename = f"attendance_report_{role}_{selected_year}.pdf".replace(" ", "_")
    return _build_pdf_response(
        title=f"Attendance Report - {selected_year}",
        lines=lines,
        filename=safe_filename,
    )


# ================= ADMIN: USER MANAGEMENT ================= #
@app.post("/admin/add-subject")
def admin_add_subject(
    request: Request,
    branch: str = Form(...),
    subject_name: str = Form(...),
    subject_code: str = Form(""),
    subject_credit: str = Form(""),
    db: Session = Depends(get_db),
):
    role_required(request, ["admin"])

    name = (subject_name or "").strip()
    if not name:
        raise HTTPException(status_code=400, detail="Subject name is required")

    code = (subject_code or "").strip() or None
    credit = (subject_credit or "").strip() or None

    existing = (
        db.query(models.Subject)
        .filter(models.Subject.branch == branch, models.Subject.name == name)
        .first()
    )
    if not existing:
        db.add(models.Subject(name=name, branch=branch, code=code, credit=credit))
        db.commit()

    return RedirectResponse("/dashboard", status_code=303)


@app.post("/admin/create-user")
def admin_create_user(
    request: Request,
    username: str = Form(...),
    password: str = Form(...),
    role: str = Form(...),
    branch: str = Form(...),
    subject_id: str = Form(""),
    faculty_name: str = Form(""),
    db: Session = Depends(get_db),
):
    role_required(request, ["admin"])

    allowed_roles = {"teacher"}
    if role not in allowed_roles:
        raise HTTPException(status_code=400, detail="Invalid role. Only teacher allowed.")

    # Subject selection is optional: admin may create teacher now and assign subjects later.
    # Teacher dashboard will show an error if the teacher has no subjects assigned.

    existing = db.query(models.User).filter(models.User.username == username).first()
    if existing:
        raise HTTPException(status_code=400, detail="User already exists")

    user = models.User(username=username, password=hash_password(password), role=role)
    db.add(user)
    db.commit()
    db.refresh(user)

    fn = (faculty_name or "").strip() or None
    sid = int(subject_id) if (subject_id or "").strip().isdigit() else None

    if sid:
        subj = (
            db.query(models.Subject)
            .filter(models.Subject.branch == branch, models.Subject.id == sid)
            .first()
        )
        if not subj:
            raise HTTPException(
                status_code=403,
                detail="Selected subject is not in the chosen branch (or not found).",
            )
        assignment = (
            db.query(models.TeacherSubjectAssignment)
            .filter(
                models.TeacherSubjectAssignment.teacher_id == user.id,
                models.TeacherSubjectAssignment.subject_id == subj.id,
            )
            .first()
        )
        if not assignment:
            db.add(
                models.TeacherSubjectAssignment(
                    teacher_id=user.id,
                    subject_id=subj.id,
                    faculty_name=fn,
                )
            )
        else:
            assignment.faculty_name = fn
    db.commit()

    return RedirectResponse("/dashboard", status_code=303)


@app.post("/admin/delete-user")
def admin_delete_user(
    request: Request,
    user_id: int = Form(...),
    db: Session = Depends(get_db),
):
    role_required(request, ["admin"])

    current_username = request.session.get("user")
    user = db.query(models.User).filter(models.User.id == user_id).first()
    if not user:
        raise HTTPException(status_code=404, detail="User not found")

    if user.username == current_username:
        raise HTTPException(status_code=400, detail="You cannot delete your own account")

    if user.role == "teacher":
        db.query(models.TeacherSubjectAssignment).filter(
            models.TeacherSubjectAssignment.teacher_id == user.id
        ).delete(synchronize_session=False)

    db.delete(user)
    db.commit()

    return RedirectResponse("/dashboard", status_code=303)


@app.post("/admin/delete-assignment")
def admin_delete_assignment(
    request: Request,
    assignment_id: int = Form(...),
    db: Session = Depends(get_db),
):
    role_required(request, ["admin"])

    row = (
        db.query(models.TeacherSubjectAssignment)
        .filter(models.TeacherSubjectAssignment.id == assignment_id)
        .first()
    )
    if row:
        db.delete(row)
        db.commit()

    return RedirectResponse("/dashboard", status_code=303)


@app.post("/admin/update-teacher-modal")
def admin_update_teacher_modal(
    request: Request,
    user_id: int = Form(...),
    assignment_id: int = Form(...),
    new_username: str = Form(...),
    new_password: str = Form(""),
    faculty_name: str = Form(""),
    db: Session = Depends(get_db),
):
    role_required(request, ["admin"])

    user = db.query(models.User).filter(models.User.id == user_id).first()
    if not user or user.role != "teacher":
        raise HTTPException(status_code=404, detail="Teacher not found")

    username_conflict = (
        db.query(models.User)
        .filter(models.User.username == new_username, models.User.id != user_id)
        .first()
    )
    if username_conflict:
        raise HTTPException(status_code=400, detail="Username already exists")

    user.username = new_username.strip()
    pwd = (new_password or "").strip()
    if pwd:
        user.password = hash_password(pwd)

    asg = (
        db.query(models.TeacherSubjectAssignment)
        .filter(
            models.TeacherSubjectAssignment.id == assignment_id,
            models.TeacherSubjectAssignment.teacher_id == user.id,
        )
        .first()
    )
    if not asg:
        raise HTTPException(status_code=404, detail="Assignment not found for this teacher")

    asg.faculty_name = (faculty_name or "").strip() or None
    db.commit()

    return RedirectResponse("/dashboard", status_code=303)


# ================= ADMIN: UPDATE TEACHER ================= #
@app.post("/admin/update-teacher")
def admin_update_teacher(
    request: Request,
    user_id: int = Form(...),
    new_username: str = Form(...),
    new_password: str = Form(...),
    db: Session = Depends(get_db),
):
    role_required(request, ["admin"])

    user = db.query(models.User).filter(models.User.id == user_id).first()
    if not user:
        raise HTTPException(status_code=404, detail="Teacher not found")
    if user.role != "teacher":
        raise HTTPException(status_code=400, detail="Only teachers can be updated here")

    # Username must be unique across all users.
    username_conflict = (
        db.query(models.User)
        .filter(models.User.username == new_username, models.User.id != user_id)
        .first()
    )
    if username_conflict:
        raise HTTPException(status_code=400, detail="Username already exists")

    user.username = new_username
    user.password = hash_password(new_password)
    db.commit()

    return RedirectResponse("/dashboard", status_code=303)


@app.post("/admin/update-assignment-faculty")
def admin_update_assignment_faculty(
    request: Request,
    assignment_id: int = Form(...),
    faculty_name: str = Form(...),
    db: Session = Depends(get_db),
):
    role_required(request, ["admin"])

    row = (
        db.query(models.TeacherSubjectAssignment)
        .filter(models.TeacherSubjectAssignment.id == assignment_id)
        .first()
    )
    if not row:
        raise HTTPException(status_code=404, detail="Assignment not found")

    row.faculty_name = (faculty_name or "").strip() or None
    db.commit()

    return RedirectResponse("/dashboard", status_code=303)