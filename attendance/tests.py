import csv
import io
from datetime import timedelta

from django.core import mail
from django.core.management import call_command
from django.test import TestCase
from django.urls import reverse
from django.utils import timezone

from . import stats
from .models import (
    Attendance, Course, User,
    ClassSession, AttendanceCorrectionBatch, AttendanceCorrectionRequest,
    AttendanceAuditLog, StudentNotification, AttendanceCorrectionWindowExtension
)
from .notifications import create_token, process_pending_notifications

PASSWORD = 'RegisterBook#2026'


class AuthTests(TestCase):
    """Stage 3: login, registration and the role gates."""

    @classmethod
    def setUpTestData(cls):
        cls.student = User.objects.create_user(
            username='23CS045', password=PASSWORD,
            role=User.Role.STUDENT, roll_number='23CS045',
        )
        cls.faculty = User.objects.create_user(
            username='EMP1023', password=PASSWORD,
            role=User.Role.FACULTY, employee_id='EMP1023',
        )

    # --- login -------------------------------------------------------------

    def test_valid_student_login_redirects_to_portal(self):
        response = self.client.post(
            reverse('login'), {'username': '23CS045', 'password': PASSWORD}
        )
        self.assertRedirects(response, reverse('student_home'))

    def test_valid_faculty_login_redirects_to_dashboard(self):
        response = self.client.post(
            reverse('login'), {'username': 'EMP1023', 'password': PASSWORD}
        )
        self.assertRedirects(response, reverse('faculty_dashboard'))

    def test_invalid_login_shows_error_and_stays_anonymous(self):
        response = self.client.post(
            reverse('login'), {'username': '23CS045', 'password': 'wrong-password'}
        )
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'Please enter a correct')
        self.assertFalse(response.wsgi_request.user.is_authenticated)

    def test_login_honours_next_parameter(self):
        response = self.client.post(
            reverse('login'),
            {'username': '23CS045', 'password': PASSWORD, 'next': reverse('student_home')},
        )
        self.assertRedirects(response, reverse('student_home'))

    # --- registration ------------------------------------------------------

    def _register(self, **overrides):
        data = {
            'roll_number': '24CS001',
            'email': 'new.student@college.edu',
            'password1': PASSWORD,
            'password2': PASSWORD,
        }
        data.update(overrides)
        return self.client.post(reverse('register'), data)

    def test_registration_creates_student_who_can_log_in(self):
        response = self._register()
        self.assertRedirects(response, reverse('login'))

        user = User.objects.get(roll_number='24CS001')
        self.assertEqual(user.username, '24CS001')  # roll number doubles as College ID
        self.assertEqual(user.role, User.Role.STUDENT)
        self.assertFalse(user.is_staff)
        self.assertFalse(user.is_superuser)
        self.assertNotEqual(user.password, PASSWORD)  # hashed, not stored raw
        self.assertTrue(self.client.login(username='24CS001', password=PASSWORD))

    def test_registration_rejects_duplicate_username(self):
        # An account already holds this College ID, with no roll number of its own.
        User.objects.create_user(username='24CS002', password=PASSWORD, role=User.Role.FACULTY)
        response = self._register(roll_number='24CS002')
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'College ID already exists')
        self.assertFalse(User.objects.filter(roll_number='24CS002').exists())

    def test_registration_rejects_duplicate_roll_number(self):
        response = self._register(roll_number='23CS045')  # taken by self.student
        self.assertEqual(response.status_code, 200)
        self.assertIn('roll_number', response.context['form'].errors)
        self.assertEqual(User.objects.filter(roll_number='23CS045').count(), 1)

    def test_registration_rejects_password_mismatch(self):
        response = self._register(password2=PASSWORD + 'x')
        self.assertEqual(response.status_code, 200)
        self.assertIn('password2', response.context['form'].errors)
        self.assertFalse(User.objects.filter(roll_number='24CS001').exists())

    def test_registration_requires_roll_number_and_email(self):
        response = self._register(roll_number='', email='')
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.context['form'].errors.keys(), {'roll_number', 'email'})
        self.assertEqual(User.objects.count(), 2)

    def test_registration_cannot_create_faculty_or_admin(self):
        """Posting a role is ignored: the server always creates a student."""
        self._register(role='faculty', is_staff='on', is_superuser='on', employee_id='EMP9')
        user = User.objects.get(roll_number='24CS001')
        self.assertEqual(user.role, User.Role.STUDENT)
        self.assertFalse(user.is_staff)
        self.assertFalse(user.is_superuser)
        self.assertIsNone(user.employee_id)

    # --- logout ------------------------------------------------------------

    def test_logout_ends_the_session(self):
        self.client.force_login(self.student)
        response = self.client.post(reverse('logout'))
        self.assertRedirects(response, reverse('login'))
        self.assertRedirects(
            self.client.get(reverse('student_home')),
            '{}?next={}'.format(reverse('login'), reverse('student_home')),
        )

    # --- access control ----------------------------------------------------

    def test_protected_routes_redirect_anonymous_users_to_login(self):
        for name in ('student_home', 'faculty_dashboard'):
            with self.subTest(route=name):
                url = reverse(name)
                self.assertRedirects(
                    self.client.get(url), '{}?next={}'.format(reverse('login'), url)
                )

    def test_student_cannot_reach_faculty_dashboard(self):
        self.client.force_login(self.student)
        self.assertEqual(self.client.get(reverse('faculty_dashboard')).status_code, 403)

    def test_faculty_cannot_reach_student_portal(self):
        self.client.force_login(self.faculty)
        self.assertEqual(self.client.get(reverse('student_home')).status_code, 403)

    def test_each_role_reaches_its_own_page(self):
        self.client.force_login(self.student)
        self.assertEqual(self.client.get(reverse('student_home')).status_code, 200)
        self.client.force_login(self.faculty)
        self.assertEqual(self.client.get(reverse('faculty_dashboard')).status_code, 200)

    def test_admin_login_goes_to_django_admin(self):
        admin = User.objects.create_superuser(
            username='dean', password=PASSWORD, role=User.Role.ADMIN
        )
        response = self.client.post(
            reverse('login'), {'username': admin.username, 'password': PASSWORD}
        )
        self.assertRedirects(response, reverse('admin:index'))


class CollegeData(TestCase):
    """Two faculty, three students and two courses, shared by the Stage 4 tests."""

    @classmethod
    def setUpTestData(cls):
        cls.today = timezone.localdate()
        cls.faculty = User.objects.create_user(
            username='EMP1', password=PASSWORD, first_name='Sunita', last_name='Kulkarni',
            role=User.Role.FACULTY, employee_id='EMP1',
        )
        cls.other_faculty = User.objects.create_user(
            username='EMP2', password=PASSWORD, role=User.Role.FACULTY, employee_id='EMP2',
        )
        cls.alice, cls.bob, cls.cara = (
            User.objects.create_user(
                username=roll, password=PASSWORD, first_name=name,
                role=User.Role.STUDENT, roll_number=roll,
            )
            for roll, name in (('23CS001', 'Alice'), ('23CS002', 'Bob'), ('23CS003', 'Cara'))
        )
        cls.course = Course.objects.create(code='CS301', name='Database Systems',
                                           faculty=cls.faculty)
        cls.course.students.add(cls.alice, cls.bob)
        cls.other_course = Course.objects.create(code='CS110', name='Intro to Programming',
                                                 faculty=cls.other_faculty)
        cls.other_course.students.add(cls.cara)

    def mark(self, student, status, day_offset=0, course=None, by=None):
        return Attendance.objects.create(
            student=student, course=course or self.course, date=self.today - timedelta(days=day_offset),
            status=status, marked_by=by or self.faculty,
        )

    def register_url(self, course=None, day=None):
        url = reverse('attendance_register')
        if course is None and day is None:
            return url
        return '{}?course={}&date={}'.format(url, (course or self.course).pk,
                                             (day or self.today).isoformat())


class StatsTests(CollegeData):
    """The shared arithmetic every page depends on."""

    def test_percentage_counts_late_as_attended(self):
        self.mark(self.alice, Attendance.Status.PRESENT, 2)
        self.mark(self.alice, Attendance.Status.LATE, 1)
        self.mark(self.alice, Attendance.Status.ABSENT, 0)
        row = stats.totals(self.alice.attendance_records)
        self.assertEqual((row['attended'], row['held']), (2, 3))
        self.assertEqual(row['percent'], 66.7)

    def test_no_records_gives_no_percentage_rather_than_zero(self):
        row = stats.totals(self.alice.attendance_records)
        self.assertIsNone(row['percent'])
        self.assertEqual(row['held'], 0)
        self.assertFalse(row['low'])

    def test_stamp_follows_the_percentage(self):
        self.assertEqual(stats.stamp(90), 'stamp-present')
        self.assertEqual(stats.stamp(80), 'stamp-late')
        self.assertEqual(stats.stamp(74.9), 'stamp-absent')

    def test_by_course_lists_every_enrolment_even_without_records(self):
        self.mark(self.alice, Attendance.Status.PRESENT)
        rows = stats.by_course(self.alice)
        self.assertEqual([r['course'].code for r in rows], ['CS301'])
        self.assertEqual(rows[0]['percent'], 100.0)

        self.course.students.add(self.cara)
        cara = stats.by_course(self.cara)  # two enrolments, no records in either
        self.assertEqual([r['course'].code for r in cara], ['CS110', 'CS301'])
        self.assertEqual([r['held'] for r in cara], [0, 0])
        self.assertEqual([r['percent'] for r in cara], [None, None])

    def test_by_student_lists_the_whole_roster(self):
        self.mark(self.alice, Attendance.Status.ABSENT)
        rows = stats.by_student(self.course)
        self.assertEqual([r['student'].roll_number for r in rows], ['23CS001', '23CS002'])
        self.assertEqual(rows[0]['percent'], 0.0)
        self.assertIsNone(rows[1]['percent'])

    def test_shortfalls_are_ordered_worst_first(self):
        for offset in range(4):
            self.mark(self.alice, Attendance.Status.ABSENT, offset)  # 0%
            self.mark(self.bob, Attendance.Status.ABSENT if offset < 2
                      else Attendance.Status.PRESENT, offset)        # 50%
        short = stats.shortfalls(stats.by_student(self.course))
        self.assertEqual([r['student'].roll_number for r in short], ['23CS001', '23CS002'])
        self.assertEqual([r['percent'] for r in short], [0.0, 50.0])

    def test_exactly_at_the_threshold_is_not_a_shortfall(self):
        for offset in range(4):  # three present, one absent = exactly 75%
            self.mark(self.alice, Attendance.Status.ABSENT if offset == 3
                      else Attendance.Status.PRESENT, offset)
        rows = [r for r in stats.by_student(self.course) if r['student'] == self.alice]
        self.assertEqual(rows[0]['percent'], 75.0)
        self.assertFalse(rows[0]['low'])
        self.assertEqual(stats.shortfalls(rows), [])


class RegisterTests(CollegeData):
    """Marking the roll call: the register page and what it writes to the database."""

    def setUp(self):
        self.client.force_login(self.faculty)

    def marks(self, alice='P', bob='P', day=None, course=None):
        data = {'course': (course or self.course).pk,
                'date': (day or self.today).isoformat()}
        if alice:
            data['s{}'.format(self.alice.pk)] = alice
        if bob:
            data['s{}'.format(self.bob.pk)] = bob
        return data

    def test_page_shows_only_the_roster_of_a_course_this_faculty_teaches(self):
        response = self.client.get(reverse('attendance_register'))
        self.assertEqual(response.status_code, 200)
        self.assertEqual([c.code for c in response.context['courses']], ['CS301'])
        self.assertEqual([r['student'] for r in response.context['rows']],
                         [self.alice, self.bob])
        self.assertContains(response, 'name="s{}"'.format(self.alice.pk))
        self.assertNotContains(response, 'name="s{}"'.format(self.cara.pk))

    def test_saving_writes_one_row_per_student_credited_to_the_signed_in_faculty(self):
        response = self.client.post(reverse('attendance_register'),
                                    self.marks(alice='P', bob='A'))
        self.assertRedirects(response, self.register_url(self.course, self.today))
        rows = Attendance.objects.filter(course=self.course, date=self.today)
        self.assertEqual(rows.count(), 2)
        self.assertEqual(rows.get(student=self.alice).status, Attendance.Status.PRESENT)
        self.assertEqual(rows.get(student=self.bob).status, Attendance.Status.ABSENT)
        self.assertEqual({r.marked_by for r in rows}, {self.faculty})

    def test_saving_twice_updates_the_same_rows_instead_of_duplicating(self):
        self.client.post(reverse('attendance_register'), self.marks(alice='P', bob='P'))
        self.client.post(reverse('attendance_register'), self.marks(alice='A', bob='L'))
        rows = Attendance.objects.filter(course=self.course, date=self.today)
        self.assertEqual(rows.count(), 2)  # the unique constraint holds
        self.assertEqual(rows.get(student=self.alice).status, Attendance.Status.ABSENT)
        self.assertEqual(rows.get(student=self.bob).status, Attendance.Status.LATE)

    def test_previous_marks_come_back_selected(self):
        self.client.post(reverse('attendance_register'), self.marks(alice='L', bob='A'))
        response = self.client.get(self.register_url())
        self.assertContains(response, 'id="s{}l" value="L" checked'.format(self.alice.pk))
        self.assertContains(response, 'id="s{}a" value="A" checked'.format(self.bob.pk))
        self.assertContains(response, 'saving again updates it')

    def test_students_left_blank_are_reported_and_left_alone(self):
        response = self.client.post(reverse('attendance_register'),
                                    self.marks(alice='P', bob=None), follow=True)
        self.assertEqual(Attendance.objects.filter(date=self.today).count(), 1)
        self.assertContains(response, 'Left unmarked: 23CS002')

    def test_an_invalid_status_is_ignored_rather_than_stored(self):
        data = self.marks(alice='P', bob=None)
        data['s{}'.format(self.bob.pk)] = 'X'  # not one of P / L / A
        self.client.post(reverse('attendance_register'), data)
        self.assertFalse(Attendance.objects.filter(student=self.bob).exists())

    def test_a_future_date_is_refused_and_nothing_is_written(self):
        future = self.today + timedelta(days=1)
        response = self.client.post(reverse('attendance_register'),
                                    self.marks(day=future), follow=True)
        self.assertContains(response, 'cannot be saved for a future date')
        self.assertFalse(Attendance.objects.exists())
        self.assertFalse(ClassSession.objects.exists())

    def test_get_register_and_future_add_session_do_not_create_phantom_sessions(self):
        future = self.today + timedelta(days=2)
        self.client.get(self.register_url(self.course, self.today))
        self.client.get(self.register_url(self.course, future))
        self.assertFalse(ClassSession.objects.exists())

        resp = self.client.post(reverse('attendance_register'), {
            'action': 'add_session',
            'course': self.course.pk,
            'date': future.isoformat(),
            'new_session_identifier': 'Future Lab',
        }, follow=True)
        self.assertContains(resp, 'cannot be added for a future date')
        self.assertFalse(ClassSession.objects.exists())

    def test_updating_existing_attendance_in_register_creates_audit_log(self):
        self.client.post(reverse('attendance_register'), self.marks(alice='P', bob='P'))
        self.assertEqual(AttendanceAuditLog.objects.count(), 0)

        self.client.post(reverse('attendance_register'), self.marks(alice='A', bob='P'))
        logs = AttendanceAuditLog.objects.all()
        self.assertEqual(logs.count(), 1)
        log = logs.first()
        self.assertEqual(log.student, self.alice)
        self.assertEqual(log.previous_status, Attendance.Status.PRESENT)
        self.assertEqual(log.new_status, Attendance.Status.ABSENT)
        self.assertEqual(log.changed_by, self.faculty)
        self.assertEqual(log.access_method, 'session')

    def test_an_unreadable_date_falls_back_to_today_with_a_message(self):
        response = self.client.get('{}?date=13/13/2026'.format(reverse('attendance_register')))
        self.assertEqual(response.context['day'], self.today)
        self.assertContains(response, 'could not be read')

    def test_another_faculty_course_is_not_reachable(self):
        self.assertEqual(self.client.get(self.register_url(self.other_course)).status_code, 404)
        response = self.client.post(reverse('attendance_register'),
                                    {'course': self.other_course.pk,
                                     'date': self.today.isoformat(),
                                     's{}'.format(self.cara.pk): 'A'})
        self.assertEqual(response.status_code, 404)
        self.assertFalse(Attendance.objects.exists())

    def test_a_course_with_nobody_enrolled_says_so(self):
        self.course.students.clear()
        response = self.client.get(reverse('attendance_register'))
        self.assertContains(response, 'No students are enrolled in CS301 yet')
        self.assertNotContains(response, 'Save register')  # nothing to save

    def test_the_toolbar_summary_counts_the_saved_marks(self):
        self.client.post(reverse('attendance_register'), self.marks(alice='P', bob='L'))
        response = self.client.get(self.register_url())
        self.assertContains(response, '1 Present · 1 Late · 0 Absent — of 2')

    def test_students_cannot_open_or_post_to_the_register(self):
        self.client.force_login(self.alice)
        self.assertEqual(self.client.get(reverse('attendance_register')).status_code, 403)
        self.assertEqual(self.client.post(reverse('attendance_register'),
                                          self.marks()).status_code, 403)
        self.assertFalse(Attendance.objects.exists())


class StudentPortalTests(CollegeData):
    """What a student sees at /me/, and that it is only ever their own data."""

    def test_percentage_and_counts_come_from_the_records(self):
        self.mark(self.alice, Attendance.Status.PRESENT, 2)
        self.mark(self.alice, Attendance.Status.LATE, 1)
        self.mark(self.alice, Attendance.Status.ABSENT, 0)
        self.client.force_login(self.alice)
        response = self.client.get(reverse('student_home'))

        overall = response.context['overall']
        self.assertEqual((overall['present'], overall['late'], overall['absent']), (1, 1, 1))
        self.assertEqual(overall['percent'], 66.7)
        self.assertContains(response, '66.7%')
        self.assertContains(response, 'below the 75% requirement')

    def test_enrolled_course_with_no_records_is_listed_as_such(self):
        self.client.force_login(self.bob)
        response = self.client.get(reverse('student_home'))
        self.assertEqual([r['course'].code for r in response.context['courses']], ['CS301'])
        self.assertContains(response, 'No classes recorded')
        self.assertContains(response, 'No register has been')

    def test_a_student_with_no_enrolment_gets_a_plain_explanation(self):
        loner = User.objects.create_user(username='23CS009', password=PASSWORD,
                                         role=User.Role.STUDENT, roll_number='23CS009')
        self.client.force_login(loner)
        response = self.client.get(reverse('student_home'))
        self.assertEqual(response.context['courses'], [])
        self.assertContains(response, 'not enrolled in any course yet')
        self.assertNotContains(response, '%</span>')

    def test_the_portal_never_shows_another_students_records(self):
        self.mark(self.alice, Attendance.Status.PRESENT)
        self.mark(self.cara, Attendance.Status.ABSENT, course=self.other_course,
                  by=self.other_faculty)
        self.client.force_login(self.alice)
        response = self.client.get(reverse('student_home'))
        self.assertEqual([r.student for r in response.context['history']], [self.alice])
        self.assertNotContains(response, 'CS110')

    def test_marking_changes_the_students_percentage(self):
        self.client.force_login(self.faculty)
        post = {'course': self.course.pk, 'date': self.today.isoformat(),
                's{}'.format(self.alice.pk): 'P', 's{}'.format(self.bob.pk): 'P'}
        self.client.post(reverse('attendance_register'), post)

        self.client.force_login(self.alice)
        self.assertEqual(self.client.get(reverse('student_home')).context['overall']['percent'],
                         100.0)

        self.client.force_login(self.faculty)
        post['date'] = (self.today - timedelta(days=1)).isoformat()
        post['s{}'.format(self.alice.pk)] = 'A'
        self.client.post(reverse('attendance_register'), post)

        self.client.force_login(self.alice)
        self.assertEqual(self.client.get(reverse('student_home')).context['overall']['percent'],
                         50.0)


class ReportTests(CollegeData):
    """The reports page and its CSV export."""

    def setUp(self):
        self.client.force_login(self.faculty)
        # Four class days: Alice 1/4, Bob 4/4.
        for offset in range(4):
            self.mark(self.alice, Attendance.Status.PRESENT if offset == 0
                      else Attendance.Status.ABSENT, offset)
            self.mark(self.bob, Attendance.Status.PRESENT, offset)

    def test_summary_figures_are_calculated_from_the_records(self):
        response = self.client.get(reverse('reports'))
        self.assertEqual(response.context['classes_held'], 4)
        self.assertEqual(response.context['overall']['percent'], 62.5)
        self.assertEqual([r['student'] for r in response.context['perfect']], [self.bob])
        self.assertEqual([r['student'] for r in response.context['shortfalls']], [self.alice])
        self.assertContains(response, '62.5%')
        self.assertContains(response, 'Roll 23CS001')

    def test_the_heatmap_covers_28_days_and_marks_the_days_with_a_class(self):
        response = self.client.get(reverse('reports'))
        cells = response.context['heatmap']
        self.assertEqual(len(cells), 28)
        self.assertEqual(cells[-1]['date'], self.today)
        # Today both attended (100%); the three days before, only Bob did (50%).
        self.assertEqual([c['level'] for c in cells[-4:]], [1, 1, 1, 4])
        self.assertEqual(cells[0]['level'], 0)  # no class that day
        self.assertContains(response, 'class="cell" data-lvl="4"')

    def test_a_course_without_records_reports_nothing_rather_than_zero(self):
        Attendance.objects.all().delete()
        response = self.client.get(reverse('reports'))
        self.assertIsNone(response.context['overall']['percent'])
        self.assertEqual(response.context['classes_held'], 0)
        self.assertContains(response, 'No Data')
        self.assertContains(response, 'No registers have been saved for this course yet')

    def test_export_downloads_a_csv_of_the_real_figures(self):
        response = self.client.get('{}?course={}'.format(reverse('reports_export'),
                                                         self.course.pk))
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response['Content-Type'], 'text/csv')
        self.assertIn('attachment; filename="CS301-attendance-', response['Content-Disposition'])

        rows = list(csv.reader(io.StringIO(response.content.decode())))
        self.assertEqual(rows[0], ['CS301', 'Database Systems', 'Classes held', '4'])
        self.assertEqual(rows[2], ['Roll number', 'Student', 'Present', 'Late', 'Absent',
                                   'Classes recorded', 'Attendance %'])
        self.assertEqual(rows[3], ['23CS001', 'Alice', '1', '0', '3', '4', '25.0'])
        self.assertEqual(rows[4], ['23CS002', 'Bob', '4', '0', '0', '4', '100.0'])
        self.assertEqual(rows[-2:], [['Class average', '62.5'], ['Below 75%', '1']])

    def test_export_refuses_another_faculty_course(self):
        response = self.client.get('{}?course={}'.format(reverse('reports_export'),
                                                         self.other_course.pk))
        self.assertEqual(response.status_code, 404)

    def test_students_cannot_read_reports_or_the_export(self):
        self.client.force_login(self.alice)
        self.assertEqual(self.client.get(reverse('reports')).status_code, 403)
        self.assertEqual(self.client.get(reverse('reports_export')).status_code, 403)


class DashboardTests(CollegeData):
    """The faculty dashboard, and that its navigation actually goes somewhere."""

    def setUp(self):
        self.client.force_login(self.faculty)

    def test_it_reports_only_this_facultys_courses_and_figures(self):
        self.mark(self.alice, Attendance.Status.PRESENT)
        self.mark(self.bob, Attendance.Status.ABSENT)
        self.mark(self.cara, Attendance.Status.PRESENT, course=self.other_course,
                  by=self.other_faculty)
        response = self.client.get(reverse('faculty_dashboard'))

        self.assertEqual([c.code for c in response.context['courses']], ['CS301'])
        self.assertEqual(response.context['overall']['percent'], 50.0)  # CS110 excluded
        self.assertEqual(response.context['today_totals']['held'], 2)
        self.assertEqual(response.context['at_risk_count'], 1)  # Bob at 0%
        self.assertContains(response, 'Sunita Kulkarni')

    def test_recent_entries_list_saved_registers_newest_first(self):
        for offset in (0, 3):
            self.mark(self.alice, Attendance.Status.PRESENT, offset)
            self.mark(self.bob, Attendance.Status.PRESENT, offset)
        response = self.client.get(reverse('faculty_dashboard'))
        recent = response.context['recent']
        self.assertEqual([r['date'] for r in recent],
                         [self.today, self.today - timedelta(days=3)])
        self.assertEqual(recent[0]['attended'], 2)
        self.assertContains(response, 'Marked by you')
        self.assertContains(response, '2/2')

    def test_an_empty_database_reads_as_empty_rather_than_wrong(self):
        response = self.client.get(reverse('faculty_dashboard'))
        self.assertIsNone(response.context['overall']['percent'])
        self.assertContains(response, 'No registers saved yet')
        self.assertContains(response, 'Still to mark today')
        self.assertContains(response, '1 register still open')

    def test_the_week_chart_has_one_column_per_weekday(self):
        response = self.client.get(reverse('faculty_dashboard'))
        self.assertEqual(len(response.context['week_days']), 7)
        self.assertEqual(response.context['week_days'][0][0],
                         stats.week_start(self.today))
        self.assertContains(response, 'class="bar-label">MON')

    def test_the_navigation_points_at_real_routes(self):
        for page in ('faculty_dashboard', 'attendance_register', 'reports'):
            with self.subTest(page=page):
                response = self.client.get(reverse(page))
                for target in ('faculty_dashboard', 'attendance_register', 'reports'):
                    self.assertContains(response, 'href="{}"'.format(reverse(target)))
                self.assertNotContains(response, 'href="#"')

    def test_a_faculty_with_no_courses_is_told_so(self):
        self.client.force_login(self.other_faculty)
        self.other_course.delete()
        response = self.client.get(reverse('faculty_dashboard'))
        self.assertEqual(response.context['courses'], [])
        self.assertContains(response, 'No courses are assigned to your account yet')

    def test_an_admin_sees_every_course(self):
        admin = User.objects.create_superuser(username='dean', password=PASSWORD,
                                              role=User.Role.ADMIN)
        self.client.force_login(admin)
        response = self.client.get(reverse('attendance_register'))
        self.assertEqual([c.code for c in response.context['courses']], ['CS110', 'CS301'])


class AttendanceCorrectionSystemTests(CollegeData):
    """Part 2 tests: ClassSession management, Correction Requests, Email Notifications,
    Expiring Tokens, Review Panel, Concurrency Protection, and Audit Logging."""

    def setUp(self):
        super().setUp()
        self.faculty.email = 'faculty@college.edu'
        self.faculty.save()
        self.session1 = ClassSession.objects.create(
            course=self.course,
            date=self.today,
            session_identifier='Session 1',
            is_published=True,
        )

    def test_multi_sessions_on_same_date_marking(self):
        # Create a second session on the same date for CS301
        self.client.force_login(self.faculty)
        response = self.client.post(reverse('attendance_register'), {
            'action': 'add_session',
            'course': self.course.pk,
            'date': self.today.isoformat(),
            'new_session_identifier': 'Session 2 (Lab)',
        })
        self.assertEqual(response.status_code, 302)
        sess2 = ClassSession.objects.get(course=self.course, date=self.today, session_identifier='Session 2 (Lab)')

        # Mark Alice P in Session 1
        self.client.post(reverse('attendance_register'), {
            'course': self.course.pk,
            'date': self.today.isoformat(),
            'session': self.session1.pk,
            f's{self.alice.pk}': 'P',
            f's{self.bob.pk}': 'P',
        })

        # Mark Alice A in Session 2
        self.client.post(reverse('attendance_register'), {
            'course': self.course.pk,
            'date': self.today.isoformat(),
            'session': sess2.pk,
            f's{self.alice.pk}': 'A',
            f's{self.bob.pk}': 'L',
        })

        # Check records
        rec1 = Attendance.objects.get(student=self.alice, session=self.session1)
        rec2 = Attendance.objects.get(student=self.alice, session=sess2)
        self.assertEqual(rec1.status, Attendance.Status.PRESENT)
        self.assertEqual(rec2.status, Attendance.Status.ABSENT)

        # Check total attendance count for Alice in CS301
        self.assertEqual(self.alice.attendance_records.filter(course=self.course, date=self.today).count(), 2)

    def test_student_correction_request_submission_and_validation(self):
        # Alice is marked Absent in session1
        Attendance.objects.create(
            student=self.alice,
            course=self.course,
            session=self.session1,
            date=self.today,
            status=Attendance.Status.ABSENT,
            marked_by=self.faculty,
        )

        self.client.force_login(self.alice)

        # Missing reason fails
        resp = self.client.post(reverse('request_correction'), {
            'session_id': self.session1.pk,
            'requested_status': 'P',
            'reason': '',
        }, follow=True)
        self.assertContains(resp, 'A reason explaining the correction request is required.')
        self.assertFalse(AttendanceCorrectionRequest.objects.exists())

        # Invalid status fails
        resp = self.client.post(reverse('request_correction'), {
            'session_id': self.session1.pk,
            'requested_status': 'A',
            'reason': 'Mark me absent',
        }, follow=True)
        self.assertContains(resp, 'Requested status must be Present or Late.')
        self.assertFalse(AttendanceCorrectionRequest.objects.exists())

        # Valid submission succeeds
        resp = self.client.post(reverse('request_correction'), {
            'session_id': self.session1.pk,
            'requested_status': 'P',
            'reason': 'I was in the front row and answered questions.',
        }, follow=True)
        self.assertContains(resp, 'Correction request submitted')
        req = AttendanceCorrectionRequest.objects.get(student=self.alice, session=self.session1)
        self.assertEqual(req.original_status, Attendance.Status.ABSENT)
        self.assertEqual(req.requested_status, Attendance.Status.PRESENT)
        self.assertEqual(req.status, AttendanceCorrectionRequest.Status.PENDING)

    def test_request_older_than_7_days_rejected_even_with_extension(self):
        """Confirm requests older than ATTENDANCE_CORRECTION_WINDOW_DAYS (7) are rejected."""
        old_date = self.today - timedelta(days=10)
        old_session = ClassSession.objects.create(
            course=self.course,
            date=old_date,
            session_identifier='Old Lecture',
            is_published=True,
        )
        Attendance.objects.create(
            student=self.alice,
            course=self.course,
            session=old_session,
            date=old_date,
            status=Attendance.Status.ABSENT,
            marked_by=self.faculty
        )

        self.client.force_login(self.alice)
        resp = self.client.post(reverse('request_correction'), {
            'session_id': old_session.pk,
            'requested_status': 'P',
            'reason': 'Old class attendance missing',
        }, follow=True)
        self.assertContains(resp, 'within 7 calendar days')
        self.assertFalse(AttendanceCorrectionRequest.objects.filter(session=old_session).exists())

        # Admin extension does not bypass the 7-day policy
        admin = User.objects.create_superuser(username='dean2', password=PASSWORD, role=User.Role.ADMIN)
        AttendanceCorrectionWindowExtension.objects.create(
            student=self.alice,
            session=old_session,
            course=self.course,
            extended_until=timezone.now() + timedelta(days=3),
            created_by=admin,
            reason='Medical certificate provided'
        )

        resp = self.client.post(reverse('request_correction'), {
            'session_id': old_session.pk,
            'requested_status': 'P',
            'reason': 'Old class attendance missing with extension',
        }, follow=True)
        self.assertContains(resp, 'within 7 calendar days')
        self.assertFalse(AttendanceCorrectionRequest.objects.filter(session=old_session).exists())

    def test_7_day_correction_policy_boundaries_and_dashboard(self):
        """
        Boundary test for 7-calendar-day policy:
        - Same day (day 0) -> allowed
        - Day 7 -> allowed
        - Day 8 -> rejected
        - Future date -> rejected
        - Dashboard renders buttons only for eligible sessions
        """
        day_7 = self.today - timedelta(days=7)
        day_8 = self.today - timedelta(days=8)
        future_date = self.today + timedelta(days=1)

        day_7_session = ClassSession.objects.create(
            course=self.course,
            date=day_7,
            session_identifier='Day 7 Lecture',
            is_published=True,
        )
        day_8_session = ClassSession.objects.create(
            course=self.course,
            date=day_8,
            session_identifier='Day 8 Lecture',
            is_published=True,
        )
        future_session = ClassSession.objects.create(
            course=self.course,
            date=future_date,
            session_identifier='Future Lecture',
            is_published=True,
        )
        missing_day_7 = ClassSession.objects.create(
            course=self.course,
            date=day_7,
            session_identifier='Day 7 Missing Lab',
            is_published=True,
        )
        missing_day_8 = ClassSession.objects.create(
            course=self.course,
            date=day_8,
            session_identifier='Day 8 Missing Lab',
            is_published=True,
        )

        Attendance.objects.create(
            student=self.alice, course=self.course, session=self.session1,
            date=self.today, status=Attendance.Status.ABSENT, marked_by=self.faculty,
        )
        Attendance.objects.create(
            student=self.alice, course=self.course, session=day_7_session,
            date=day_7, status=Attendance.Status.ABSENT, marked_by=self.faculty,
        )
        Attendance.objects.create(
            student=self.alice, course=self.course, session=day_8_session,
            date=day_8, status=Attendance.Status.ABSENT, marked_by=self.faculty,
        )
        Attendance.objects.create(
            student=self.alice, course=self.course, session=future_session,
            date=future_date, status=Attendance.Status.ABSENT, marked_by=self.faculty,
        )

        self.client.force_login(self.alice)

        # Student dashboard displays 7-day policy and buttons for day 0 & day 7, not day 8 or future
        dash_resp = self.client.get(reverse('student_home'))
        self.assertEqual(dash_resp.status_code, 200)
        self.assertContains(dash_resp, '7 calendar days')
        self.assertContains(dash_resp, f"openCorrectionModal('{self.session1.pk}'")
        self.assertContains(dash_resp, f"openCorrectionModal('{day_7_session.pk}'")
        self.assertContains(dash_resp, f"openCorrectionModal('{missing_day_7.pk}'")
        self.assertNotContains(dash_resp, f"openCorrectionModal('{day_8_session.pk}'")
        self.assertNotContains(dash_resp, f"openCorrectionModal('{missing_day_8.pk}'")
        self.assertNotContains(dash_resp, f"openCorrectionModal('{future_session.pk}'")

        # Day 8 is rejected
        resp_day8 = self.client.post(reverse('request_correction'), {
            'session_id': day_8_session.pk,
            'requested_status': 'P',
            'reason': 'Day 8 correction',
        }, follow=True)
        self.assertContains(resp_day8, 'within 7 calendar days')
        self.assertFalse(AttendanceCorrectionRequest.objects.filter(session=day_8_session).exists())

        # Future class is rejected
        resp_fut = self.client.post(reverse('request_correction'), {
            'session_id': future_session.pk,
            'requested_status': 'P',
            'reason': 'Future correction',
        }, follow=True)
        self.assertContains(resp_fut, 'future class dates')
        self.assertFalse(AttendanceCorrectionRequest.objects.filter(session=future_session).exists())

        # Same day (day 0) is allowed
        resp_today = self.client.post(reverse('request_correction'), {
            'session_id': self.session1.pk,
            'requested_status': 'P',
            'reason': 'Today correction',
        }, follow=True)
        self.assertContains(resp_today, 'Correction request submitted')
        self.assertTrue(AttendanceCorrectionRequest.objects.filter(session=self.session1, student=self.alice).exists())

        # Day 7 is allowed, keeps attendance status separate until approved, and logs/emails on approval
        resp_day7 = self.client.post(reverse('request_correction'), {
            'session_id': day_7_session.pk,
            'requested_status': 'L',
            'reason': 'Arrived late on day 7 class',
        }, follow=True)
        self.assertContains(resp_day7, 'Correction request submitted')
        req7 = AttendanceCorrectionRequest.objects.get(session=day_7_session, student=self.alice)
        self.assertEqual(req7.status, AttendanceCorrectionRequest.Status.PENDING)
        att7 = Attendance.objects.get(session=day_7_session, student=self.alice)
        self.assertEqual(att7.status, Attendance.Status.ABSENT)

        # Faculty approves day 7 request -> updates attendance, creates audit log, sends notification
        self.alice.email = 'alice@college.edu'
        self.alice.save(update_fields=['email'])
        self.client.force_login(self.faculty)
        mail.outbox.clear()
        with self.captureOnCommitCallbacks(execute=True):
            app_resp = self.client.post(reverse('approve_correction_request', args=[req7.pk]), follow=True)
        self.assertContains(app_resp, 'Approved: Updated attendance')
        req7.refresh_from_db()
        att7.refresh_from_db()
        self.assertEqual(req7.status, AttendanceCorrectionRequest.Status.APPROVED)
        self.assertEqual(att7.status, Attendance.Status.LATE)
        self.assertTrue(AttendanceAuditLog.objects.filter(correction_request=req7, new_status=Attendance.Status.LATE).exists())
        notif7 = StudentNotification.objects.get(correction_request=req7)
        self.assertEqual(notif7.email_status, StudentNotification.EmailStatus.SENT)
        self.assertEqual(len(mail.outbox), 1)

    def test_correction_window_uses_settings_and_kolkata_timezone(self):
        """
        Verify ATTENDANCE_CORRECTION_WINDOW_DAYS is read from settings (not hardcoded 7)
        and Asia/Kolkata calendar date governs midnight boundary edge cases.
        """
        from datetime import datetime
        from unittest.mock import patch
        from zoneinfo import ZoneInfo

        # 1. Settings override: ATTENDANCE_CORRECTION_WINDOW_DAYS = 3
        day_3 = self.today - timedelta(days=3)
        day_4 = self.today - timedelta(days=4)
        sess_day3 = ClassSession.objects.create(course=self.course, date=day_3, session_identifier='Day 3', is_published=True)
        sess_day4 = ClassSession.objects.create(course=self.course, date=day_4, session_identifier='Day 4', is_published=True)

        self.client.force_login(self.alice)
        with self.settings(ATTENDANCE_CORRECTION_WINDOW_DAYS=3):
            dash = self.client.get(reverse('student_home'))
            self.assertContains(dash, '3 calendar days')

            r4 = self.client.post(reverse('request_correction'), {
                'session_id': sess_day4.pk,
                'requested_status': 'P',
                'reason': 'Day 4 under 3-day policy',
            }, follow=True)
            self.assertContains(r4, 'within 3 calendar days')
            self.assertFalse(AttendanceCorrectionRequest.objects.filter(session=sess_day4).exists())

            r3 = self.client.post(reverse('request_correction'), {
                'session_id': sess_day3.pk,
                'requested_status': 'P',
                'reason': 'Day 3 under 3-day policy',
            }, follow=True)
            self.assertContains(r3, 'Correction request submitted')
            self.assertTrue(AttendanceCorrectionRequest.objects.filter(session=sess_day3).exists())

        # 2. Asia/Kolkata midnight boundary: 2026-12-17 20:00 UTC == 2026-12-18 01:30 IST
        utc_instant = datetime(2026, 12, 17, 20, 0, 0, tzinfo=ZoneInfo('UTC'))
        ist_today = utc_instant.astimezone(ZoneInfo('Asia/Kolkata')).date()  # 2026-12-18
        ist_day7 = ist_today - timedelta(days=7)   # 2026-12-11
        ist_day8 = ist_today - timedelta(days=8)   # 2026-12-10 (7 days in UTC, 8 days in IST!)
        ist_future = ist_today + timedelta(days=1) # 2026-12-19

        sess_ist_today = ClassSession.objects.create(course=self.course, date=ist_today, session_identifier='IST Today', is_published=True)
        sess_ist_day7 = ClassSession.objects.create(course=self.course, date=ist_day7, session_identifier='IST Day 7', is_published=True)
        sess_ist_day8 = ClassSession.objects.create(course=self.course, date=ist_day8, session_identifier='IST Day 8', is_published=True)
        sess_ist_fut = ClassSession.objects.create(course=self.course, date=ist_future, session_identifier='IST Future', is_published=True)

        def fake_localdate(value=None, timezone=None):
            tz = timezone or ZoneInfo('Asia/Kolkata')
            return utc_instant.astimezone(tz).date()

        with patch('attendance.views.timezone.localdate', side_effect=fake_localdate):
            # 2026-12-10 is 8 days ago in Asia/Kolkata (must be rejected even though 7 days in UTC)
            res_8 = self.client.post(reverse('request_correction'), {
                'session_id': sess_ist_day8.pk,
                'requested_status': 'P',
                'reason': 'IST day 8',
            }, follow=True)
            self.assertContains(res_8, 'within 7 calendar days')
            self.assertFalse(AttendanceCorrectionRequest.objects.filter(session=sess_ist_day8).exists())

            # 2026-12-19 is future in Asia/Kolkata
            res_fut = self.client.post(reverse('request_correction'), {
                'session_id': sess_ist_fut.pk,
                'requested_status': 'P',
                'reason': 'IST future',
            }, follow=True)
            self.assertContains(res_fut, 'future class dates')
            self.assertFalse(AttendanceCorrectionRequest.objects.filter(session=sess_ist_fut).exists())

            # 2026-12-11 is day 7 in Asia/Kolkata -> accepted
            res_7 = self.client.post(reverse('request_correction'), {
                'session_id': sess_ist_day7.pk,
                'requested_status': 'P',
                'reason': 'IST day 7',
            }, follow=True)
            self.assertContains(res_7, 'Correction request submitted')
            self.assertTrue(AttendanceCorrectionRequest.objects.filter(session=sess_ist_day7).exists())

            # 2026-12-18 is today in Asia/Kolkata (even though tomorrow in UTC) -> accepted
            res_0 = self.client.post(reverse('request_correction'), {
                'session_id': sess_ist_today.pk,
                'requested_status': 'P',
                'reason': 'IST today',
            }, follow=True)
            self.assertContains(res_0, 'Correction request submitted')
            self.assertTrue(AttendanceCorrectionRequest.objects.filter(session=sess_ist_today).exists())

    def test_duplicate_pending_request_and_rate_limiting(self):
        self.client.force_login(self.alice)
        # Create first request
        self.client.post(reverse('request_correction'), {
            'session_id': self.session1.pk,
            'requested_status': 'P',
            'reason': 'First request',
        })
        self.assertEqual(AttendanceCorrectionRequest.objects.count(), 1)

        # Second request for same session is rejected
        resp = self.client.post(reverse('request_correction'), {
            'session_id': self.session1.pk,
            'requested_status': 'P',
            'reason': 'Duplicate request',
        }, follow=True)
        self.assertContains(resp, 'You already have a pending correction request')
        self.assertEqual(AttendanceCorrectionRequest.objects.count(), 1)

    def test_student_can_cancel_pending_request(self):
        req = AttendanceCorrectionRequest.objects.create(
            student=self.alice,
            session=self.session1,
            course=self.course,
            teacher=self.course.faculty,
            original_status=Attendance.Status.ABSENT,
            requested_status=Attendance.Status.PRESENT,
            reason='Made a mistake',
            status=AttendanceCorrectionRequest.Status.PENDING
        )
        self.client.force_login(self.alice)
        resp = self.client.post(reverse('cancel_correction_request', args=[req.pk]), follow=True)
        self.assertContains(resp, 'cancelled')
        req.refresh_from_db()
        self.assertEqual(req.status, AttendanceCorrectionRequest.Status.CANCELLED)

    def test_grouped_email_notification_batching_and_command(self):
        req1 = AttendanceCorrectionRequest.objects.create(
            student=self.alice,
            session=self.session1,
            course=self.course,
            teacher=self.course.faculty,
            original_status=Attendance.Status.ABSENT,
            requested_status=Attendance.Status.PRESENT,
            reason='Reason 1',
            status=AttendanceCorrectionRequest.Status.PENDING
        )
        req2 = AttendanceCorrectionRequest.objects.create(
            student=self.bob,
            session=self.session1,
            course=self.course,
            teacher=self.course.faculty,
            original_status=Attendance.Status.ABSENT,
            requested_status=Attendance.Status.PRESENT,
            reason='Reason 2',
            status=AttendanceCorrectionRequest.Status.PENDING
        )

        mail.outbox.clear()
        with self.captureOnCommitCallbacks(execute=True):
            call_command('process_correction_notifications', now=True)

        # A batch was created and email sent
        batch = AttendanceCorrectionBatch.objects.get(teacher=self.faculty)
        self.assertEqual(batch.status, 'sent')
        self.assertEqual(batch.requests.count(), 2)
        self.assertEqual(len(mail.outbox), 1)
        email = mail.outbox[0]
        self.assertIn('2 students requested attendance corrections', email.subject)
        self.assertIn(self.faculty.email, email.to)
        self.assertIn(f"{reverse('review_corrections')}?batch={batch.batch_id}&token=", email.body)
        self.assertNotIn('&amp;', email.body)

    def test_token_access_security_and_get_safety(self):
        raw_token, token_hash = create_token()
        batch = AttendanceCorrectionBatch.objects.create(
            teacher=self.faculty,
            token_hash=token_hash,
            token_expires_at=timezone.now() + timedelta(hours=48),
            status='sent'
        )
        req = AttendanceCorrectionRequest.objects.create(
            student=self.alice,
            session=self.session1,
            course=self.course,
            teacher=self.course.faculty,
            original_status=Attendance.Status.ABSENT,
            requested_status=Attendance.Status.PRESENT,
            reason='Test reason',
            status=AttendanceCorrectionRequest.Status.PENDING,
            batch=batch
        )

        # GET request with token renders review panel safely without altering records
        url = reverse('review_corrections') + f'?batch={batch.batch_id}&token={raw_token}'
        resp = self.client.get(url)
        self.assertEqual(resp.status_code, 200)
        self.assertContains(resp, 'Restricted Email Access')
        self.assertContains(resp, self.alice.get_full_name())

        # Expired token redirects to error notice
        batch.token_expires_at = timezone.now() - timedelta(hours=1)
        batch.save()
        resp = self.client.get(url, follow=True)
        self.assertContains(resp, 'Access Link Notice')
        self.assertContains(resp, 'expired')

        # Revoked batch redirects to error notice
        batch.token_expires_at = timezone.now() + timedelta(days=2)
        batch.is_revoked = True
        batch.save()
        resp = self.client.get(url, follow=True)
        self.assertContains(resp, 'Access Link Notice')
        self.assertContains(resp, 'revoked')

        # Bad token redirects to error notice
        batch.is_revoked = False
        batch.save()
        bad_url = reverse('review_corrections') + f'?batch={batch.batch_id}&token=invalidsecrettoken'
        resp = self.client.get(bad_url, follow=True)
        self.assertContains(resp, 'Access Link Notice')
        self.assertContains(resp, 'Invalid access token')

    def test_review_panel_approve_request(self):
        att = Attendance.objects.create(
            student=self.alice,
            course=self.course,
            session=self.session1,
            date=self.today,
            status=Attendance.Status.ABSENT,
            marked_by=self.faculty
        )
        req = AttendanceCorrectionRequest.objects.create(
            student=self.alice,
            session=self.session1,
            course=self.course,
            teacher=self.course.faculty,
            original_status=Attendance.Status.ABSENT,
            requested_status=Attendance.Status.PRESENT,
            reason='Front row',
            status=AttendanceCorrectionRequest.Status.PENDING
        )

        self.client.force_login(self.faculty)
        with self.captureOnCommitCallbacks(execute=True):
            resp = self.client.post(reverse('approve_correction_request', args=[req.pk]), follow=True)
        self.assertContains(resp, 'Approved: Updated attendance')

        req.refresh_from_db()
        self.assertEqual(req.status, AttendanceCorrectionRequest.Status.APPROVED)

        # Check attendance record was updated
        att.refresh_from_db()
        self.assertEqual(att.status, Attendance.Status.PRESENT)

        # Check audit log
        audit = AttendanceAuditLog.objects.get(attendance=att)
        self.assertEqual(audit.previous_status, Attendance.Status.ABSENT)
        self.assertEqual(audit.new_status, Attendance.Status.PRESENT)
        self.assertEqual(audit.changed_by, self.faculty)

        # Check student notification
        notif = StudentNotification.objects.get(student=self.alice)
        self.assertIn('approved', notif.message.lower())

    def test_review_panel_reject_requires_reason(self):
        att = Attendance.objects.create(
            student=self.alice,
            course=self.course,
            session=self.session1,
            date=self.today,
            status=Attendance.Status.ABSENT,
            marked_by=self.faculty
        )
        req = AttendanceCorrectionRequest.objects.create(
            student=self.alice,
            session=self.session1,
            course=self.course,
            teacher=self.course.faculty,
            original_status=Attendance.Status.ABSENT,
            requested_status=Attendance.Status.PRESENT,
            reason='Forgot to sign',
            status=AttendanceCorrectionRequest.Status.PENDING
        )

        self.client.force_login(self.faculty)
        # Reject without reason fails
        resp = self.client.post(reverse('reject_correction_request', args=[req.pk]), {
            'rejection_reason': '',
        }, follow=True)
        self.assertContains(resp, 'A reason explaining the rejection is required.')
        req.refresh_from_db()
        self.assertEqual(req.status, AttendanceCorrectionRequest.Status.PENDING)

        # Reject with reason succeeds
        resp = self.client.post(reverse('reject_correction_request', args=[req.pk]), {
            'rejection_reason': 'No signature found on roll sheet',
        }, follow=True)
        self.assertContains(resp, 'Rejected correction request')
        req.refresh_from_db()
        self.assertEqual(req.status, AttendanceCorrectionRequest.Status.REJECTED)
        self.assertEqual(req.rejection_reason, 'No signature found on roll sheet')

        # Attendance remains ABSENT
        att.refresh_from_db()
        self.assertEqual(att.status, Attendance.Status.ABSENT)

    def test_concurrency_stale_register_does_not_overwrite_approved_correction(self):
        att = Attendance.objects.create(
            student=self.alice,
            course=self.course,
            session=self.session1,
            date=self.today,
            status=Attendance.Status.ABSENT,
            marked_by=self.faculty
        )
        req = AttendanceCorrectionRequest.objects.create(
            student=self.alice,
            session=self.session1,
            course=self.course,
            teacher=self.course.faculty,
            original_status=Attendance.Status.ABSENT,
            requested_status=Attendance.Status.PRESENT,
            reason='Was present',
            status=AttendanceCorrectionRequest.Status.PENDING
        )

        # Tab loaded at T0
        loaded_at = timezone.now() - timedelta(minutes=10)

        # Approval happens at T1
        req.status = AttendanceCorrectionRequest.Status.APPROVED
        req.reviewed_at = timezone.now() - timedelta(minutes=2)
        req.save()
        att.status = Attendance.Status.PRESENT
        att.save()

        # Teacher submits register from stale tab at T2 with loaded_at=T0, attempting to mark Alice 'A'
        self.client.force_login(self.faculty)
        resp = self.client.post(reverse('attendance_register'), {
            'course': self.course.pk,
            'date': self.today.isoformat(),
            'session': self.session1.pk,
            'loaded_at': loaded_at.isoformat(),
            f's{self.alice.pk}': 'A',
            f's{self.bob.pk}': 'P',
        }, follow=True)

        self.assertContains(resp, 'Protected from overwrite')
        att.refresh_from_db()
        # Alice is still PRESENT! Overwrite was prevented.
        self.assertEqual(att.status, Attendance.Status.PRESENT)

    def test_student_attendance_report_drawer_api(self):
        self.client.force_login(self.faculty)
        url = reverse('api_student_attendance_report', args=[self.alice.pk, self.course.pk])
        resp = self.client.get(url)
        self.assertEqual(resp.status_code, 200)
        data = resp.json()
        self.assertEqual(data['student']['full_name'], self.alice.get_full_name())
        self.assertEqual(data['course']['code'], self.course.code)

    def test_email_token_review_attributes_audit_actor_to_course_teacher(self):
        att_approve = Attendance.objects.create(
            student=self.alice,
            course=self.course,
            session=self.session1,
            date=self.today,
            status=Attendance.Status.ABSENT,
            marked_by=self.faculty,
        )
        sess2 = ClassSession.objects.create(
            course=self.course,
            date=self.today,
            session_identifier='Session 2',
            is_published=True,
        )
        att_reject = Attendance.objects.create(
            student=self.bob,
            course=self.course,
            session=sess2,
            date=self.today,
            status=Attendance.Status.ABSENT,
            marked_by=self.faculty,
        )
        raw_token, token_hash = create_token()
        batch = AttendanceCorrectionBatch.objects.create(
            teacher=self.faculty,
            token_hash=token_hash,
            token_expires_at=timezone.now() + timedelta(hours=48),
            status='sent',
        )
        req_app = AttendanceCorrectionRequest.objects.create(
            student=self.alice,
            session=self.session1,
            course=self.course,
            teacher=self.faculty,
            original_status=Attendance.Status.ABSENT,
            requested_status=Attendance.Status.PRESENT,
            reason='Present in class',
            status=AttendanceCorrectionRequest.Status.PENDING,
            batch=batch,
        )
        req_rej = AttendanceCorrectionRequest.objects.create(
            student=self.bob,
            session=sess2,
            course=self.course,
            teacher=self.faculty,
            original_status=Attendance.Status.ABSENT,
            requested_status=Attendance.Status.PRESENT,
            reason='Present in lab',
            status=AttendanceCorrectionRequest.Status.PENDING,
            batch=batch,
        )

        # Even if an unrelated user is logged in on the same browser, email-token review
        # must attribute audit and marked_by records to locked_req.teacher.
        self.client.force_login(self.other_faculty)
        review_url = reverse('review_corrections') + f'?batch={batch.batch_id}&token={raw_token}'
        resp = self.client.get(review_url)
        self.assertEqual(resp.status_code, 200)

        with self.captureOnCommitCallbacks(execute=True):
            self.client.post(reverse('approve_correction_request', args=[req_app.pk]))
            self.client.post(reverse('reject_correction_request', args=[req_rej.pk]), {
                'rejection_reason': 'Not on sheet',
            })

        att_approve.refresh_from_db()
        att_reject.refresh_from_db()
        self.assertEqual(att_approve.marked_by, self.faculty)
        self.assertEqual(att_reject.marked_by, self.faculty)

        audit_app = AttendanceAuditLog.objects.get(correction_request=req_app)
        audit_rej = AttendanceAuditLog.objects.get(correction_request=req_rej)
        self.assertEqual(audit_app.changed_by, self.faculty)
        self.assertEqual(audit_app.access_method, 'email_token')
        self.assertEqual(audit_rej.changed_by, self.faculty)
        self.assertEqual(audit_rej.access_method, 'email_token')

    def test_failed_batch_retry_includes_only_pending_requests_and_handles_empty_batches(self):
        sess2 = ClassSession.objects.create(
            course=self.course,
            date=self.today,
            session_identifier='Session 2',
            is_published=True,
        )
        # Failed batch with 1 pending + 1 approved + 1 cancelled request
        _, token_hash_1 = create_token()
        batch1 = AttendanceCorrectionBatch.objects.create(
            teacher=self.faculty,
            token_hash=token_hash_1,
            token_expires_at=timezone.now() + timedelta(hours=48),
            status='failed',
            delivery_attempts=1,
            email_sent_at=timezone.now() - timedelta(minutes=5),
            last_error='Temporary SMTP timeout',
        )
        AttendanceCorrectionRequest.objects.create(
            student=self.alice,
            session=self.session1,
            course=self.course,
            teacher=self.faculty,
            original_status=Attendance.Status.ABSENT,
            requested_status=Attendance.Status.PRESENT,
            reason='Pending reason only',
            status=AttendanceCorrectionRequest.Status.PENDING,
            batch=batch1,
        )
        AttendanceCorrectionRequest.objects.create(
            student=self.bob,
            session=self.session1,
            course=self.course,
            teacher=self.faculty,
            original_status=Attendance.Status.ABSENT,
            requested_status=Attendance.Status.PRESENT,
            reason='Already approved reason',
            status=AttendanceCorrectionRequest.Status.APPROVED,
            batch=batch1,
        )
        AttendanceCorrectionRequest.objects.create(
            student=self.alice,
            session=sess2,
            course=self.course,
            teacher=self.faculty,
            original_status=Attendance.Status.ABSENT,
            requested_status=Attendance.Status.LATE,
            reason='Cancelled reason',
            status=AttendanceCorrectionRequest.Status.CANCELLED,
            batch=batch1,
        )

        # Failed batch with zero pending requests (empty / all decided)
        _, token_hash_2 = create_token()
        batch2 = AttendanceCorrectionBatch.objects.create(
            teacher=self.faculty,
            token_hash=token_hash_2,
            token_expires_at=timezone.now() + timedelta(hours=48),
            status='failed',
            delivery_attempts=1,
            email_sent_at=timezone.now() - timedelta(minutes=5),
            last_error='Temporary SMTP timeout',
        )
        AttendanceCorrectionRequest.objects.create(
            student=self.bob,
            session=sess2,
            course=self.course,
            teacher=self.faculty,
            original_status=Attendance.Status.ABSENT,
            requested_status=Attendance.Status.PRESENT,
            reason='Already rejected reason',
            status=AttendanceCorrectionRequest.Status.REJECTED,
            batch=batch2,
        )

        mail.outbox.clear()
        results = process_pending_notifications(retry_eligible=True)

        batch1.refresh_from_db()
        batch2.refresh_from_db()
        self.assertEqual(batch1.status, 'sent')
        self.assertEqual(batch2.status, 'cancelled')
        self.assertEqual(len(mail.outbox), 1)
        self.assertEqual(len(results), 1)
        self.assertEqual(results[0]['count'], 1)
        self.assertIn('Pending reason only', mail.outbox[0].body)
        self.assertNotIn('Already approved reason', mail.outbox[0].body)
        self.assertNotIn('Cancelled reason', mail.outbox[0].body)
        self.assertNotIn('Already rejected reason', mail.outbox[0].body)

    def test_review_panel_xss_escaping_and_safe_dom_rendering(self):
        """
        Regression test: malicious HTML/JS in student names, session identifiers,
        correction reasons, and rejection reasons must be escaped in SSR HTML and
        never injected via innerHTML in review_panel.html.
        """
        xss_name = '<img src=x onerror="window.__xss=1">'
        xss_session = "<script>alert('sess')</script>"
        xss_reason = "<script>window.__xssReason=1</script>"
        xss_rejection = '<svg onload="alert(1)">Rejected</svg>'

        self.alice.first_name = xss_name
        self.alice.last_name = ''
        self.alice.save(update_fields=['first_name', 'last_name'])

        xss_sess = ClassSession.objects.create(
            course=self.course,
            date=self.today,
            session_identifier=xss_session,
            is_published=True,
        )
        Attendance.objects.create(
            student=self.alice,
            course=self.course,
            session=xss_sess,
            date=self.today,
            status=Attendance.Status.LATE,
            marked_by=self.faculty,
        )
        AttendanceCorrectionRequest.objects.create(
            student=self.alice,
            session=xss_sess,
            course=self.course,
            teacher=self.faculty,
            original_status=Attendance.Status.ABSENT,
            requested_status=Attendance.Status.PRESENT,
            reason=xss_reason,
            rejection_reason=xss_rejection,
            status=AttendanceCorrectionRequest.Status.REJECTED,
        )

        self.client.force_login(self.faculty)
        panel_resp = self.client.get(reverse('faculty_corrections'))
        self.assertEqual(panel_resp.status_code, 200)
        html = panel_resp.content.decode('utf-8')

        # Raw executable tags must NEVER appear in rendered HTML
        self.assertNotIn(xss_name, html)
        self.assertNotIn(xss_session, html)
        self.assertNotIn(xss_reason, html)
        self.assertNotIn(xss_rejection, html)

        # Escaped text must be present in SSR HTML
        self.assertIn('&lt;script&gt;window.__xssReason=1&lt;/script&gt;', html)
        self.assertIn('&lt;svg onload=&quot;alert(1)&quot;&gt;Rejected&lt;/svg&gt;', html)

        # Drawer JS must not use innerHTML anywhere
        self.assertNotIn('.innerHTML', html)
        self.assertIn('document.createTextNode', html)
        self.assertIn('node.textContent', html)

        # API JSON endpoint returns structured data cleanly with application/json
        api_resp = self.client.get(
            reverse('api_student_attendance_report', args=[self.alice.pk, self.course.pk])
        )
        self.assertEqual(api_resp.status_code, 200)
        self.assertEqual(api_resp['Content-Type'], 'application/json')
        payload = api_resp.json()
        self.assertEqual(payload['student']['full_name'], xss_name)
        self.assertEqual(payload['requests']['history'][0]['reason'], xss_reason)
        self.assertEqual(payload['requests']['history'][0]['rejection_reason'], xss_rejection)

    def test_request_correction_handles_invalid_session_id_and_redundant_status(self):
        Attendance.objects.create(
            student=self.alice,
            course=self.course,
            session=self.session1,
            date=self.today,
            status=Attendance.Status.PRESENT,
            marked_by=self.faculty,
        )
        self.client.force_login(self.alice)

        # Invalid session_id must not cause a 500 ValueError
        bad_resp = self.client.post(reverse('request_correction'), {
            'session_id': 'not-a-number',
            'requested_status': 'P',
            'reason': 'Check invalid id',
        }, follow=True)
        self.assertEqual(bad_resp.status_code, 200)
        self.assertContains(bad_resp, 'Invalid class session selected.')

        # Requesting the same status already recorded is rejected cleanly
        same_resp = self.client.post(reverse('request_correction'), {
            'session_id': self.session1.pk,
            'requested_status': 'P',
            'reason': 'Already marked present',
        }, follow=True)
        self.assertEqual(same_resp.status_code, 200)
        self.assertContains(same_resp, 'already recorded as Present')
        self.assertFalse(AttendanceCorrectionRequest.objects.exists())

    def test_require_authenticated_review_blocks_existing_token_session(self):
        raw_token, token_hash = create_token()
        batch = AttendanceCorrectionBatch.objects.create(
            teacher=self.faculty,
            token_hash=token_hash,
            token_expires_at=timezone.now() + timedelta(hours=48),
            status='sent',
        )
        req = AttendanceCorrectionRequest.objects.create(
            student=self.alice,
            session=self.session1,
            course=self.course,
            teacher=self.faculty,
            original_status=Attendance.Status.ABSENT,
            requested_status=Attendance.Status.PRESENT,
            reason='Present in lecture',
            status=AttendanceCorrectionRequest.Status.PENDING,
            batch=batch,
        )

        # Establish restricted_batch_id session while policy allows token access
        self.assertEqual(
            self.client.get(reverse('review_corrections') + f'?batch={batch.batch_id}&token={raw_token}').status_code,
            200,
        )
        # Once REQUIRE_AUTHENTICATED_REVIEW is enabled, anonymous token session must be rejected
        with self.settings(REQUIRE_AUTHENTICATED_REVIEW=True):
            resp = self.client.post(reverse('approve_correction_request', args=[req.pk]))
            self.assertEqual(resp.status_code, 403)
        req.refresh_from_db()
        self.assertEqual(req.status, AttendanceCorrectionRequest.Status.PENDING)

    def test_authenticated_inbox_approval_preserves_inbox_redirect_and_ignores_open_redirect(self):
        _, token_hash = create_token()
        batch = AttendanceCorrectionBatch.objects.create(
            teacher=self.faculty,
            token_hash=token_hash,
            token_expires_at=timezone.now() + timedelta(hours=48),
            status='sent',
        )
        req = AttendanceCorrectionRequest.objects.create(
            student=self.alice,
            session=self.session1,
            course=self.course,
            teacher=self.faculty,
            original_status=Attendance.Status.ABSENT,
            requested_status=Attendance.Status.PRESENT,
            reason='Present in class',
            status=AttendanceCorrectionRequest.Status.PENDING,
            batch=batch,
        )
        self.client.force_login(self.faculty)
        with self.captureOnCommitCallbacks(execute=True):
            resp = self.client.post(reverse('approve_correction_request', args=[req.pk]), {
                'next': 'https://evil.example/phish',
            })
        self.assertRedirects(resp, reverse('faculty_corrections'))
        notif = StudentNotification.objects.get(correction_request=req)
        self.assertEqual(notif.email_delivery_attempts, 1)

    def test_delivery_attempts_incremented_on_success_and_revoked_batch_not_retried(self):
        _, revoked_hash = create_token()
        revoked_batch = AttendanceCorrectionBatch.objects.create(
            teacher=self.faculty,
            token_hash=revoked_hash,
            token_expires_at=timezone.now() + timedelta(hours=48),
            status='failed',
            is_revoked=True,
            delivery_attempts=1,
            email_sent_at=timezone.now() - timedelta(minutes=10),
            last_error='Temporary failure',
        )
        AttendanceCorrectionRequest.objects.create(
            student=self.bob,
            session=self.session1,
            course=self.course,
            teacher=self.faculty,
            original_status=Attendance.Status.ABSENT,
            requested_status=Attendance.Status.PRESENT,
            reason='Revoked batch request',
            status=AttendanceCorrectionRequest.Status.PENDING,
            batch=revoked_batch,
        )
        AttendanceCorrectionRequest.objects.create(
            student=self.alice,
            session=self.session1,
            course=self.course,
            teacher=self.faculty,
            original_status=Attendance.Status.ABSENT,
            requested_status=Attendance.Status.PRESENT,
            reason='Fresh pending request',
            status=AttendanceCorrectionRequest.Status.PENDING,
        )

        mail.outbox.clear()
        with self.captureOnCommitCallbacks(execute=True):
            results = process_pending_notifications(force_now=True, retry_eligible=True)

        revoked_batch.refresh_from_db()
        self.assertEqual(revoked_batch.status, 'failed')
        self.assertEqual(revoked_batch.delivery_attempts, 1)

        sent_batch = AttendanceCorrectionBatch.objects.exclude(pk=revoked_batch.pk).get(teacher=self.faculty)
        self.assertEqual(sent_batch.status, 'sent')
        self.assertEqual(sent_batch.delivery_attempts, 1)
        self.assertEqual(len(results), 1)
        self.assertEqual(len(mail.outbox), 1)


class ProductionSecuritySettingsTests(TestCase):
    """Verify environment-driven production security settings without mutating workspace .env."""

    def _eval_settings(self, env_overrides):
        import json
        import os
        import subprocess
        import sys

        env = os.environ.copy()
        for key in (
            'DJANGO_DEBUG', 'SECRET_KEY', 'ALLOWED_HOSTS', 'CSRF_TRUSTED_ORIGINS',
            'SESSION_COOKIE_SECURE', 'CSRF_COOKIE_SECURE', 'SECURE_SSL_REDIRECT',
            'USE_X_FORWARDED_PROTO', 'SECURE_HSTS_SECONDS',
            'SECURE_HSTS_INCLUDE_SUBDOMAINS', 'SECURE_HSTS_PRELOAD',
        ):
            env.pop(key, None)
        env.update(env_overrides)
        # Ensure .env files in repo don't override explicit test env (settings.py checks `k not in os.environ`)
        script = (
            "import json, os, sys; "
            "sys.path.insert(0, os.path.abspath('attendance')); "
            "os.environ['DJANGO_SETTINGS_MODULE'] = 'maind.settings'; "
            "import django; django.setup(); "
            "from django.conf import settings; "
            "print(json.dumps({"
            "'DEBUG': settings.DEBUG, "
            "'ALLOWED_HOSTS': settings.ALLOWED_HOSTS, "
            "'CSRF_TRUSTED_ORIGINS': settings.CSRF_TRUSTED_ORIGINS, "
            "'SESSION_COOKIE_SECURE': settings.SESSION_COOKIE_SECURE, "
            "'CSRF_COOKIE_SECURE': settings.CSRF_COOKIE_SECURE, "
            "'SECURE_SSL_REDIRECT': settings.SECURE_SSL_REDIRECT, "
            "'SECURE_HSTS_SECONDS': settings.SECURE_HSTS_SECONDS, "
            "'SECURE_PROXY_SSL_HEADER': settings.SECURE_PROXY_SSL_HEADER"
            "}))"
        )
        return subprocess.run(
            [sys.executable, '-c', script],
            env=env,
            capture_output=True,
            text=True,
            check=False,
        )

    def test_production_rejects_weak_secret_key(self):
        proc = self._eval_settings({
            'DJANGO_DEBUG': 'False',
            'SECRET_KEY': 'django-insecure-weak-test-key',
            'ALLOWED_HOSTS': 'example.com',
        })
        self.assertNotEqual(proc.returncode, 0)
        self.assertIn('ImproperlyConfigured', proc.stderr)

    def test_production_settings_enable_https_and_secure_cookies(self):
        import json
        from django.utils.crypto import get_random_string

        strong_test_key = get_random_string(64)
        proc = self._eval_settings({
            'DJANGO_DEBUG': 'False',
            'SECRET_KEY': strong_test_key,
            'ALLOWED_HOSTS': 'school.example.com',
            'CSRF_TRUSTED_ORIGINS': 'https://school.example.com',
            'DB_PASSWORD': 'test-only-db-password-value',
        })
        self.assertEqual(proc.returncode, 0, msg=proc.stderr)
        cfg = json.loads(proc.stdout.strip())
        self.assertFalse(cfg['DEBUG'])
        self.assertEqual(cfg['ALLOWED_HOSTS'], ['school.example.com'])
        self.assertEqual(cfg['CSRF_TRUSTED_ORIGINS'], ['https://school.example.com'])
        self.assertTrue(cfg['SESSION_COOKIE_SECURE'])
        self.assertTrue(cfg['CSRF_COOKIE_SECURE'])
        self.assertTrue(cfg['SECURE_SSL_REDIRECT'])
        self.assertEqual(cfg['SECURE_HSTS_SECONDS'], 3600)
        self.assertEqual(cfg['SECURE_PROXY_SSL_HEADER'], ['HTTP_X_FORWARDED_PROTO', 'https'])

    def test_local_dev_does_not_enable_hsts_or_ssl_redirect(self):
        import json
        proc = self._eval_settings({
            'DJANGO_DEBUG': 'True',
            'SECRET_KEY': '',
            'ALLOWED_HOSTS': '',
            'SECURE_HSTS_SECONDS': '',
            'SECURE_SSL_REDIRECT': '',
            'SESSION_COOKIE_SECURE': '',
            'CSRF_COOKIE_SECURE': '',
        })
        self.assertEqual(proc.returncode, 0, msg=proc.stderr)
        cfg = json.loads(proc.stdout.strip())
        self.assertTrue(cfg['DEBUG'])
        self.assertFalse(cfg['SECURE_SSL_REDIRECT'])
        self.assertEqual(cfg['SECURE_HSTS_SECONDS'], 0)
        self.assertFalse(cfg['SESSION_COOKIE_SECURE'])
        self.assertFalse(cfg['CSRF_COOKIE_SECURE'])


