from datetime import date, datetime, timedelta
from functools import reduce
from operator import or_
from typing import Any, Dict, List, Optional, Tuple

from django.db.models import DateField, Prefetch, Q, QuerySet
from django.db.models.functions import Cast, Coalesce
from django.utils import timezone

from sales.models import Order, OrderProduct

TARGET_FRANCHISES = ("bhaktapur", "sankhamul", "jhamsikhel")

# Dharan, Itahari, and nearby eastern corridor locations
EASTERN_LOCATION_KEYWORDS = (
    "dharan",
    "itahari",
    "biratnagar",
    "inaruwa",
    "biratchowk",
    "birat chowk",
    "tarahara",
    "khanar",
    "dukhubari",
    "dukhabari",
    "chatara",
    "belbari",
    "pathari",
    "urlabari",
    "damak",
    "letang",
    "kerabari",
    "dhankuta",
    "bhedetar",
    "birtamod",
    "sunsari",
    "morang",
    "duhabi",
    "jhumka",
    "gothgaun",
    "gothgaon",
    "mangalbare",
    "hasandaha",
    "rangeli",
)


def get_eastern_franchise_orders_base_queryset() -> QuerySet:
    """Optimized base queryset with related objects eager-loaded."""
    return (
        Order.objects.select_related("location", "franchise", "sales_person")
        .prefetch_related(
            Prefetch(
                "order_products",
                queryset=OrderProduct.objects.select_related("product__product"),
            )
        )
        .order_by("-date", "-created_at", "-id")
    )


def _parse_date(date_val: Any) -> Optional[date]:
    if not date_val:
        return None
    if isinstance(date_val, date) and not isinstance(date_val, datetime):
        return date_val
    if isinstance(date_val, datetime):
        return date_val.date()
    try:
        return datetime.strptime(str(date_val).strip(), "%Y-%m-%d").date()
    except (ValueError, TypeError):
        return None


def _three_months_ago_cutoff() -> date:
    """Date exactly ~3 months ago. Orders on/after this day are excluded."""
    return timezone.localdate() - timedelta(days=90)


def _build_franchise_q() -> Q:
    return reduce(
        or_,
        [Q(franchise__name__icontains=name) for name in TARGET_FRANCHISES],
    )


def _build_location_q(keywords: Tuple[str, ...] = EASTERN_LOCATION_KEYWORDS) -> Q:
    clauses = []
    for keyword in keywords:
        clauses.extend([
            Q(location__name__icontains=keyword),
            Q(city__icontains=keyword),
            Q(delivery_address__icontains=keyword),
            Q(landmark__icontains=keyword),
        ])
    return reduce(or_, clauses)


def get_eastern_franchise_orders(
    params: Optional[Dict[str, Any]] = None,
) -> Tuple[List[Order], Optional[date], date]:
    """
    Returns orders from Bhaktapur, Sankhamul, and Jhamsikhel franchises
    where delivery location matches Dharan, Itahari, or nearby areas.

    Date range is always from the earliest order up to (but not including)
    3 months ago — the last 3 months of data are excluded.

    Optional query params:
        - start_date / date_from (YYYY-MM-DD) — narrow from the start
        - order_status
    """
    data = params.copy() if params else {}

    start_date = _parse_date(data.get("start_date") or data.get("date_from"))
    cutoff_date = _three_months_ago_cutoff()
    # End of included range = day before cutoff (last included day)
    end_date = cutoff_date - timedelta(days=1)
    order_status = (data.get("order_status") or "").strip()

    qs = get_eastern_franchise_orders_base_queryset()
    qs = qs.filter(_build_franchise_q()).filter(_build_location_q())

    # Effective order date = order.date if set, otherwise created_at date
    qs = qs.annotate(
        effective_date=Coalesce(
            "date",
            Cast("created_at", DateField()),
        )
    ).filter(effective_date__lt=cutoff_date)

    if start_date:
        qs = qs.filter(effective_date__gte=start_date)

    if order_status:
        qs = qs.filter(order_status__iexact=order_status)

    qs = qs.distinct()

    orders: List[Order] = []
    for order in qs:
        products = []
        for item in order.order_products.all():
            if not item.product or not item.product.product:
                continue
            products.append(f"{item.quantity or 0}x {item.product.product.name}")

        order.annotated_all_items = ", ".join(products) if products else ""

        if order.date:
            order.annotated_purchase_date = order.date.strftime("%Y-%m-%d")
        elif order.created_at:
            order.annotated_purchase_date = timezone.localtime(order.created_at).strftime(
                "%Y-%m-%d"
            )
        else:
            order.annotated_purchase_date = ""

        order.annotated_location_name = (
            order.location.name
            if order.location
            else (order.city or order.delivery_address or "N/A")
        )
        order.annotated_franchise_name = (
            order.franchise.name.strip()
            if (order.franchise and order.franchise.name)
            else "Direct / Unassigned"
        )
        orders.append(order)

    return orders, start_date, end_date
