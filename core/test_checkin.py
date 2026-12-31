from datetime import date, timedelta

from django.contrib.auth.models import User
from django.test import TestCase
from django.urls import reverse
from django.utils import timezone

from .checkin import auto_submit_attendance, record_checkin
from .models import Attendance, CheckIn, Class, Classroom, Course, Student, Tutor


class CheckinFlowTests(TestCase):
    def setUp(self):
        self.course = Course.objects.create(name='Python', code='PY101')
        tutor_user = User.objects.create_user('tutor1', password='pw')
        self.tutor = Tutor.objects.create(user=tutor_user)
        self.classroom = Classroom.objects.create(
            name='Python A', course=self.course, tutor=self.tutor,
            start_date=date.today() - timedelta(days=30),
        )
        self.ada = Student.objects.create(
            name='Ada Lovelace', phone='08031234567', active=True)
        self.bola = Student.objects.create(
            name='Bola Ahmed', phone='08059876543', active=True)
        self.classroom.students.add(self.ada, self.bola)
        self.checkin_url = reverse(
            'public_checkin', kwargs={'join_code': self.classroom.join_code})

    def scan(self, surname='Lovelace', phone='4567'):
        return self.client.post(
            self.checkin_url, {'surname': surname, 'phone': phone})

    def make_session(self, session_date):
        return Class.objects.create(
            course=self.course, tutor=self.tutor,
            classroom=self.classroom, date=session_date,
        )

    def test_scan_creates_pending_checkin(self):
        response = self.scan()
        self.assertContains(response, 'Ada Lovelace')
        checkin = CheckIn.objects.get()
        self.assertEqual(checkin.student, self.ada)
        self.assertEqual(checkin.status, 'pending')
        self.assertEqual(checkin.date, timezone.localdate())
        self.assertEqual(Attendance.objects.count(), 0)

    def test_wrong_digits_create_nothing(self):
        response = self.scan(phone='9999')
        self.assertContains(response, 'match you to this classroom')
        self.assertEqual(CheckIn.objects.count(), 0)

    def test_student_not_in_classroom_cannot_check_in(self):
        Student.objects.create(name='Chidi Okafor', phone='08030001111')
        response = self.scan(surname='Okafor', phone='1111')
        self.assertContains(response, 'match you to this classroom')
        self.assertEqual(CheckIn.objects.count(), 0)

    def test_double_scan_is_idempotent_and_remembered(self):
        self.scan()
        response = self.client.post(
            self.checkin_url, {'action': 'confirm_remembered'})
        self.assertContains(response, 'Already checked in')
        self.assertEqual(CheckIn.objects.count(), 1)

    def test_auto_submit_claims_checkins_and_marks_rest_absent(self):
        self.scan()
        session = self.make_session(timezone.localdate())
        summary = auto_submit_attendance(session)
        self.assertEqual(summary, {'present': 1, 'absent': 1, 'matched': 1})
        ada = Attendance.objects.get(student=self.ada)
        bola = Attendance.objects.get(student=self.bola)
        self.assertEqual((ada.attendance_status, ada.source), ('Present', 'qr'))
        self.assertEqual((bola.attendance_status, bola.source), ('Absent', 'auto'))
        self.assertEqual(CheckIn.objects.get().status, 'claimed')

    def test_backdated_session_claims_old_checkins(self):
        monday = timezone.localdate() - timedelta(days=4)
        CheckIn.objects.create(
            student=self.ada, classroom=self.classroom, date=monday)
        session = self.make_session(monday)  # tutor posts it on Friday
        summary = auto_submit_attendance(session)
        self.assertEqual(summary['present'], 1)
        self.assertEqual(
            Attendance.objects.get(student=self.ada).attendance_status,
            'Present')

    def test_late_scan_same_day_flips_auto_absent(self):
        session = self.make_session(timezone.localdate())
        auto_submit_attendance(session)
        self.assertEqual(
            Attendance.objects.get(student=self.ada).attendance_status,
            'Absent')
        self.scan()
        record = Attendance.objects.get(student=self.ada)
        self.assertEqual((record.attendance_status, record.source),
                         ('Present', 'qr'))

    def test_manual_edit_is_never_overwritten(self):
        session = self.make_session(timezone.localdate())
        Attendance.objects.create(
            student=self.ada, class_instance=session,
            date=session.date, attendance_status='Absent', source='manual')
        self.scan()
        self.assertEqual(
            Attendance.objects.get(student=self.ada).attendance_status,
            'Absent')

    def test_session_create_auto_submits_and_warns_on_wrong_date(self):
        self.client.force_login(self.tutor.user)
        self.scan()
        create_url = reverse(
            'tutor_classroom_session_create', kwargs={'pk': self.classroom.pk})
        today = timezone.localdate()

        # Wrong date: warned, nothing created.
        response = self.client.post(create_url, {
            'date': (today + timedelta(days=1)).isoformat(),
            'manual_topic': 'Loops',
        })
        self.assertContains(response, 'No check-ins match')
        self.assertEqual(Class.objects.count(), 0)

        # Correct date: session + attendance submitted in one go.
        response = self.client.post(create_url, {
            'date': today.isoformat(), 'manual_topic': 'Loops',
        })
        self.assertEqual(Class.objects.count(), 1)
        self.assertEqual(Attendance.objects.filter(
            attendance_status='Present').count(), 1)

    def test_qr_page_requires_owning_tutor(self):
        qr_url = reverse(
            'tutor_classroom_qr', kwargs={'pk': self.classroom.pk})
        self.assertEqual(self.client.get(qr_url).status_code, 302)
        self.client.force_login(self.tutor.user)
        response = self.client.get(qr_url)
        self.assertContains(response, self.classroom.join_code)
        self.assertContains(response, '<svg')