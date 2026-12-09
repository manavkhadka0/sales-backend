from django.db import transaction

from logistics.models import OrderChangeLog
from ydm.services.ydm_service import push_order_to_ydm

STATUS_TO_LOGISTICS: dict[str, str] = {
    "Sent to YDM": "YDM",
    "Sent to Dash": "DASH",
    "Sent to Daraz": "Daraz",
    "Sent to PicknDrop": "PicknDrop",
    "Sent to Pathao": "Pathao",
}

NON_YDM_STATUSES: set[str] = {
    "Sent to Dash",
    "Returned By Dash",
    "Sent to Daraz",
    "Returned By Daraz",
    "Sent to PicknDrop",
    "Returned By PicknDrop",
    "Sent to Pathao",
    "Returned By Pathao",
}


def resolve_order_logistics_and_status(
    logistics,
    order_status,
    current_status,
    current_logistics=None,
):
    """
    Resolve conflicts and shortcuts between order logistics and order_status.

    Uses current_logistics when provided so an unchanged default logistics
    (such as "YDM") does not override an explicit status change (such as
    "Delivered" or "Sent to Daraz"), and changing logistics to "YDM"
    overrides an old status (such as "Sent to Daraz").
    """
    req_logistics = logistics or None
    req_status = order_status or None

    resolved_logistics = (
        req_logistics if req_logistics is not None else current_logistics
    )
    resolved_status = req_status if req_status is not None else current_status

    status_explicitly_changed = (
        req_status is not None and req_status != current_status
    )

    if status_explicitly_changed:
        if req_status in STATUS_TO_LOGISTICS:
            resolved_logistics = STATUS_TO_LOGISTICS[req_status]
    elif req_logistics is not None:
        logistics_changed = (
            current_logistics is None or req_logistics != current_logistics
        )
        if req_logistics == "YDM" and (req_status is None or logistics_changed):
            resolved_status = "Sent to YDM"
        elif (
            req_logistics == "DASH"
            and current_status == "Sent to YDM"
            and (req_status is None or logistics_changed)
        ):
            resolved_status = "Pending"

    if resolved_status in STATUS_TO_LOGISTICS and (
        req_status in STATUS_TO_LOGISTICS or resolved_status == "Sent to YDM"
    ):
        resolved_logistics = STATUS_TO_LOGISTICS[resolved_status]

    return resolved_logistics, resolved_status


def sync_order_to_ydm_if_needed(order, previous_status, previous_logistics) -> bool:
    """
    Push an order to YDM when transitioning to "Sent to YDM", unless it has
    already been sent to YDM previously (recorded in OrderChangeLog).

    When an order comes from another logistics provider (e.g. Daraz) or still
    carries a Daraz package_code, stale tracking_code and package_code values
    are cleared so Daraz identifiers do not remain on the YDM order.

    Returns True if a YDM push was executed, False otherwise.
    """
    if order.order_status != "Sent to YDM" or order.logistics != "YDM":
        return False

    coming_from_other_logistics = (
        (previous_logistics is not None and previous_logistics != "YDM")
        or previous_status in NON_YDM_STATUSES
        or bool(order.package_code)
    )

    already_sent_to_ydm = OrderChangeLog.objects.filter(
        order=order, new_status="Sent to YDM"
    ).exists()

    if already_sent_to_ydm:
        if coming_from_other_logistics:
            order.tracking_code = None
            order.package_code = None
            order.save(update_fields=["tracking_code", "package_code"])
        return False

    if previous_status == "Sent to YDM" and not coming_from_other_logistics:
        return False

    with transaction.atomic():
        if coming_from_other_logistics:
            order.tracking_code = None
            order.package_code = None
            order.save(update_fields=["tracking_code", "package_code"])

        push_order_to_ydm(order)

    return True
