import frappe


def before_request():
    request = frappe.local.request

    if not request:
        return

    if request.path.startswith("/api/"):
        if "cmd" in frappe.local.form_dict:
            frappe.throw(
                "Legacy RPC command overrides are not allowed.",
                frappe.PermissionError,
            )
