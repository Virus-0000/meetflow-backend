import re

import frappe
from frappe.rate_limiter import rate_limit


@frappe.whitelist(allow_guest=True, methods=["POST"])
@rate_limit(limit=5, seconds=300)
def register(full_name, email, password):

    # Only allow registration from guest users
    if frappe.session.user != "Guest":
        frappe.throw(
            "Please log out before creating an account.",
            frappe.PermissionError
        )

    # Validate input types
    if not all(
        isinstance(value, str)
        for value in (full_name, email, password)
    ):
        frappe.throw("Invalid registration details.")

    full_name = full_name.strip()
    email = email.strip().lower()

    # Validate full name
    if not full_name or len(full_name) > 100:
        frappe.throw("Please enter a valid full name.")

    # Validate email format
    if len(email) > 254 or not re.fullmatch(
        r"[^@\s]+@[^@\s]+\.[^@\s]+", email
    ):
        frappe.throw("Please enter a valid email address.")

    # Validate password
    if not 8 <= len(password) <= 128:
        frappe.throw(
            "Password must contain between 8 and 128 characters."
        )

    # Prevent duplicate accounts
    if frappe.db.exists("User", {"email": email}):
        frappe.local.response["http_status_code"] = 409

        return {
            "success": False,
            "message": "An account with this email already exists."
        }

    # Split full name
    names = full_name.split(maxsplit=1)

    first_name = names[0]
    last_name = names[1] if len(names) > 1 else ""

    # Create restricted user
    user = frappe.get_doc({
        "doctype": "User",
        "email": email,
        "first_name": first_name,
        "last_name": last_name,
        "enabled": 1,
        "user_type": "Website User",
        "send_welcome_email": 0,
        "new_password": password,
        "roles": []
    })

    try:
        user.insert(ignore_permissions=True)

    except frappe.DuplicateEntryError:
        frappe.local.response["http_status_code"] = 409

        return {
            "success": False,
            "message": "An account with this email already exists."
        }

    return {
        "success": True,
        "message": "Account created successfully."
    }