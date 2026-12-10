import frappe
from frappe.model.document import Document
from frappe.utils import get_datetime


class MeetFlowParticipant(Document):

    def validate(self):
        self.validate_attendance()
        self.calculate_attendance_duration()

    def validate_attendance(self):

        if not self.joined_at:
            frappe.throw("Joining time is required.")

        if self.left_at:

            joined = get_datetime(self.joined_at)
            left = get_datetime(self.left_at)

            if left < joined:
                frappe.throw(
                    "Leaving time cannot be before joining time."
                )

        if self.status == "Left" and not self.left_at:
            frappe.throw("Leaving time is required.")

        if self.status == "Joined" and self.left_at:
            frappe.throw(
                "A joined participant cannot have a leaving time."
            )

    def calculate_attendance_duration(self):

        if self.joined_at and self.left_at:

            joined = get_datetime(self.joined_at)
            left = get_datetime(self.left_at)

            self.attendance_duration = int(
                (left - joined).total_seconds()
            )

        else:
            self.attendance_duration = 0