import secrets
import string

import frappe
from frappe.model.document import Document
from frappe.utils import now_datetime, get_datetime


class MeetFlowMeeting(Document):

    def before_insert(self):
        self.meeting_code = self.generate_meeting_code()
        self.host = frappe.session.user
        self.started_at = None
        self.ended_at = None
        self.meeting_duration = 0
        self.total_participants = 0

        if self.meeting_type == "Scheduled":
            self.status = "Scheduled"
        else:
            self.status = "Created"

    def validate(self):
        self.validate_schedule()
        self.calculate_duration()

    def generate_meeting_code(self):
        characters = string.ascii_lowercase + string.digits

        while True:
            code = "-".join(
                "".join(secrets.choice(characters) for _ in range(4))
                for _ in range(3)
            )

            if not frappe.db.exists(
                "MeetFlow Meeting",
                {"meeting_code": code}
            ):
                return code

    def validate_schedule(self):
        if self.meeting_type == "Scheduled":

            if not self.scheduled_start:
                frappe.throw("Please select a scheduled start time.")

            if self.is_new() or self.has_value_changed("scheduled_start"):
                if get_datetime(self.scheduled_start) <= now_datetime():
                    frappe.throw(
                        "Scheduled meeting time must be in the future."
                    )

    def calculate_duration(self):
        if self.started_at and self.ended_at:
            start = get_datetime(self.started_at)
            end = get_datetime(self.ended_at)

            if end < start:
                frappe.throw("Meeting end time cannot be before start time.")

            self.meeting_duration = int(
                (end - start).total_seconds()
            )
        else:
            self.meeting_duration = 0