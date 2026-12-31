"""
QR-code attendance (option 1: printed classroom QR + pending check-ins).

Flow
----
1. Each classroom has a printed QR encoding /checkin/<join_code>/.
2. A student scans it and identifies themselves with surname + phone
   digits (checked against the synced Student record and membership of
   that classroom). After the first success the phone is remembered
   with a signed cookie, so later scans are one tap.
3. The scan creates a pending CheckIn for today. No Attendance row yet.
4. When the tutor posts the session for that date (same day or days
   later), auto_submit_attendance() claims the pending check-ins:
   scanned = Present, everyone else on the roster = Absent. The tutor
   never has to open the attendance list unless fixing an exception.
5. A scan made later on the session's own date flips an auto-Absent
   back to Present. Manual tutor edits are never overwritten.
"""
import io
import base64
import re
from datetime import timedelta

from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.core import signing
from django.core.cache import cache
from django.db.models import Count
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils import timezone
from django.utils.crypto import get_random_string
from django.views.decorators.http import require_POST

from .models import Attendance, CheckIn, Class, Classroom

REMEMBER_COOKIE = 'qr_checkin_student'
REMEMBER_SALT = 'core.checkin.remember'
REMEMBER_MAX_AGE = 60 * 60 * 24 * 90  # 90 days
MAX_FAILED_ATTEMPTS = 10
FAILED_WINDOW_SECONDS = 60 * 10


# ─── Helpers ──────────────────────────────────────────────────────────────────

def _digits(value):
    return re.sub(r'\D', '', value or '')


def _name_tokens(name):
    return [t for t in re.split(r'[^a-z]+', (name or '').lower()) if t]


def find_student(classroom, surname, phone_digits):
    """Match surname + phone digits against this classroom's roster only."""
    surname = (surname or '').strip().lower()
    phone_digits = _digits(phone_digits)
    if not surname or len(phone_digits) < 4:
        return None
    matches = []
    roster = classroom.students.filter(active=True, completed=False)
    for student in roster:
        if surname not in _name_tokens(student.name):
            continue
        if _digits(student.phone).endswith(phone_digits):
            matches.append(student)
    # Exactly one match or nothing: never guess between two students.
    return matches[0] if len(matches) == 1 else None


def pending_checkin_days(classroom):
    """Unclaimed check-in dates for a classroom, oldest first."""
    rows = (
        CheckIn.objects.filter(classroom=classroom, status='pending')
        .values('date')
        .annotate(count=Count('id'))
        .order_by('date')
    )
    return list(rows)


def session_create_warnings(classroom, session_date):
    """
    Reasons to pause before auto-submitting attendance for a new session:
    a duplicate session for the date, or no check-ins for the date while
    unclaimed check-ins exist on nearby dates (likely wrong date typed).
    """
    warnings = []
    if Class.objects.filter(classroom=classroom, date=session_date).exists():
        warnings.append(
            f"A session for {session_date:%a %d %b %Y} already exists in this "
            "classroom. Creating another one will mark everyone Absent in it, "
            "because the check-ins were already claimed by the first session."
        )
    matched = CheckIn.objects.filter(
        classroom=classroom, date=session_date, status='pending'
    ).count()
    if matched == 0:
        nearby = [
            row for row in pending_checkin_days(classroom)
            if abs((row['date'] - session_date).days) <= 14
        ]
        if nearby:
            days = ', '.join(
                f"{row['date']:%a %d %b} ({row['count']} check-ins)"
                for row in nearby
            )
            warnings.append(
                f"No check-ins match {session_date:%a %d %b %Y}, so everyone "
                f"would be marked Absent. Unclaimed check-ins nearby: {days}. "
                "Did you mean one of those dates?"
            )
    return warnings


def auto_submit_attendance(session):
    """
    Claim pending check-ins for the session's classroom + date and write
    Attendance rows: scanned = Present, rest of roster = Absent.
    Manual tutor records are left untouched. Returns a summary dict.
    """
    classroom = session.classroom
    if classroom is None:
        return {'present': 0, 'absent': 0, 'matched': 0}

    checkins = list(
        CheckIn.objects.filter(
            classroom=classroom, date=session.date, status='pending'
        ).select_related('student')
    )
    checkin_by_student = {c.student_id: c for c in checkins}

    # Roster plus anyone who checked in but has since been removed.
    student_ids = set(classroom.students.values_list('id', flat=True))
    student_ids |= set(checkin_by_student)

    existing = {
        a.student_id: a
        for a in Attendance.objects.filter(class_instance=session)
    }

    present = absent = 0
    for student_id in student_ids:
        checkin = checkin_by_student.get(student_id)
        status = 'Present' if checkin else 'Absent'
        record = existing.get(student_id)
        if record and record.source == 'manual':
            # Tutor already decided this one by hand; never overwrite.
            if record.attendance_status == 'Present':
                present += 1
            else:
                absent += 1
            continue
        Attendance.objects.update_or_create(
            student_id=student_id,
            class_instance=session,
            defaults={
                'date': session.date,
                'attendance_status': status,
                'source': 'qr' if checkin else 'auto',
                'checked_in_at': checkin.checked_at if checkin else None,
            },
        )
        if checkin:
            present += 1
        else:
            absent += 1

    now = timezone.now()
    CheckIn.objects.filter(id__in=[c.id for c in checkins]).update(
        status='claimed', session=session, claimed_at=now
    )
    return {'present': present, 'absent': absent, 'matched': len(checkins)}


def record_checkin(student, classroom):
    """
    Create today's check-in. If a session for today already exists and
    attendance was auto-submitted, flip this student to Present (unless
    the tutor manually marked them). Returns (checkin, created).
    """
    today = timezone.localdate()
    checkin, created = CheckIn.objects.get_or_create(
        student=student, classroom=classroom, date=today
    )
    if checkin.status == 'pending':
        session = (
            Class.objects.filter(classroom=classroom, date=today)
            .order_by('-created_at')
            .first()
        )
        if session:
            record = Attendance.objects.filter(
                class_instance=session, student=student
            ).first()
            if record is None or record.source != 'manual':
                Attendance.objects.update_or_create(
                    student=student,
                    class_instance=session,
                    defaults={
                        'date': today,
                        'attendance_status': 'Present',
                        'source': 'qr',
                        'checked_in_at': checkin.checked_at,
                    },
                )
                checkin.status = 'claimed'
                checkin.session = session
                checkin.claimed_at = timezone.now()
                checkin.save(update_fields=['status', 'session', 'claimed_at'])
    return checkin, created


def _remembered_student(request, classroom):
    raw = request.COOKIES.get(REMEMBER_COOKIE)
    if not raw:
        return None
    try:
        data = signing.loads(raw, salt=REMEMBER_SALT, max_age=REMEMBER_MAX_AGE)
    except signing.BadSignature:
        return None
    if data.get('classroom_id') != classroom.id:
        return None
    return classroom.students.filter(
        id=data.get('student_id'), active=True, completed=False
    ).first()


def _set_remember_cookie(response, student, classroom):
    value = signing.dumps(
        {'student_id': student.id, 'classroom_id': classroom.id},
        salt=REMEMBER_SALT,
    )
    response.set_cookie(
        REMEMBER_COOKIE, value,
        max_age=REMEMBER_MAX_AGE, httponly=True, samesite='Lax',
    )
    return response


# ─── Public check-in page (students, no login) ───────────────────────────────

def public_checkin(request, join_code):
    classroom = get_object_or_404(
        Classroom.objects.select_related('course', 'tutor'),
        join_code=join_code.upper(),
    )
    context = {'classroom': classroom, 'error': '', 'success': None}

    if classroom.status == 'completed':
        context['error'] = 'This classroom has been completed.'
        return render(request, 'core/checkin.html', context)

    remembered = _remembered_student(request, classroom)
    context['remembered'] = remembered

    if request.method == 'POST':
        action = request.POST.get('action', 'identify')

        if action == 'forget':
            response = redirect('public_checkin', join_code=classroom.join_code)
            response.delete_cookie(REMEMBER_COOKIE)
            return response

        student = None
        if action == 'confirm_remembered' and remembered:
            student = remembered
        else:
            ip = request.META.get('REMOTE_ADDR', 'unknown')
            fail_key = f'checkin-fail-{ip}-{classroom.join_code}'
            if cache.get(fail_key, 0) >= MAX_FAILED_ATTEMPTS:
                context['error'] = (
                    'Too many failed attempts. Please see your tutor '
                    'to be marked present.'
                )
                return render(request, 'core/checkin.html', context)
            student = find_student(
                classroom,
                request.POST.get('surname', ''),
                request.POST.get('phone', ''),
            )
            if student is None:
                cache.set(
                    fail_key, cache.get(fail_key, 0) + 1,
                    FAILED_WINDOW_SECONDS,
                )
                context['error'] = (
                    "We couldn't match you to this classroom. Check your "
                    'surname and phone digits, or see your tutor.'
                )
                return render(request, 'core/checkin.html', context)

        checkin, created = record_checkin(student, classroom)
        context['success'] = {
            'student': student,
            'checkin': checkin,
            'already': not created,
        }
        context['remembered'] = student
        response = render(request, 'core/checkin.html', context)
        return _set_remember_cookie(response, student, classroom)

    return render(request, 'core/checkin.html', context)


# ─── Tutor: printable QR + rotate code ───────────────────────────────────────

def _classroom_for_user(request, pk):
    if request.user.is_staff or request.user.is_superuser:
        return get_object_or_404(Classroom, pk=pk)
    tutor = getattr(request.user, 'tutor', None)
    if tutor is None:
        return None
    return get_object_or_404(Classroom, pk=pk, tutor=tutor)


@login_required
def tutor_classroom_qr(request, pk):
    classroom = _classroom_for_user(request, pk)
    if classroom is None:
        return redirect('login')
    checkin_url = request.build_absolute_uri(
        reverse('public_checkin', kwargs={'join_code': classroom.join_code})
    )
    import segno  # local import so the app still runs before pip install

    buffer = io.BytesIO()
    segno.make(checkin_url, error='m').save(
        buffer, kind='png', scale=10, border=4
    )
    qr_png = base64.b64encode(buffer.getvalue()).decode('ascii')
    return render(request, 'core/classroom_qr.html', {
        'classroom': classroom,
        'checkin_url': checkin_url,
        'qr_png': qr_png,
    })


@login_required
@require_POST
def tutor_classroom_rotate_code(request, pk):
    classroom = _classroom_for_user(request, pk)
    if classroom is None:
        return redirect('login')
    while True:
        code = get_random_string(8).upper()
        if not Classroom.objects.filter(join_code=code).exists():
            break
    classroom.join_code = code
    classroom.save(update_fields=['join_code'])
    messages.success(
        request,
        'Join code rotated. Old printed QR codes no longer work — '
        'print the new one.',
    )
    return redirect('tutor_classroom_qr', pk=classroom.pk)