import frappe
from livekit import api

import hashlib
import hmac
from frappe.utils import get_datetime

from datetime import datetime
from zoneinfo import ZoneInfo
from frappe.utils import get_system_timezone


@frappe.whitelist(allow_guest=True, methods=["POST"])
def livekit_webhook():

    # Get LiveKit credentials
    api_key = frappe.conf.get("livekit_api_key")
    api_secret = frappe.conf.get("livekit_api_secret")

    if not api_key or not api_secret:
        frappe.throw("LiveKit configuration is missing.")

    # Get the original request body
    body = frappe.request.get_data(as_text=True)

    # Get the signed authorization token
    auth_token = frappe.get_request_header("Authorization")

    if not auth_token:
        frappe.throw(
            "Missing webhook authorization.",
            frappe.PermissionError
        )

    # Create webhook verifier
    receiver = api.WebhookReceiver(
        api.TokenVerifier(api_key, api_secret)
    )

    # Verify and decode the event
    try:
        event = receiver.receive(body, auth_token)

    except Exception:
        frappe.throw(
            "Invalid webhook signature.",
            frappe.PermissionError
        )

    # Log verified event details
    logger = frappe.logger(
        "meetflow_webhooks",
        allow_site=True
    )

    logger.setLevel("INFO")

    logger.info(
        f"LiveKit event: {event.event} | "
        f"Room: {event.room.name} | "
        f"Participant: {event.participant.sid}"
    )
    # Process participant joining
    if event.event == "participant_joined":

            handle_participant_joined(event)

    elif event.event == "participant_left":

            handle_participant_left(event)

    elif event.event == "room_finished":

            handle_room_finished(event)
    return {
        "success": True,
        "event": event.event
    }
    
def resolve_participant_user(identity):

    api_secret = frappe.conf.get("livekit_api_secret")

    users = frappe.get_all(
        "User",
        filters={"enabled": 1},
        pluck="name"
    )

    for user in users:

        if user == "Guest":
            continue

        generated_identity = hmac.new(
            api_secret.encode(),
            user.encode(),
            hashlib.sha256
        ).hexdigest()

        if hmac.compare_digest(
            generated_identity,
            identity
        ):
            return user

    return None


def handle_participant_joined(event):

    meeting_code = event.room.name
    participant = event.participant

    # Find and lock the meeting
    meeting_name = frappe.db.get_value(
        "MeetFlow Meeting",
        {"meeting_code": meeting_code},
        "name",
        for_update=True
    )

    if not meeting_name:
        return

    meeting = frappe.get_doc(
        "MeetFlow Meeting",
        meeting_name,
        for_update=True
    )

    if meeting.status != "Active":
        return

    # Prevent duplicate attendance records
    existing = frappe.db.get_value(
        "MeetFlow Participant",
        {"participant_sid": participant.sid},
        "name",
        for_update=True
    )

    if existing:
        return

    # Identify the Frappe user
    user = resolve_participant_user(
        participant.identity
    )

    if not user:
        frappe.logger("meetflow_webhooks").warning(
            "Unknown participant identity."
        )
        return

    # Identify the participant's role
    role = (
        "Host"
        if meeting.host == user
        else "Participant"
    )

    # Convert LiveKit timestamp to Frappe timezone
    joined_timestamp = (
        getattr(participant, "joined_at_ms", 0) / 1000
        or participant.joined_at
        or event.created_at
    )

    joined_at = datetime.fromtimestamp(
        joined_timestamp,
        tz=ZoneInfo(get_system_timezone())
    ).replace(tzinfo=None)

    # Create attendance record
    attendance = frappe.get_doc({
        "doctype": "MeetFlow Participant",
        "meeting": meeting.name,
        "user": user,
        "participant_name": (
            participant.name or "Participant"
        ),
        "participant_identity": participant.identity,
        "participant_sid": participant.sid,
        "room_sid": event.room.sid,
        "role": role,
        "status": "Joined",
        "joined_at": joined_at,
        "attendance_duration": 0
    })

    attendance.insert(ignore_permissions=True)
    
    update_total_participants(meeting.name)
    
    
def update_total_participants(meeting_name):

    users = frappe.get_all(
        "MeetFlow Participant",
        filters={"meeting": meeting_name},
        pluck="user"
    )

    total_participants = len(
        set(user for user in users if user)
    )

    frappe.db.set_value(
        "MeetFlow Meeting",
        meeting_name,
        "total_participants",
        total_participants
    )
    
    
def close_attendance(attendance_name, left_at):

    attendance = frappe.get_doc(
        "MeetFlow Participant",
        attendance_name,
        for_update=True
    )

    # Prevent duplicate updates
    if attendance.status == "Left":
        return

    # Prevent negative attendance duration
    joined_at = get_datetime(attendance.joined_at)

    attendance.left_at = max(
        left_at,
        joined_at
    )

    attendance.status = "Left"

    attendance.save(ignore_permissions=True)
    
def handle_participant_left(event):

    participant = event.participant

    # Find the exact attendance session
    attendance_name = frappe.db.get_value(
        "MeetFlow Participant",
        {
            "participant_sid": participant.sid,
            "room_sid": event.room.sid
        },
        "name"
    )

    if not attendance_name:
        frappe.logger("meetflow_webhooks").warning(
            "Attendance record not found."
        )
        return

    # Convert webhook event time
    left_at = datetime.fromtimestamp(
        event.created_at,
        tz=ZoneInfo(get_system_timezone())
    ).replace(tzinfo=None)

    # Close attendance session
    close_attendance(
        attendance_name,
        left_at
    )
    
def handle_room_finished(event):

    left_at = datetime.fromtimestamp(
        event.created_at,
        tz=ZoneInfo(get_system_timezone())
    ).replace(tzinfo=None)

    # Find unfinished attendance sessions
    attendance_records = frappe.get_all(
        "MeetFlow Participant",
        filters={
            "room_sid": event.room.sid,
            "status": "Joined"
        },
        pluck="name",
        order_by="name asc"
    )

    # Close remaining attendance sessions
    for attendance_name in attendance_records:

        close_attendance(
            attendance_name,
            left_at
        )