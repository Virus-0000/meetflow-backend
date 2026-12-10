import asyncio
import hmac

from livekit import api
import hashlib
import frappe

from frappe.utils import now_datetime


# Retrieve a meeting
def get_meeting(meeting_code, lock=False):

    if not isinstance(meeting_code, str) or not meeting_code.strip():
        frappe.throw("Please enter a meeting code.")

    meeting = frappe.db.get_value(
        "MeetFlow Meeting",
        {"meeting_code": meeting_code.strip().lower()},
        [
            "name",
            "meeting_title",
            "meeting_code",
            "host",
            "status"
        ],
        as_dict=True,
        for_update=lock
    )

    if not meeting:
        frappe.throw("Invalid meeting code.")

    return meeting


# Generate one unique request key per meeting and user
def get_request_key(meeting_name, user):

    return hashlib.sha256(
        f"{meeting_name}:{user}".encode()
    ).hexdigest()


# Check whether the current user is the host
def verify_host(meeting):

    if meeting.host != frappe.session.user:
        frappe.throw(
            "Only the host can manage admission requests.",
            frappe.PermissionError
        )


# Retrieve an existing admission request
def get_request(meeting_name, user, lock=False):

    return frappe.db.get_value(
        "MeetFlow Admission",
        {
            "request_key": get_request_key(
                meeting_name,
                user
            )
        },
        ["name", "status"],
        as_dict=True,
        for_update=lock
    )


# Request permission to join
@frappe.whitelist(methods=["POST"])
def request_admission(meeting_code):

    meeting = get_meeting(meeting_code, lock=True)

    if meeting.status not in [
        "Created",
        "Scheduled",
        "Active"
    ]:
        frappe.throw("This meeting is unavailable.")

    user = frappe.session.user

    # Host does not require approval
    if meeting.host == user:
        return {"status": "Admitted"}

    existing = get_request(meeting.name, user)

    # Reuse an existing request
    if existing:

        if existing.status == "Withdrawn":

            request = frappe.get_doc(
                "MeetFlow Admission",
                existing.name
            )

            request.status = "Pending"
            request.requested_at = now_datetime()
            request.decided_at = None

            request.save(ignore_permissions=True)

            return {"status": "Pending"}

        return {"status": existing.status}

    # Create a new admission request
    request = frappe.get_doc({
        "doctype": "MeetFlow Admission",
        "meeting": meeting.name,
        "user": user,
        "request_key": get_request_key(
            meeting.name,
            user
        ),
        "status": "Pending",
        "requested_at": now_datetime()
    })

    request.insert(ignore_permissions=True)

    return {"status": request.status}


# Check the current user's admission status
@frappe.whitelist(methods=["GET"])
def get_admission_status(meeting_code):

    meeting = get_meeting(meeting_code)

    if meeting.status in ["Completed", "Cancelled"]:
        return {"status": "Closed"}

    user = frappe.session.user

    if meeting.host == user:
        return {"status": "Admitted"}

    request = get_request(meeting.name, user)

    return {
        "status": (
            request.status
            if request
            else "Not Requested"
        )
    }


# Retrieve waiting participants (host only)
@frappe.whitelist(methods=["GET"])
def get_waiting_participants(meeting_code):

    meeting = get_meeting(meeting_code)

    verify_host(meeting)

    if meeting.status != "Active":
        return []

    requests = frappe.get_all(
        "MeetFlow Admission",
        filters={
            "meeting": meeting.name,
            "status": "Pending"
        },
        fields=[
            "name",
            "user",
            "requested_at"
        ],
        order_by="requested_at asc"
    )

    for request in requests:

        request["full_name"] = (
            frappe.db.get_value(
                "User",
                request.user,
                "full_name"
            )
            or "Participant"
        )

    return requests


# Admit or deny a participant
@frappe.whitelist(methods=["POST"])
def decide_admission(
    meeting_code,
    request_name,
    decision
):

    if decision not in ["Admitted", "Denied"]:
        frappe.throw("Invalid admission decision.")

    meeting = get_meeting(meeting_code, lock=True)

    verify_host(meeting)

    if meeting.status != "Active":
        frappe.throw("This meeting is not active.")

    request_id = frappe.db.get_value(
        "MeetFlow Admission",
        {
            "name": request_name,
            "meeting": meeting.name
        },
        "name"
    )

    if not request_id:
        frappe.throw("Invalid admission request.")

    request = frappe.get_doc(
        "MeetFlow Admission",
        request_id,
        for_update=True
    )

    if request.status != "Pending":
        frappe.throw("This request is no longer pending.")

    request.status = decision
    request.decided_at = now_datetime()

    request.save(ignore_permissions=True)

    return {
        "name": request.name,
        "status": request.status
    }


# Withdraw a waiting request
@frappe.whitelist(methods=["POST"])
def withdraw_admission(meeting_code):

    meeting = get_meeting(meeting_code, lock=True)

    existing = get_request(
        meeting.name,
        frappe.session.user
    )

    if existing and existing.status == "Pending":

        request = frappe.get_doc(
            "MeetFlow Admission",
            existing.name,
            for_update=True
        )

        request.status = "Withdrawn"
        request.decided_at = now_datetime()

        request.save(ignore_permissions=True)

    return {"success": True}


# Internal security check before issuing LiveKit tokens
def require_admission(meeting_name, is_host):

    if is_host:
        return

    request = get_request(
        meeting_name,
        frappe.session.user,
        lock=True
    )

    if not request or request.status != "Admitted":
        frappe.throw(
            "The host has not approved your request to join.",
            frappe.PermissionError
        )
        
        
# Disconnect participant from LiveKit
async def disconnect_participant(meeting_code, identity):

    async with api.LiveKitAPI(
        url=frappe.conf.get("livekit_url"),
        api_key=frappe.conf.get("livekit_api_key"),
        api_secret=frappe.conf.get("livekit_api_secret")
    ) as livekit:

        try:

            await livekit.room.remove_participant(
                api.RoomParticipantIdentity(
                    room=meeting_code,
                    identity=identity
                )
            )

        except api.TwirpError as error:

            if error.code != "not_found":
                raise


# Remove participant from meeting
@frappe.whitelist(methods=["POST"])
def remove_participant(meeting_code, participant_identity):

    if (
        not isinstance(participant_identity, str)
        or not participant_identity.strip()
    ):
        frappe.throw("Invalid participant identity.")

    # Retrieve and lock meeting
    meeting = get_meeting(meeting_code, lock=True)

    # Only host can remove participants
    verify_host(meeting)

    if meeting.status != "Active":
        frappe.throw("This meeting is not active.")

    api_secret = frappe.conf.get("livekit_api_secret")

    if not api_secret:
        frappe.throw("LiveKit configuration is missing.")

    # Prevent host from removing themselves
    host_identity = hmac.new(
        api_secret.encode(),
        meeting.host.encode(),
        hashlib.sha256
    ).hexdigest()

    if participant_identity == host_identity:
        frappe.throw("You cannot remove yourself.")

    # Retrieve admission records for this meeting
    requests = frappe.get_all(
        "MeetFlow Admission",
        filters={
            "meeting": meeting.name
        },
        fields=["name", "user"]
    )

    target_request = None

    # Find the user associated with the LiveKit identity
    for request in requests:

        identity = hmac.new(
            api_secret.encode(),
            request.user.encode(),
            hashlib.sha256
        ).hexdigest()

        if identity == participant_identity:

            target_request = request.name
            break

    if not target_request:
        frappe.throw("Participant admission record not found.")

    admission = frappe.get_doc(
        "MeetFlow Admission",
        target_request,
        for_update=True
    )

    # Prevent new LiveKit tokens from being issued
    admission.status = "Denied"
    admission.decided_at = now_datetime()

    admission.save(ignore_permissions=True)

    # Disconnect participant
    asyncio.run(
        disconnect_participant(
            meeting.meeting_code,
            participant_identity
        )
    )

    return {
        "success": True,
        "message": "Participant removed successfully."
    }