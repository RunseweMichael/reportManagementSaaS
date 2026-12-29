# core/management/commands/sync_all.py
"""
Sync courses, modules and students from the external student-management API.

Designed to be run by cron, e.g. hourly:

    0 * * * * cd /home/USER/APP && /home/USER/virtualenv/APP/3.x/bin/python \
        manage.py sync_all >> /home/USER/sync.log 2>&1

Order matters: courses first (students link to courses by external_id),
then modules (they link to courses), then students.

A non-blocking file lock prevents overlapping runs (e.g. a slow API plus
the next cron tick, or someone clicking the Sync button mid-run) from
fighting over the SQLite database.
"""
import os
import sys
from contextlib import contextmanager

from django.conf import settings
from django.core.management.base import BaseCommand, CommandError
from django.utils import timezone

from core.services.course_sync import sync_courses, sync_modules
from core.services.student_sync import sync_students


@contextmanager
def sync_lock():
    """Non-blocking exclusive lock; works on Linux (server) and Windows (dev)."""
    lock_path = os.path.join(settings.BASE_DIR, '.sync.lock')
    lock_file = open(lock_path, 'a+')
    try:
        if sys.platform == 'win32':
            import msvcrt
            try:
                msvcrt.locking(lock_file.fileno(), msvcrt.LK_NBLCK, 1)
            except OSError:
                yield False
                return
            try:
                yield True
            finally:
                lock_file.seek(0)
                msvcrt.locking(lock_file.fileno(), msvcrt.LK_UNLCK, 1)
        else:
            import fcntl
            try:
                fcntl.flock(lock_file, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                yield False
                return
            yield True
    finally:
        lock_file.close()


class Command(BaseCommand):
    help = "Sync courses, modules and students from the external API (cron-safe)"

    def handle(self, *args, **options):
        stamp = timezone.localtime().strftime('%Y-%m-%d %H:%M:%S %Z')
        with sync_lock() as acquired:
            if not acquired:
                self.stdout.write(f"[{stamp}] Sync skipped — another sync is already running.")
                return
            try:
                cc, cu = sync_courses()
                mc, mu = sync_modules()
                sc, su = sync_students()
            except Exception as exc:
                # Non-zero exit so cron logs/monitoring show the failure.
                raise CommandError(f"[{stamp}] Sync failed: {exc}") from exc
        self.stdout.write(self.style.SUCCESS(
            f"[{stamp}] Sync complete — "
            f"courses {cc} created/{cu} updated, "
            f"modules {mc} created/{mu} updated, "
            f"students {sc} created/{su} updated."
        ))