import frappe
from frappe.sessions import get_csrf_token
from datetime import datetime
import time
from zoneinfo import ZoneInfo
from frappe.utils import get_datetime, get_system_timezone
from meetflow.admission import require_admission
import hashlib
import hmac
from datetime import timedelta
from livekit import api
from meetflow.admission import get_meeting

import asyncio

from frappe.utils import now_datetime


@frappe.whitelist(methods=["GET"])
def get_csrf():
    return {
        "csrf_token": get_csrf_token()
    }


@frappe.whitelist(methods=["POST"])
def create_meeting(meeting_title="Instant Meeting", description=""):

    if not isinstance(meeting_title, str) or not meeting_title.strip():
        frappe.throw("Meeting title is required.")

    if not isinstance(description, str):
        frappe.throw("Invalid meeting description.")

    meeting = frappe.get_doc({
        "doctype": "MeetFlow Meeting",
        "meeting_title": meeting_title.strip(),
        "description": description,
        "meeting_type": "Instant"
    })

    meeting.insert(ignore_permissions=True)

    return {
        "name": meeting.name,
        "meeting_title": meeting.meeting_title,
        "meeting_code": meeting.meeting_code,
        "host": meeting.host,
        "status": meeting.status,
        "meeting_type": meeting.meeting_type
    }
    
    
    
@frappe.whitelist(methods=["POST"])
def join_meeting(meeting_code):

    if not isinstance(meeting_code, str) or not meeting_code.strip():
        frappe.throw("Please enter a meeting code.")

    meeting_code = meeting_code.strip().lower()

    meeting = frappe.db.get_value(
        "MeetFlow Meeting",
        {"meeting_code": meeting_code},
        [
            "name",
            "meeting_title",
            "meeting_code",
            "host",
            "status",
            "meeting_type",
            "started_at",
            "scheduled_start"
        ],
        as_dict=True
    )

    if not meeting:
        frappe.throw("Invalid meeting code.")

    if meeting.status == "Completed":
        frappe.throw("This meeting has already ended.")

    if meeting.status == "Cancelled":
        frappe.throw("This meeting has been cancelled.")

    if meeting.status not in ["Created", "Active", "Scheduled"]:
        frappe.throw("This meeting is unavailable.")

    return {
        "name": meeting.name,
        "meeting_title": meeting.meeting_title,
        "meeting_code": meeting.meeting_code,
        "status": meeting.status,
        "started_at": meeting.started_at,
        "is_host": meeting.host == frappe.session.user,
        "can_start": (
            meeting.host == frappe.session.user
            and meeting.status == "Scheduled"
            and bool(meeting.scheduled_start)
            and get_datetime(meeting.scheduled_start) <= now_datetime()
        )
    }
    
@frappe.whitelist(methods=["POST"])
def get_livekit_token(meeting_code):

    # Validate the meeting
    locked_meeting = get_meeting(
        meeting_code,
        lock=True
    )

    if locked_meeting.status != "Active":
        frappe.throw("This meeting is not active.")

    meeting = join_meeting(meeting_code)

    if meeting["status"] != "Active":
        frappe.throw("The host has not started this meeting yet.")

    # Verify waiting room approval
    require_admission(
        meeting["name"],
        meeting["is_host"]
    )

    if not meeting["started_at"]:
        frappe.throw("Meeting start time is missing.")

    started_at = get_datetime(meeting["started_at"])

    started_at = started_at.replace(
        tzinfo=ZoneInfo(get_system_timezone())
    )

    started_at_ms = int(started_at.timestamp() * 1000)

    # Get LiveKit credentials
    livekit_url = frappe.conf.get("livekit_url")
    api_key = frappe.conf.get("livekit_api_key")
    api_secret = frappe.conf.get("livekit_api_secret")

    # Validate configuration
    if not all([livekit_url, api_key, api_secret]):
        frappe.throw("LiveKit configuration is missing.")

    # Get authenticated user
    user = frappe.session.user

    # Generate a private, stable participant identity
    identity = hmac.new(
        api_secret.encode(),
        user.encode(),
        hashlib.sha256
    ).hexdigest()

    # Get participant display name
    full_name = frappe.db.get_value(
        "User",
        user,
        "full_name"
    ) or "Participant"

    # Generate LiveKit access token
    token = (
        api.AccessToken(api_key, api_secret)
        .with_identity(identity)
        .with_name(full_name)
        .with_ttl(timedelta(seconds=60))
        .with_grants(
            api.VideoGrants(
                room_join=True,
                room=meeting["meeting_code"],
                can_publish=True,
                can_subscribe=True,
                can_publish_data=True
            )
        )
        .to_jwt()
    )

    return {
        "token": token,
        "server_url": livekit_url,
        "meeting_code": meeting["meeting_code"],
        "meeting_title": meeting["meeting_title"],
        "is_host": meeting["is_host"],
        "started_at_ms": started_at_ms,
        "server_now_ms": int(time.time() * 1000)
    }
    
@frappe.whitelist(methods=["POST"])
def start_meeting(meeting_code):

    # Validate meeting code
    if not isinstance(meeting_code, str) or not meeting_code.strip():
        frappe.throw("Please enter a meeting code.")

    meeting_code = meeting_code.strip().lower()

    # Find meeting document
    meeting_name = frappe.db.get_value(
        "MeetFlow Meeting",
        {"meeting_code": meeting_code},
        "name"
    )

    if not meeting_name:
        frappe.throw("Invalid meeting code.")

    # Retrieve the complete document
    meeting = frappe.get_doc(
        "MeetFlow Meeting",
        meeting_name,
        for_update=True
    )

    # Only the host can start the meeting
    if meeting.host != frappe.session.user:
        frappe.throw(
            "Only the host can start this meeting.",
            frappe.PermissionError
        )

    # Prevent starting unavailable meetings
    if meeting.status not in ["Created", "Active", "Scheduled"]:
        frappe.throw("This meeting cannot be started.")

    # Validate scheduled meeting time
    if meeting.status == "Scheduled":
        if not meeting.scheduled_start:
            frappe.throw("Scheduled time is missing.")

        if get_datetime(meeting.scheduled_start) > now_datetime():
            frappe.throw("The scheduled meeting time has not arrived yet.")

    # Start the meeting only once
    if meeting.status in ["Created", "Scheduled"]:

        meeting.status = "Active"
        meeting.started_at = now_datetime()

        meeting.save(ignore_permissions=True)

    return {
        "name": meeting.name,
        "meeting_title": meeting.meeting_title,
        "meeting_code": meeting.meeting_code,
        "status": meeting.status,
        "started_at": str(meeting.started_at),
        "is_host": True
    }
    
async def delete_livekit_room(meeting_code):

    async with api.LiveKitAPI(
        url=frappe.conf.get("livekit_url"),
        api_key=frappe.conf.get("livekit_api_key"),
        api_secret=frappe.conf.get("livekit_api_secret")
    ) as livekit:

        try:
            await livekit.room.delete_room(
                api.DeleteRoomRequest(
                    room=meeting_code
                )
            )

        except api.TwirpError as error:
            if error.code != "not_found":
                raise
            
            
@frappe.whitelist(methods=["POST"])
def end_meeting(meeting_code):

    # Validate meeting code
    if not isinstance(meeting_code, str) or not meeting_code.strip():
        frappe.throw("Please enter a meeting code.")

    meeting_code = meeting_code.strip().lower()

    # Find meeting
    meeting_name = frappe.db.get_value(
        "MeetFlow Meeting",
        {"meeting_code": meeting_code},
        "name"
    )

    if not meeting_name:
        frappe.throw("Invalid meeting code.")

    meeting = frappe.get_doc(
        "MeetFlow Meeting",
        meeting_name,
        for_update=True
    )

    # Verify host
    if meeting.host != frappe.session.user:
        frappe.throw(
            "Only the host can end this meeting.",
            frappe.PermissionError
        )

    # End an active meeting
    if meeting.status == "Active":

        meeting.status = "Completed"
        meeting.ended_at = now_datetime()

        meeting.save(ignore_permissions=True)

        # Disconnect all LiveKit participants
        asyncio.run(
            delete_livekit_room(meeting.meeting_code)
        )

    elif meeting.status != "Completed":
        frappe.throw("This meeting cannot be ended.")

    return {
        "name": meeting.name,
        "meeting_title": meeting.meeting_title,
        "meeting_code": meeting.meeting_code,
        "status": meeting.status,
        "started_at": str(meeting.started_at),
        "ended_at": str(meeting.ended_at),
        "meeting_duration": meeting.meeting_duration
    }
    
@frappe.whitelist(methods=["POST"])
def schedule_meeting(
    meeting_title,
    scheduled_start,
    description=""
):

    # Validate meeting title
    if not isinstance(meeting_title, str) or not meeting_title.strip():
        frappe.throw("Meeting title is required.")

    # Validate description
    if not isinstance(description, str):
        frappe.throw("Invalid meeting description.")

    # Validate scheduled time
    if not isinstance(scheduled_start, str) or not scheduled_start.strip():
        frappe.throw("Please select a meeting date and time.")

    try:
        scheduled_time = datetime.fromisoformat(
            scheduled_start.replace("Z", "+00:00")
        )

    except ValueError:
        frappe.throw("Invalid meeting date and time.")

    # Ensure timezone information is provided
    if scheduled_time.tzinfo is None:
        frappe.throw("Meeting timezone is required.")

    # Convert to Frappe system timezone
    scheduled_time = scheduled_time.astimezone(
        ZoneInfo(get_system_timezone())
    ).replace(tzinfo=None)

    # Prevent scheduling meetings in the past
    if scheduled_time <= now_datetime():
        frappe.throw(
            "Scheduled meeting time must be in the future."
        )

    # Create scheduled meeting
    meeting = frappe.get_doc({
        "doctype": "MeetFlow Meeting",
        "meeting_title": meeting_title.strip(),
        "description": description.strip(),
        "meeting_type": "Scheduled",
        "scheduled_start": scheduled_time
    })

    meeting.insert(ignore_permissions=True)

    return {
        "name": meeting.name,
        "meeting_title": meeting.meeting_title,
        "meeting_code": meeting.meeting_code,
        "host": meeting.host,
        "meeting_type": meeting.meeting_type,
        "status": meeting.status,
        "scheduled_start": str(meeting.scheduled_start)
    }
    

@frappe.whitelist(methods=["GET"])
def get_upcoming_meetings():

    meetings = frappe.get_all(
        "MeetFlow Meeting",
        filters={
            "host": frappe.session.user,
            "meeting_type": "Scheduled",
            "status": "Scheduled"
        },
        fields=[
            "name",
            "meeting_title",
            "meeting_code",
            "description",
            "scheduled_start",
            "status"
        ],
        order_by="scheduled_start asc",
        limit_page_length=50
    )

    timezone = ZoneInfo(get_system_timezone())

    for meeting in meetings:

        scheduled_time = get_datetime(
            meeting.scheduled_start
        )

        meeting["scheduled_start_iso"] = (
            scheduled_time
            .replace(tzinfo=timezone)
            .isoformat()
        )

    return meetings


@frappe.whitelist(methods=["POST"])
def reschedule_meeting(
    meeting_code,
    meeting_title,
    scheduled_start,
    description=""
):

    # Validate meeting code
    if not isinstance(meeting_code, str) or not meeting_code.strip():
        frappe.throw("Please enter a meeting code.")

    meeting_code = meeting_code.strip().lower()

    # Validate meeting title
    if not isinstance(meeting_title, str) or not meeting_title.strip():
        frappe.throw("Meeting title is required.")

    # Validate description
    if not isinstance(description, str):
        frappe.throw("Invalid meeting description.")

    # Validate scheduled time
    if not isinstance(scheduled_start, str) or not scheduled_start.strip():
        frappe.throw("Please select a meeting date and time.")

    try:
        scheduled_time = datetime.fromisoformat(
            scheduled_start.replace("Z", "+00:00")
        )

    except ValueError:
        frappe.throw("Invalid meeting date and time.")

    # Ensure timezone is available
    if scheduled_time.tzinfo is None:
        frappe.throw("Meeting timezone is required.")

    # Convert to Frappe system timezone
    scheduled_time = scheduled_time.astimezone(
        ZoneInfo(get_system_timezone())
    ).replace(tzinfo=None)

    # Prevent scheduling in the past
    if scheduled_time <= now_datetime():
        frappe.throw(
            "Scheduled meeting time must be in the future."
        )

    # Find existing meeting
    meeting_name = frappe.db.get_value(
        "MeetFlow Meeting",
        {"meeting_code": meeting_code},
        "name"
    )

    if not meeting_name:
        frappe.throw("Invalid meeting code.")

    # Retrieve and lock meeting
    meeting = frappe.get_doc(
        "MeetFlow Meeting",
        meeting_name,
        for_update=True
    )

    # Verify host
    if meeting.host != frappe.session.user:
        frappe.throw(
            "Only the host can reschedule this meeting.",
            frappe.PermissionError
        )

    # Only scheduled meetings can be modified
    if (
        meeting.meeting_type != "Scheduled"
        or meeting.status != "Scheduled"
    ):
        frappe.throw(
            "This meeting cannot be rescheduled."
        )

    # Update meeting details
    meeting.meeting_title = meeting_title.strip()
    meeting.description = description.strip()
    meeting.scheduled_start = scheduled_time

    meeting.save(ignore_permissions=True)

    return {
        "name": meeting.name,
        "meeting_title": meeting.meeting_title,
        "meeting_code": meeting.meeting_code,
        "description": meeting.description,
        "status": meeting.status,
        "scheduled_start": str(meeting.scheduled_start),
        "scheduled_start_iso": get_datetime(
            meeting.scheduled_start
        ).replace(
            tzinfo=ZoneInfo(get_system_timezone())
        ).isoformat()
    }
    
@frappe.whitelist(methods=["POST"])
def cancel_meeting(meeting_code):

    # Validate meeting code
    if not isinstance(meeting_code, str) or not meeting_code.strip():
        frappe.throw("Please enter a meeting code.")

    meeting_code = meeting_code.strip().lower()

    # Find meeting
    meeting_name = frappe.db.get_value(
        "MeetFlow Meeting",
        {"meeting_code": meeting_code},
        "name"
    )

    if not meeting_name:
        frappe.throw("Invalid meeting code.")

    # Retrieve and lock meeting
    meeting = frappe.get_doc(
        "MeetFlow Meeting",
        meeting_name,
        for_update=True
    )

    # Verify host
    if meeting.host != frappe.session.user:
        frappe.throw(
            "Only the host can cancel this meeting.",
            frappe.PermissionError
        )

    # Only scheduled meetings can be cancelled
    if meeting.meeting_type != "Scheduled":
        frappe.throw(
            "Only scheduled meetings can be cancelled."
        )

    # Cancel meeting
    if meeting.status == "Scheduled":

        meeting.status = "Cancelled"

        meeting.save(ignore_permissions=True)

    elif meeting.status != "Cancelled":

        frappe.throw(
            "This meeting cannot be cancelled."
        )

    return {
        "name": meeting.name,
        "meeting_title": meeting.meeting_title,
        "meeting_code": meeting.meeting_code,
        "status": meeting.status
    }
    
# Meeting history access condition
HISTORY_ACCESS = """
    m.status IN ('Completed', 'Cancelled')
    AND (
        m.host = %(user)s
        OR EXISTS (
            SELECT 1
            FROM `tabMeetFlow Participant` AS p
            WHERE p.meeting = m.name
            AND p.user = %(user)s
        )
    )
"""


# Convert Frappe datetime fields to ISO format
def add_iso_dates(record, fields):

    timezone = ZoneInfo(get_system_timezone())

    for field in fields:

        value = record.get(field)

        record[f"{field}_iso"] = (
            get_datetime(value)
            .replace(tzinfo=timezone)
            .isoformat()
            if value else None
        )

    return record


# Meeting history with search, filters and pagination
@frappe.whitelist(methods=["GET"])
def get_meeting_history(page=1, search="", status="All"):

    user = frappe.session.user

    try:
        page = int(page)
    except (ValueError, TypeError):
        frappe.throw("Invalid page number.")

    if page < 1:
        frappe.throw("Invalid page number.")

    if status not in ["All", "Completed", "Cancelled"]:
        frappe.throw("Invalid meeting status.")

    if not isinstance(search, str):
        frappe.throw("Invalid search value.")

    search = search.strip()[:100]

    page_size = 20
    offset = (page - 1) * page_size

    conditions = [HISTORY_ACCESS]

    params = {
        "user": user,
        "limit": page_size + 1,
        "offset": offset
    }

    # Status filter
    if status != "All":

        conditions.append("m.status = %(status)s")
        params["status"] = status

    # Search by meeting title or meeting code
    if search:

        conditions.append("""
            (
                LOCATE(
                    LOWER(%(search)s),
                    LOWER(m.meeting_title)
                ) > 0
                OR LOCATE(
                    LOWER(%(search)s),
                    LOWER(m.meeting_code)
                ) > 0
            )
        """)

        params["search"] = search

    where_clause = " AND ".join(conditions)

    # Fetch meeting records
    meetings = frappe.db.sql(f"""
        SELECT
            m.name,
            m.meeting_title,
            m.meeting_code,
            m.description,
            m.meeting_type,
            m.status,
            m.host,
            m.scheduled_start,
            m.started_at,
            m.ended_at,
            m.meeting_duration,
            m.total_participants,

            CASE
                WHEN m.host = %(user)s
                THEN 'Host'
                ELSE 'Participant'
            END AS viewer_role

        FROM `tabMeetFlow Meeting` AS m

        WHERE {where_clause}

        ORDER BY m.modified DESC, m.name DESC

        LIMIT %(limit)s OFFSET %(offset)s

    """, params, as_dict=True)

    has_more = len(meetings) > page_size

    meetings = meetings[:page_size]

    for meeting in meetings:

        add_iso_dates(
            meeting,
            [
                "scheduled_start",
                "started_at",
                "ended_at"
            ]
        )

    # Calculate statistics across all accessible meetings
    stats = frappe.db.sql(f"""
        SELECT

            COALESCE(SUM(
                CASE
                    WHEN m.status = 'Completed'
                    THEN 1 ELSE 0
                END
            ), 0) AS completed,

            COALESCE(SUM(
                CASE
                    WHEN m.status = 'Cancelled'
                    THEN 1 ELSE 0
                END
            ), 0) AS cancelled,

            COALESCE(SUM(
                CASE
                    WHEN m.status = 'Completed'
                    THEN m.meeting_duration
                    ELSE 0
                END
            ), 0) AS total_duration

        FROM `tabMeetFlow Meeting` AS m

        WHERE {HISTORY_ACCESS}

    """, {"user": user}, as_dict=True)[0]

    return {
        "meetings": meetings,
        "page": page,
        "page_size": page_size,
        "has_more": has_more,
        "stats": {
            "completed": int(stats.completed),
            "cancelled": int(stats.cancelled),
            "total_duration": int(stats.total_duration)
        }
    }


# Get individual meeting details and attendance
@frappe.whitelist(methods=["GET"])
def get_meeting_details(meeting_code):

    if not isinstance(meeting_code, str) or not meeting_code.strip():
        frappe.throw("Please enter a meeting code.")

    meeting_code = meeting_code.strip().lower()

    user = frappe.session.user

    # Verify that the user hosted or attended this meeting
    meetings = frappe.db.sql(f"""
        SELECT
            m.name,
            m.meeting_title,
            m.meeting_code,
            m.description,
            m.host,
            m.meeting_type,
            m.status,
            m.scheduled_start,
            m.started_at,
            m.ended_at,
            m.meeting_duration,
            m.total_participants

        FROM `tabMeetFlow Meeting` AS m

        WHERE m.meeting_code = %(meeting_code)s

        AND ({HISTORY_ACCESS})

        LIMIT 1

    """, {
        "meeting_code": meeting_code,
        "user": user
    }, as_dict=True)

    if not meetings:

        frappe.throw(
            "Meeting not found or access denied.",
            frappe.PermissionError
        )

    meeting = meetings[0]

    is_host = meeting.host == user

    meeting["viewer_role"] = (
        "Host" if is_host else "Participant"
    )

    add_iso_dates(
        meeting,
        [
            "scheduled_start",
            "started_at",
            "ended_at"
        ]
    )

    # Hosts can view all attendance records.
    # Participants can view only their own attendance.
    attendance_filters = {
        "meeting": meeting.name
    }

    if not is_host:

        attendance_filters["user"] = user

    participants = frappe.get_all(
        "MeetFlow Participant",
        filters=attendance_filters,
        fields=[
            "name",
            "participant_name",
            "role",
            "status",
            "joined_at",
            "left_at",
            "attendance_duration"
        ],
        order_by="joined_at asc"
    )

    for participant in participants:

        add_iso_dates(
            participant,
            ["joined_at", "left_at"]
        )

    return {
        "meeting": meeting,
        "participants": participants,
        "is_host": is_host
    }
    
    
# Get current user profile
@frappe.whitelist(methods=["GET"])
def get_user_profile():

    user = frappe.db.get_value(
        "User",
        frappe.session.user,
        [
            "name",
            "first_name",
            "last_name",
            "full_name",
            "email",
            "user_type"
        ],
        as_dict=True
    )

    if not user:
        frappe.throw("User not found.")

    return user


# Update current user profile
@frappe.whitelist(methods=["POST"])
def update_user_profile(first_name, last_name=""):

    if not isinstance(first_name, str):
        frappe.throw("Invalid first name.")

    if not isinstance(last_name, str):
        frappe.throw("Invalid last name.")

    first_name = first_name.strip()
    last_name = last_name.strip()

    if not first_name:
        frappe.throw("First name is required.")

    if len(first_name) + len(last_name) + 1 > 140:
        frappe.throw("Name is too long.")

    user = frappe.get_doc(
        "User",
        frappe.session.user,
        for_update=True
    )

    user.first_name = first_name
    user.last_name = last_name

    user.save(ignore_permissions=True)

    return get_user_profile()

# Retrieve unfinished meetings
@frappe.whitelist(methods=["GET"])
def get_open_meetings():

    user = frappe.session.user

    meetings = frappe.db.sql("""
        SELECT
            m.name,
            m.meeting_title,
            m.meeting_code,
            m.meeting_type,
            m.status,
            m.started_at,

            CASE
                WHEN m.host = %(user)s
                THEN 'Host'
                ELSE 'Participant'
            END AS viewer_role

        FROM `tabMeetFlow Meeting` AS m

        WHERE
            (
                m.host = %(user)s
                AND m.status IN ('Created', 'Active')
            )

            OR

            (
                m.status = 'Active'

                AND EXISTS (
                    SELECT 1

                    FROM `tabMeetFlow Admission` AS a

                    WHERE a.meeting = m.name
                    AND a.user = %(user)s
                    AND a.status = 'Admitted'
                )
            )

        ORDER BY
            CASE
                WHEN m.status = 'Active'
                THEN 0 ELSE 1
            END,
            m.modified DESC

        LIMIT 50

    """, {
        "user": user
    }, as_dict=True)

    return meetings