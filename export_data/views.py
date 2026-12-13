import csv
import io
from collections import defaultdict
from datetime import datetime, timedelta

import openpyxl
from django.db.models import Count, Prefetch, Q, Sum
from django.http import HttpResponse, StreamingHttpResponse
from django.utils import timezone
from django_filters import rest_framework as django_filters
from openpyxl.styles import Alignment, Font, PatternFill
from rest_framework import generics, status
from rest_framework.decorators import api_view
from rest_framework.permissions import AllowAny, IsAuthenticated
from rest_framework.response import Response
from rest_framework.views import APIView

from account.models import CustomUser, Franchise
from sales.models import Order, OrderProduct

from .filters import OrderCSVExportFilter
from .selectors import get_bulk_oil_orders, get_eastern_franchise_orders
from .serializers import OrderSelectedExportSerializer
from .services import (
    BulkOilExportService,
    EasternFranchiseExportService,
    OrderExportService,
)


def _orders_have_bill_no(orders):
    """True when at least one order has a non-empty bill number."""
    if isinstance(orders, (list, tuple)):
        return any((getattr(order, "bill_no", None) or "").strip() for order in orders)
    return orders.exclude(Q(bill_no__isnull=True) | Q(bill_no="")).exists()


# Create your views here.


class OrderCSVExportView(generics.GenericAPIView):
    permission_classes = [IsAuthenticated]

    def get(self, request):
        # Get orders based on user role
        user = request.user
        logistics = request.query_params.get("logistics")

        if user.role == "SuperAdmin":
            orders = Order.objects.filter(factory=user.factory)
        elif user.role == "Distributor":
            franchises = Franchise.objects.filter(distributor=user.distributor)
            orders = Order.objects.filter(franchise__in=franchises)
        elif user.role == "Franchise":
            orders = Order.objects.filter(
                franchise=user.franchise, order_status="Processing"
            ).order_by("-id")
        elif user.role == "Packaging":
            orders = Order.objects.filter(
                franchise=user.franchise, order_status="Processing"
            ).order_by("-id")
        else:
            return Response(
                {"error": "Unauthorized to export orders"},
                status=status.HTTP_403_FORBIDDEN,
            )
        if logistics:
            orders = orders.filter(logistics=logistics)
        orders = orders.exclude(payment_method="Office Visit")

        if not orders.exists():
            return Response(
                {"error": "No orders found to export"}, status=status.HTTP_404_NOT_FOUND
            )

        try:
            # Create the HttpResponse object with CSV header
            response = HttpResponse(content_type="text/csv")
            response["Content-Disposition"] = 'attachment; filename="orders.csv"'

            # Create CSV writer
            writer = csv.writer(response)

            include_bill_no = _orders_have_bill_no(orders)
            headers = [
                "Customer Name",
                "Contact Number",
                "Alternative Number",
                "Location",
                "Customer Landmark",
                "Address",
                "Customer Order ID",
                "Product Name",
                "Product Price",
                "Payment Type",
                "Client Note",
            ]
            if include_bill_no:
                headers.append("Bill No")
            writer.writerow(headers)

            # Write data rows
            for order in orders:
                # Format products string as requested
                products = OrderProduct.objects.filter(order=order)
                products_str = ",".join([
                    f"{p.quantity}-{p.product.product.name}" for p in products
                ])

                # Calculate product price
                product_price = order.total_amount
                if order.prepaid_amount:
                    product_price = order.total_amount - order.prepaid_amount

                # Determine payment type
                payment_type = (
                    "pre-paid"
                    if order.prepaid_amount
                    and (order.total_amount - order.prepaid_amount) == 0
                    else "cashOnDelivery"
                )
                address_parts = []
                if getattr(order, "delivery_address", None):
                    address_parts.append(order.delivery_address)
                if getattr(order, "city", None):
                    address_parts.append(order.city)
                full_address = ", ".join(address_parts)

                row = [
                    order.full_name,  # Customer Name
                    order.phone_number,  # Contact Number
                    order.alternate_phone_number or "",  # Alternative Number
                    order.location.name if order.location else "",
                    "",
                    full_address,  # Address
                    "",
                    products_str,  # Product Name
                    product_price,  # Product Price
                    payment_type,  # Payment Type
                    order.remarks or "",  # Client Note
                ]
                if include_bill_no:
                    row.append((order.bill_no or "").strip())
                writer.writerow(row)

            # After successful export, update all processed orders to "Sent to Dash"
            orders.update(order_status="Sent to Dash")

            return response

        except Exception as e:
            return Response(
                {"error": f"Failed to export orders: {str(e)}"},
                status=status.HTTP_500_INTERNAL_SERVER_ERROR,
            )


class SalesPersonOrderCSVExportView(generics.GenericAPIView):
    # permission_classes = [IsAuthenticated]

    def get(self, request, phone_number):
        excluded_statuses = [
            "Cancelled",
            "Returned By Customer",
            "Returned By Dash",
            "Return Pending",
            "Returned By PicknDrop",
            "Returned By YDM",
            "Returned By Daraz",
        ]

        # Get date range from query parameters
        start_date = request.query_params.get("date")
        end_date = request.query_params.get("end_date")

        if not start_date or not end_date:
            return Response(
                {"error": "Both start_date and end_date are required"},
                status=status.HTTP_400_BAD_REQUEST,
            )

        try:
            # Convert string dates to datetime objects
            start_date = datetime.strptime(start_date, "%Y-%m-%d").date()
            end_date = datetime.strptime(end_date, "%Y-%m-%d").date()
        except ValueError:
            return Response(
                {"error": "Invalid date format. Use YYYY-MM-DD"},
                status=status.HTTP_400_BAD_REQUEST,
            )

        # Get sales person by phone number
        try:
            salesperson = CustomUser.objects.get(
                phone_number=phone_number, role__in=["SalesPerson", "Franchise"]
            )
        except CustomUser.DoesNotExist:
            return Response(
                {"error": "Sales person not found"}, status=status.HTTP_404_NOT_FOUND
            )

        # Get orders for the sales person within date range
        orders = Order.objects.filter(
            sales_person=salesperson,
            created_at__date__gte=start_date,
            created_at__date__lte=end_date,
        ).order_by("-id")

        if not orders.exists():
            return Response(
                {"error": "No orders found to export"}, status=status.HTTP_404_NOT_FOUND
            )

        try:
            # Create the HttpResponse object with CSV header
            response = HttpResponse(content_type="text/csv")
            response["Content-Disposition"] = 'attachment; filename="orders.csv"'

            # Create CSV writer
            writer = csv.writer(response)

            include_bill_no = _orders_have_bill_no(orders)
            headers = [
                "Date",
                "Customer Name",
                "Contact Number",
                "Alternative Number",
                "Address",
                "Product Name",
                "Product Price",
                "Payment Type",
                "Order Status",
                "Remarks",
            ]
            if include_bill_no:
                headers.append("Bill No")
            writer.writerow(headers)

            # Initialize summary variables
            total_orders = 0
            total_amount = 0
            total_cancelled_orders = 0
            total_cancelled_amount = 0
            overall_orders = 0
            overall_amount = 0

            # Write data rows
            for order in orders:
                # Format products string as requested
                products = OrderProduct.objects.filter(order=order)
                products_str = ",".join([
                    f"{p.quantity}-{p.product.product.name}" for p in products
                ])

                # Calculate product price
                product_price = order.total_amount

                overall_orders += 1
                overall_amount += product_price

                # Update summary statistics
                if order.order_status not in excluded_statuses:
                    total_orders += 1
                    total_amount += product_price

                if order.order_status in excluded_statuses:
                    total_cancelled_orders += 1
                    total_cancelled_amount += product_price

                row = [
                    timezone.localtime(order.created_at).strftime("%Y-%m-%d %H:%M:%S"),
                    order.full_name,  # Customer Name
                    order.phone_number,  # Contact Number
                    order.alternate_phone_number or "",  # Alternative Number
                    order.delivery_address,  # Address
                    products_str,  # Product Name
                    # Product Price
                    f"{product_price}",
                    order.payment_method
                    +
                    # Payment Type
                    (f" ({order.prepaid_amount})" if order.prepaid_amount else ""),
                    order.order_status,
                    order.remarks or "",  # Client Note
                ]
                if include_bill_no:
                    row.append((order.bill_no or "").strip())
                writer.writerow(row)

            # Add summary statistics
            writer.writerow([])  # Empty row for spacing
            writer.writerow(["Summary Statistics"])
            writer.writerow(["Overall Orders", overall_orders])
            writer.writerow(["Overall Amount", overall_amount])
            writer.writerow(["Total Orders", total_orders])
            writer.writerow(["Total Amount", total_amount])
            writer.writerow(["Total Cancelled Orders", total_cancelled_orders])
            writer.writerow(["Total Cancelled Amount", total_cancelled_amount])

            return response

        except Exception as e:
            return Response(
                {"error": f"Failed to export orders: {str(e)}"},
                status=status.HTTP_500_INTERNAL_SERVER_ERROR,
            )


class SalesSummaryExportView(APIView):
    """
    Exports sales summary for a given date range.
    Query params: start_date, end_date (YYYY-MM-DD)
    """

    permission_classes = [IsAuthenticated]

    def get(self, request):
        user = request.user
        start_date = request.query_params.get("start_date")
        end_date = request.query_params.get("end_date")

        if not start_date or not end_date:
            return Response(
                {"error": "start_date and end_date are required in YYYY-MM-DD format."},
                status=status.HTTP_400_BAD_REQUEST,
            )

        try:
            start_date_obj = datetime.strptime(start_date, "%Y-%m-%d").date()
            end_date_obj = datetime.strptime(end_date, "%Y-%m-%d").date()
        except ValueError:
            return Response(
                {"error": "Invalid date format. Use YYYY-MM-DD."},
                status=status.HTTP_400_BAD_REQUEST,
            )

        # Define cancelled statuses
        cancelled_statuses = [
            "Cancelled",
            "Returned By Customer",
            "Returned By Dash",
            "Return Pending",
            "Returned By PicknDrop",
            "Returned By YDM",
            "Returned By Daraz",
        ]

        # Filter orders in date range

        orders = Order.objects.filter(
            created_at__date__gte=start_date_obj, created_at__date__lte=end_date_obj
        )
        if (
            hasattr(user, "role")
            and user.role == "Franchise"
            and hasattr(user, "franchise")
            and user.franchise
        ):
            orders = orders.filter(franchise=user.franchise)

        # Total orders and amount (do NOT exclude cancelled)
        total_orders = orders.count()
        total_amount = orders.aggregate(total=Sum("total_amount"))["total"] or 0

        # Cancelled orders and amount
        total_cancelled_orders = orders.filter(
            order_status__in=cancelled_statuses
        ).count()
        total_cancelled_amount = (
            orders.filter(order_status__in=cancelled_statuses).aggregate(
                total=Sum("total_amount")
            )["total"]
            or 0
        )

        # Gross orders/amount
        gross_orders = total_orders - total_cancelled_orders
        gross_amount = float(total_amount) - float(total_cancelled_amount)

        # Product-wise sales (non-cancelled)
        product_sales = (
            OrderProduct.objects
            .filter(order__in=orders.exclude(order_status__in=cancelled_statuses))
            .values("product__product__id", "product__product__name")
            .annotate(quantity_sold=Sum("quantity"))
            .order_by("-quantity_sold")
        )

        # Product-wise cancelled sales
        cancelled_product_sales = (
            OrderProduct.objects
            .filter(order__in=orders.filter(order_status__in=cancelled_statuses))
            .values("product__product__id", "product__product__name")
            .annotate(quantity_cancelled=Sum("quantity"))
            .order_by("-quantity_cancelled")
        )

        try:
            response = HttpResponse(content_type="text/csv")
            response["Content-Disposition"] = (
                f'attachment; filename="sales_summary_{start_date}_to_{end_date}.csv"'
            )
            writer = csv.writer(response)

            writer.writerow(["SALES SUMMARY REPORT"])
            writer.writerow([f"Date Range: {start_date} to {end_date}"])
            writer.writerow([
                f"Generated On: {timezone.localtime().strftime('%Y-%m-%d %H:%M:%S')}"
            ])
            writer.writerow([])

            # Report Title and Date Range
            # 1. Write Order Data Table
            writer.writerow(["ORDER DETAILS"])
            include_bill_no = _orders_have_bill_no(orders)
            order_headers = [
                "Date",
                "Customer Name",
                "Contact Number",
                "Alternative Number",
                "Location",
                "Customer Landmark",
                "Address",
                "Customer Order ID",
                "Product Name",
                "Product Price",
                "Payment Type",
                "Order Status",
                "Client Note",
            ]
            if include_bill_no:
                order_headers.append("Bill No")
            writer.writerow(order_headers)

            for order in orders:
                products = OrderProduct.objects.filter(order=order)
                products_str = ", ".join([
                    f"{p.quantity}-{p.product.product.name}" for p in products
                ])
                product_price = order.total_amount
                payment_type = (
                    "pre-paid"
                    if order.prepaid_amount
                    and (order.total_amount - order.prepaid_amount) == 0
                    else "cashOnDelivery"
                )
                address_parts = []
                if getattr(order, "delivery_address", None):
                    address_parts.append(order.delivery_address)
                if getattr(order, "city", None):
                    address_parts.append(order.city)
                full_address = ", ".join(address_parts)

                row = [
                    timezone.localtime(order.created_at).strftime("%Y-%m-%d %H:%M:%S"),
                    order.full_name,
                    order.phone_number,
                    order.alternate_phone_number or "",
                    order.location.name if getattr(order, "location", None) else "",
                    getattr(order, "landmark", ""),
                    full_address,
                    "",
                    products_str,
                    product_price,
                    payment_type,
                    order.order_status,
                    order.remarks or "",
                ]
                if include_bill_no:
                    row.append((order.bill_no or "").strip())
                writer.writerow(row)

            # 2. Blank row before summary
            writer.writerow([])

            # Summary Metrics Section
            writer.writerow(["SUMMARY METRICS"])
            writer.writerow(["Metric", "Value"])
            summary_rows = [
                ("Total Orders", total_orders),
                ("Total Cancelled Orders", total_cancelled_orders),
                ("Gross Orders", gross_orders),
                ("Total Amount", float(total_amount)),
                ("Total Cancelled Amount", float(total_cancelled_amount)),
                ("Gross Amount", gross_amount),
            ]
            for metric, value in summary_rows:
                writer.writerow([metric, value])
            writer.writerow([])  # Blank row after summary

            # Product Sold Table
            writer.writerow(["PRODUCTS SOLD"])
            writer.writerow(["Product Name", "Quantity Sold"])
            for p in product_sales:
                writer.writerow([p["product__product__name"], p["quantity_sold"]])
            if not product_sales:
                writer.writerow(["-", 0])
            writer.writerow([])  # Blank row

            # Product Cancelled Table
            writer.writerow(["PRODUCTS CANCELLED"])
            writer.writerow(["Product Name", "Quantity Cancelled"])
            for p in cancelled_product_sales:
                writer.writerow([p["product__product__name"], p["quantity_cancelled"]])
            if not cancelled_product_sales:
                writer.writerow(["-", 0])
            writer.writerow([])  # Final blank row

            return response
        except Exception as e:
            return Response(
                {"error": f"Failed to export sales summary: {str(e)}"},
                status=status.HTTP_500_INTERNAL_SERVER_ERROR,
            )


class PackagingSentToDashSummaryCSVView(APIView):
    permission_classes = [IsAuthenticated]

    def get(self, request):
        user = request.user
        if getattr(user, "role", None) != "Packaging":
            return Response(
                {"error": "Only Packaging role can access this endpoint."}, status=403
            )

        date_str = request.query_params.get("date")
        if not date_str:
            return Response(
                {"error": "date is required in YYYY-MM-DD format."}, status=400
            )

        try:
            date_obj = datetime.strptime(date_str, "%Y-%m-%d").date()
        except ValueError:
            return Response(
                {"error": "Invalid date format. Use YYYY-MM-DD."}, status=400
            )

        orders = Order.objects.filter(
            franchise=user.franchise,
            order_status="Sent to Dash",
            created_at__date=date_obj,
        )

        total_amount = orders.aggregate(total=Sum("total_amount"))["total"] or 0
        total_orders = orders.count()

        product_sales = (
            OrderProduct.objects
            .filter(order__in=orders)
            .values("product__product__name")
            .annotate(quantity_sold=Sum("quantity"))
            .order_by("-quantity_sold")
        )

        # Prepare CSV response
        response = HttpResponse(content_type="text/csv")
        response["Content-Disposition"] = (
            f'attachment; filename="packaging_sent_to_dash_summary_{date_str}.csv"'
        )
        writer = csv.writer(response)
        writer.writerow(["Date", date_str])
        writer.writerow([])

        # Write summary section
        writer.writerow(["Total Amount", float(total_amount)])
        writer.writerow(["Total Orders", total_orders])
        writer.writerow([])  # Blank row

        # 1. Write Order Data Table
        writer.writerow(["ORDER DETAILS"])
        include_bill_no = _orders_have_bill_no(orders)
        order_headers = [
            "Date",
            "Customer Name",
            "Contact Number",
            "Alternative Number",
            "Location",
            "Customer Landmark",
            "Address",
            "Product Name",
            "Product Price",
            "Payment Type",
            "Order Status",
            "Dash Delivery Charge",
        ]
        if include_bill_no:
            order_headers.append("Bill No")
        writer.writerow(order_headers)

        for order in orders:
            products = OrderProduct.objects.filter(order=order)
            products_str = ", ".join([
                f"{p.quantity}-{p.product.product.name}" for p in products
            ])
            product_price = order.total_amount
            payment_type = (
                "pre-paid"
                if order.prepaid_amount
                and (order.total_amount - order.prepaid_amount) == 0
                else "cashOnDelivery"
            )
            address_parts = []
            if getattr(order, "delivery_address", None):
                address_parts.append(order.delivery_address)
            if getattr(order, "city", None):
                address_parts.append(order.city)
            full_address = ", ".join(address_parts)

            row = [
                timezone.localtime(order.created_at).strftime("%Y-%m-%d %H:%M:%S"),
                order.full_name,
                order.phone_number,
                order.alternate_phone_number or "",
                order.location.name if getattr(order, "location", None) else "",
                getattr(order, "landmark", ""),
                full_address,
                products_str,
                product_price,
                payment_type,
                order.order_status,
                "",
            ]
            if include_bill_no:
                row.append((order.bill_no or "").strip())
            writer.writerow(row)

        # 2. Blank row before summary
        writer.writerow([])

        # Write product breakdown section
        product_names = [p["product__product__name"] for p in product_sales]
        quantities = [p["quantity_sold"] for p in product_sales]

        if product_names:
            writer.writerow(product_names)
            writer.writerow(quantities)
        else:
            writer.writerow(["No Products"])
            writer.writerow(["0"])

        return response


class CustomOrderFilter(django_filters.FilterSet):
    """Filtered Order API with specific filters"""

    # Date range filters
    date_from = django_filters.DateFilter(
        field_name="created_at__date",
        lookup_expr="gte",
        help_text="Filter orders from this date (YYYY-MM-DD)",
    )
    date_to = django_filters.DateFilter(
        field_name="created_at__date",
        lookup_expr="lte",
        help_text="Filter orders up to this date (YYYY-MM-DD)",
    )

    # Order date range filters
    order_date_from = django_filters.DateFilter(
        field_name="date",
        lookup_expr="gte",
        help_text="Filter by order date from (YYYY-MM-DD)",
    )
    order_date_to = django_filters.DateFilter(
        field_name="date",
        lookup_expr="lte",
        help_text="Filter by order date up to (YYYY-MM-DD)",
    )

    # Franchise filter
    franchise = django_filters.ModelChoiceFilter(
        queryset=Franchise.objects.all(), help_text="Filter by franchise ID"
    )

    # Total amount range filters
    total_amount_min = django_filters.NumberFilter(
        field_name="total_amount", lookup_expr="gte", help_text="Minimum total amount"
    )
    total_amount_max = django_filters.NumberFilter(
        field_name="total_amount", lookup_expr="lte", help_text="Maximum total amount"
    )

    # Product count range filters
    products_count_min = django_filters.NumberFilter(
        method="filter_products_count_min",
        help_text="Minimum number of products in order",
    )
    products_count_max = django_filters.NumberFilter(
        method="filter_products_count_max",
        help_text="Maximum number of products in order",
    )

    # More than 3 products filter
    more_than_3_products = django_filters.BooleanFilter(
        method="filter_more_than_3_products",
        help_text="Filter orders with more than 3 products (true/false)",
    )

    # Multiple orders by same customer
    multiple_orders_customer = django_filters.BooleanFilter(
        method="filter_multiple_orders_customer",
        help_text="Filter customers with multiple orders (true/false)",
    )

    oil_bottle_total_min = django_filters.NumberFilter(
        method="filter_oil_bottle_total_min",
        help_text='Minimum total quantity of items with name containing "oil bottle"',
    )
    oil_bottle_only = django_filters.BooleanFilter(
        method="filter_oil_bottle_only",
        help_text='Filter orders containing only items with name containing "oil bottle" (true/false)',
    )

    # Salesperson phone number filter
    salesperson = django_filters.CharFilter(
        field_name="sales_person__phone_number",
        lookup_expr="icontains",
        help_text="Filter orders by salesperson phone number (partial match supported)",
    )

    # Salesperson ID filter
    sales_person = django_filters.ModelChoiceFilter(
        queryset=CustomUser.objects.all(),
        field_name="sales_person",
        help_text="Filter orders by salesperson ID",
    )

    # Order status filter
    order_status = django_filters.ChoiceFilter(
        choices=Order.ORDER_STATUS_CHOICES,
        field_name="order_status",
        help_text="Filter orders by order status",
    )

    # Payment method filter
    payment_method = django_filters.ChoiceFilter(
        choices=Order.PAYMENT_CHOICES,
        field_name="payment_method",
        help_text="Filter orders by payment method",
    )

    # Delivery type filter
    delivery_type = django_filters.ChoiceFilter(
        choices=Order.DELIVERY_ADDRESS_CHOICES,
        field_name="delivery_type",
        help_text="Filter orders by delivery type",
    )

    # Logistics filter
    logistics = django_filters.ChoiceFilter(
        choices=Order.LOGISTICS_CHOICES,
        field_name="logistics",
        help_text="Filter orders by logistics provider",
    )

    class Meta:
        model = Order
        fields = []

    def filter_products_count_min(self, queryset, name, value):
        """Filter orders with minimum number of products"""
        if value is not None:
            return queryset.annotate(products_count=Count("order_products")).filter(
                products_count__gte=value
            )
        return queryset

    def filter_products_count_max(self, queryset, name, value):
        """Filter orders with maximum number of products"""
        if value is not None:
            return queryset.annotate(products_count=Count("order_products")).filter(
                products_count__lte=value
            )
        return queryset

    def filter_more_than_3_products(self, queryset, name, value):
        if value:
            # Simple approach: get orders where total quantity > 3
            order_ids = []
            for order in queryset:
                total_qty = sum(op.quantity for op in order.order_products.all())
                max_qty = (
                    max(op.quantity for op in order.order_products.all())
                    if order.order_products.exists()
                    else 0
                )

                if max_qty >= 3 or total_qty >= 3:
                    order_ids.append(order.id)

            return queryset.filter(id__in=order_ids)
        return queryset

    def filter_multiple_orders_customer(self, queryset, name, value):
        """Filter customers with multiple orders"""
        if value:
            # Get customers with multiple orders
            customers_with_multiple = (
                Order.objects
                .values("phone_number")
                .annotate(order_count=Count("id"))
                .filter(order_count__gt=1)
                .values_list("phone_number", flat=True)
            )
            return queryset.filter(phone_number__in=customers_with_multiple)
        return queryset

    def filter_oil_bottle_total_min(self, queryset, name, value):
        """Filter orders where total quantity of items with name containing 'oil bottle' is >= value"""
        if value is not None:
            annotated = queryset.annotate(
                oil_bottle_qty=Sum(
                    "order_products__quantity",
                    filter=Q(
                        order_products__product__product__name__icontains="oil bottle"
                    ),
                )
            )
            return annotated.filter(oil_bottle_qty__gte=value)
        return queryset

    def filter_oil_bottle_only(self, queryset, name, value):
        """If true, return orders that contain only items whose name contains 'oil bottle'."""
        if value:
            annotated = queryset.annotate(
                non_oil_item_count=Count(
                    "order_products",
                    filter=~Q(
                        order_products__product__product__name__icontains="oil bottle"
                    ),
                ),
                oil_bottle_qty=Sum(
                    "order_products__quantity",
                    filter=Q(
                        order_products__product__product__name__icontains="oil bottle"
                    ),
                ),
            )
            # Only oil-bottle items and at least one such item
            return annotated.filter(non_oil_item_count=0, oil_bottle_qty__gt=0)
        return queryset


PRODUCT_PRICE_MAP = {
    "baldness oil bottle": 2500,
    "hairfall oil bottle": 2500,
    "dandruff oil bottle": 2500,
    "yachu hair oil": 2500,
    "hair oil sachet": 990,
    "shampoo bottle": 1000,
    "shampoo sachet": 100,
    "yachu facewash": 300,
    "facewash": 300,
    "face wash": 300,
    "yachu body lotion": 900,
    "body lotion": 900,
    "yachu brightning cream": 990,
    "yachu brightening cream": 990,
    "brightning cream": 990,
    "brightening cream": 990,
}

OIL_TARGET_PRICES = [2500, 2250, 2200, 2150, 2050, 2000]
SHAMPOO_TARGET_PRICES = [1000, 900, 850, 830, 780]
OIL_SACHET_TARGET_PRICES = [990]
SHAMPOO_SACHET_TARGET_PRICES = [100]
FACEWASH_TARGET_PRICES = [300]
BODY_LOTION_TARGET_PRICES = [900]
BRIGHTENING_CREAM_TARGET_PRICES = [990]


def is_oil_bottle(product_name: str) -> bool:
    """Check if the product is an oil bottle (excludes sachets, shampoo, facewash, lotion, cream)."""
    if not product_name:
        return False
    name = product_name.lower().strip()
    if any(
        k in name
        for k in [
            "sachet",
            "shampoo",
            "facewash",
            "face wash",
            "lotion",
            "cream",
        ]
    ):
        return False
    if any(k in name for k in ["baldness", "hairfall", "dandruff", "oil", "yachu"]):
        return True
    return False


def is_shampoo_bottle(product_name: str) -> bool:
    """Check if the product is a shampoo bottle (excludes sachets)."""
    if not product_name:
        return False
    name = product_name.lower().strip()
    if "sachet" in name:
        return False
    return "shampoo" in name and "bottle" in name


def is_hair_oil_sachet(product_name: str) -> bool:
    """Check if the product is a hair oil sachet."""
    if not product_name:
        return False
    name = product_name.lower().strip()
    return "sachet" in name and "oil" in name


def is_shampoo_sachet(product_name: str) -> bool:
    """Check if the product is a shampoo sachet."""
    if not product_name:
        return False
    name = product_name.lower().strip()
    return "sachet" in name and "shampoo" in name


def is_facewash(product_name: str) -> bool:
    """Check if the product is a facewash."""
    if not product_name:
        return False
    name = product_name.lower().strip()
    return "facewash" in name or "face wash" in name


def is_body_lotion(product_name: str) -> bool:
    """Check if the product is a body lotion."""
    if not product_name:
        return False
    name = product_name.lower().strip()
    return "body lotion" in name or "lotion" in name


def is_brightening_cream(product_name: str) -> bool:
    """Check if the product is a brightening cream."""
    if not product_name:
        return False
    name = product_name.lower().strip()
    return "brightning" in name or "brightening" in name or "cream" in name


def match_target_price(
    price: float, target_prices: list, tolerance: float = 20.0
) -> int:
    """
    Match effective price to nearest target price if within tolerance (e.g. 20),
    otherwise return the rounded integer price.
    """
    p_round = int(round(price))
    if p_round in target_prices:
        return p_round
    closest = min(target_prices, key=lambda t: abs(t - price))
    if abs(closest - price) <= tolerance:
        return closest
    return p_round


def get_product_unit_price(product_name: str) -> float:
    """
    Get unit price based on product name mapping:
    - Baldness Oil Bottle / Hairfall Oil Bottle / Dandruff Oil Bottle / Yachu Hair Oil: 2500
    - Hair Oil Sachet: 990
    - Shampoo Bottle: 1000
    - Shampoo Sachet: 100
    - Yachu Facewash: 300
    - Yachu Body Lotion: 900
    - Yachu Brightening Cream: 990
    """
    if not product_name:
        return 0.0

    name_lower = product_name.lower().strip()
    for key, price in PRODUCT_PRICE_MAP.items():
        if key in name_lower:
            return float(price)

    # Fallback keyword checks for variations
    if "facewash" in name_lower or "face wash" in name_lower:
        return 300.0
    if "body lotion" in name_lower or "lotion" in name_lower:
        return 900.0
    if (
        "brightning" in name_lower
        or "brightening" in name_lower
        or "cream" in name_lower
    ):
        return 990.0
    if "sachet" in name_lower:
        if "shampoo" in name_lower:
            return 100.0
        if "oil" in name_lower:
            return 990.0
    if "shampoo" in name_lower and "bottle" in name_lower:
        return 1000.0
    if any(k in name_lower for k in ["baldness", "hairfall", "dandruff", "yachu"]):
        return 2500.0

    return 0.0


@api_view(["GET"])
def export_orders_csv_api(request):
    """
    Export filtered orders to CSV file (similar to SalesPersonOrderCSVExportView)

    Same filters as OrderListAPIView apply here
    """
    import csv

    # Get base queryset
    queryset = Order.objects.select_related(
        "franchise",
        "distributor",
        "factory",
        "sales_person",
        "location",
        "promo_code",
    ).prefetch_related("order_products__product__product")

    # Annotate with products count
    queryset = queryset.annotate(products_count=Count("order_products"))

    # Apply filters
    order_filter = CustomOrderFilter(request.GET, queryset=queryset)
    filtered_orders = order_filter.qs.order_by("-id")

    if not filtered_orders.exists():
        return Response(
            {"error": "No orders found to export"}, status=status.HTTP_404_NOT_FOUND
        )

    # Limit export to prevent memory issues
    max_export_limit = 10000
    if filtered_orders.count() > max_export_limit:
        return Response(
            {
                "error": f"Too many records to export. Limit is {max_export_limit} records."
            },
            status=status.HTTP_400_BAD_REQUEST,
        )

    try:
        # Create CSV response
        response = HttpResponse(content_type="text/csv")
        response["Content-Disposition"] = (
            f'attachment; filename="filtered_orders_{timezone.now().strftime("%Y%m%d_%H%M%S")}.csv"'
        )

        # Create CSV writer
        writer = csv.writer(response)

        # Write header row matching the existing format
        include_bill_no = _orders_have_bill_no(filtered_orders)
        headers = [
            "Date",
            "Customer Name",
            "Contact Number",
            "Alternative Number",
            "Address",
            "Product Name",
            "Product Price",
            "Delivery Charge",
            "Net Product Price",
            "Discount Amount",
            "Price Breakdown",
            "Payment Type",
            "Order Status",
            "Remarks",
        ]
        if include_bill_no:
            headers.append("Bill No")
        writer.writerow(headers)

        # Excluded statuses for summary calculations
        excluded_statuses = [
            "Cancelled",
            "Returned By Customer",
            "Returned By Dash",
            "Return Pending",
            "Returned By PicknDrop",
            "Returned By YDM",
            "Returned By Daraz",
        ]

        # Initialize summary variables
        total_orders = 0
        total_amount = 0
        total_discount_amount = 0
        total_delivery_charge = 0
        total_cancelled_orders = 0
        total_cancelled_amount = 0
        total_cancelled_discount_amount = 0
        overall_orders = 0
        overall_amount = 0
        overall_discount_amount = 0
        overall_delivery_charge = 0

        # Track bottle, sachet, facewash, body lotion, and brightening cream sales by price
        oil_sold_counts = defaultdict(int)
        oil_cancelled_counts = defaultdict(int)
        shampoo_sold_counts = defaultdict(int)
        shampoo_cancelled_counts = defaultdict(int)
        oil_sachet_sold_counts = defaultdict(int)
        oil_sachet_cancelled_counts = defaultdict(int)
        shampoo_sachet_sold_counts = defaultdict(int)
        shampoo_sachet_cancelled_counts = defaultdict(int)
        facewash_sold_counts = defaultdict(int)
        facewash_cancelled_counts = defaultdict(int)
        body_lotion_sold_counts = defaultdict(int)
        body_lotion_cancelled_counts = defaultdict(int)
        brightening_cream_sold_counts = defaultdict(int)
        brightening_cream_cancelled_counts = defaultdict(int)

        # Write data rows
        for order in filtered_orders:
            # Format products string using prefetched objects to avoid N+1 queries
            products = order.order_products.all()
            products_str = ",".join([
                f"{p.quantity}-{p.product.product.name}"
                for p in products
                if p.product and p.product.product
            ])

            # Calculate product price and net product amount (excluding delivery charge)
            product_price = float(order.total_amount)
            delivery_charge = float(order.delivery_charge or 0)
            net_product_amount = max(0.0, product_price - delivery_charge)

            # Calculate standard catalog price based on product unit price map
            standard_total = sum(
                (p.quantity or 0)
                * get_product_unit_price(
                    p.product.product.name if p.product and p.product.product else ""
                )
                for p in products
            )
            discount_amount = (
                max(0.0, standard_total - net_product_amount)
                if standard_total > 0
                else 0.0
            )

            overall_orders += 1
            overall_amount += product_price
            overall_discount_amount += discount_amount
            overall_delivery_charge += delivery_charge

            is_cancelled = order.order_status in excluded_statuses

            # Update summary statistics
            if not is_cancelled:
                total_orders += 1
                total_amount += product_price
                total_discount_amount += discount_amount
                total_delivery_charge += delivery_charge
            else:
                total_cancelled_orders += 1
                total_cancelled_amount += product_price
                total_cancelled_discount_amount += discount_amount

            # Check for offers: Buy 3 (or more) Hair Oils -> Get 1 Shampoo Bottle Free per 3 Hair Oils
            oil_bottle_qty = sum(
                (p.quantity or 0)
                for p in products
                if p.product
                and p.product.product
                and is_oil_bottle(p.product.product.name)
            )
            shampoo_bottle_qty = sum(
                (p.quantity or 0)
                for p in products
                if p.product
                and p.product.product
                and is_shampoo_bottle(p.product.product.name)
            )

            potential_free_shampoos = min(shampoo_bottle_qty, oil_bottle_qty // 3)
            remarks_lower = (order.remarks or "").lower()
            free_shampoos = 0
            if potential_free_shampoos > 0:
                if discount_amount >= (1000.0 * potential_free_shampoos - 50.0) or (
                    "free" in remarks_lower and "shampoo" in remarks_lower
                ):
                    free_shampoos = potential_free_shampoos
                elif discount_amount >= 900.0:
                    free_shampoos = min(
                        potential_free_shampoos, int(round(discount_amount / 1000.0))
                    )
            elif (
                shampoo_bottle_qty > 0
                and "free" in remarks_lower
                and "shampoo" in remarks_lower
                and discount_amount >= 900.0
            ):
                free_shampoos = min(
                    shampoo_bottle_qty, int(round(discount_amount / 1000.0))
                )

            # Deduct free shampoo value from standard total to determine price ratio for paid items
            standard_total_ex_free = max(0.0, standard_total - (free_shampoos * 1000.0))
            ratio = (
                min(1.0, net_product_amount / standard_total_ex_free)
                if standard_total_ex_free > 0
                else 0.0
            )

            remaining_free_shampoos = free_shampoos
            price_breakdown_items = []
            for p in products:
                qty = p.quantity or 0
                if qty <= 0:
                    continue
                p_name = (
                    p.product.product.name if p.product and p.product.product else ""
                )

                if is_shampoo_bottle(p_name):
                    line_free_qty = min(qty, remaining_free_shampoos)
                    line_paid_qty = qty - line_free_qty
                    remaining_free_shampoos -= line_free_qty

                    if line_free_qty > 0:
                        if is_cancelled:
                            shampoo_cancelled_counts["Free"] += line_free_qty
                        else:
                            shampoo_sold_counts["Free"] += line_free_qty
                        price_breakdown_items.append(f"{line_free_qty}-{p_name} (Free)")

                    if line_paid_qty > 0:
                        raw_price = get_product_unit_price(p_name) * ratio
                        matched_price = match_target_price(
                            raw_price, SHAMPOO_TARGET_PRICES
                        )
                        if is_cancelled:
                            shampoo_cancelled_counts[matched_price] += line_paid_qty
                        else:
                            shampoo_sold_counts[matched_price] += line_paid_qty
                        price_breakdown_items.append(
                            f"{line_paid_qty}-{p_name} @ {matched_price}"
                        )

                elif is_oil_bottle(p_name):
                    raw_price = get_product_unit_price(p_name) * ratio
                    matched_price = match_target_price(raw_price, OIL_TARGET_PRICES)
                    if is_cancelled:
                        oil_cancelled_counts[matched_price] += qty
                    else:
                        oil_sold_counts[matched_price] += qty
                    price_breakdown_items.append(f"{qty}-{p_name} @ {matched_price}")

                elif is_hair_oil_sachet(p_name):
                    raw_price = get_product_unit_price(p_name) * ratio
                    matched_price = match_target_price(
                        raw_price, OIL_SACHET_TARGET_PRICES, tolerance=15.0
                    )
                    if is_cancelled:
                        oil_sachet_cancelled_counts[matched_price] += qty
                    else:
                        oil_sachet_sold_counts[matched_price] += qty
                    price_breakdown_items.append(f"{qty}-{p_name} @ {matched_price}")

                elif is_shampoo_sachet(p_name):
                    raw_price = get_product_unit_price(p_name) * ratio
                    matched_price = match_target_price(
                        raw_price, SHAMPOO_SACHET_TARGET_PRICES, tolerance=5.0
                    )
                    if is_cancelled:
                        shampoo_sachet_cancelled_counts[matched_price] += qty
                    else:
                        shampoo_sachet_sold_counts[matched_price] += qty
                    price_breakdown_items.append(f"{qty}-{p_name} @ {matched_price}")

                elif is_facewash(p_name):
                    raw_price = get_product_unit_price(p_name) * ratio
                    matched_price = match_target_price(
                        raw_price, FACEWASH_TARGET_PRICES, tolerance=10.0
                    )
                    if is_cancelled:
                        facewash_cancelled_counts[matched_price] += qty
                    else:
                        facewash_sold_counts[matched_price] += qty
                    price_breakdown_items.append(f"{qty}-{p_name} @ {matched_price}")

                elif is_body_lotion(p_name):
                    raw_price = get_product_unit_price(p_name) * ratio
                    matched_price = match_target_price(
                        raw_price, BODY_LOTION_TARGET_PRICES, tolerance=15.0
                    )
                    if is_cancelled:
                        body_lotion_cancelled_counts[matched_price] += qty
                    else:
                        body_lotion_sold_counts[matched_price] += qty
                    price_breakdown_items.append(f"{qty}-{p_name} @ {matched_price}")

                elif is_brightening_cream(p_name):
                    raw_price = get_product_unit_price(p_name) * ratio
                    matched_price = match_target_price(
                        raw_price, BRIGHTENING_CREAM_TARGET_PRICES, tolerance=15.0
                    )
                    if is_cancelled:
                        brightening_cream_cancelled_counts[matched_price] += qty
                    else:
                        brightening_cream_sold_counts[matched_price] += qty
                    price_breakdown_items.append(f"{qty}-{p_name} @ {matched_price}")

                else:
                    raw_price = get_product_unit_price(p_name) * ratio
                    matched_price = int(round(raw_price))
                    price_breakdown_items.append(f"{qty}-{p_name} @ {matched_price}")

            price_breakdown_str = ", ".join(price_breakdown_items)

            # Format payment type with prepaid amount if exists
            payment_type = order.payment_method
            if order.prepaid_amount:
                payment_type += f" ({order.prepaid_amount})"

            row = [
                order.created_at.strftime("%Y-%m-%d %H:%M:%S")
                if order.created_at
                else "",  # Date
                order.full_name,  # Customer Name
                order.phone_number,  # Contact Number
                order.alternate_phone_number or "",  # Alternative Number
                order.delivery_address,  # Address
                products_str,  # Product Name
                f"{product_price:.2f}",  # Product Price
                f"{delivery_charge:.2f}",  # Delivery Charge
                f"{net_product_amount:.2f}",  # Net Product Price
                f"{discount_amount:.2f}",  # Discount Amount
                price_breakdown_str,  # Price Breakdown
                payment_type,  # Payment Type
                order.order_status,  # Order Status
                order.remarks or "",  # Remarks
            ]
            if include_bill_no:
                row.append((order.bill_no or "").strip())
            writer.writerow(row)

        # Add summary statistics at the end
        writer.writerow([])  # Empty row for spacing
        writer.writerow(["Summary Statistics"])
        writer.writerow(["Overall Orders", overall_orders])
        writer.writerow(["Overall Amount", f"{overall_amount:.2f}"])
        writer.writerow(["Overall Discount Amount", f"{overall_discount_amount:.2f}"])
        writer.writerow(["Overall Delivery Charge", f"{overall_delivery_charge:.2f}"])
        writer.writerow(["Total Orders", total_orders])
        writer.writerow(["Total Amount", f"{total_amount:.2f}"])
        writer.writerow(["Total Discount Amount", f"{total_discount_amount:.2f}"])
        writer.writerow(["Total Delivery Charge", f"{total_delivery_charge:.2f}"])
        writer.writerow(["Total Cancelled Orders", total_cancelled_orders])
        writer.writerow(["Total Cancelled Amount", f"{total_cancelled_amount:.2f}"])
        writer.writerow([
            "Total Cancelled Discount Amount",
            f"{total_cancelled_discount_amount:.2f}",
        ])

        # Add Oil Bottles Sold By Price section
        total_oil_sold = sum(oil_sold_counts.values())
        total_oil_cancelled = sum(oil_cancelled_counts.values())
        if (total_oil_sold + total_oil_cancelled) > 0:
            writer.writerow([])  # Empty row for spacing
            writer.writerow(["Oil Bottles Sold By Price"])
            writer.writerow([
                "Price",
                "Quantity Sold",
                "Quantity Cancelled",
                "Total Quantity",
            ])

            for price in [2250, 2200, 2150, 2050, 2000]:
                sold_qty = oil_sold_counts.get(price, 0)
                cancelled_qty = oil_cancelled_counts.get(price, 0)
                if sold_qty > 0 or cancelled_qty > 0:
                    writer.writerow([
                        price,
                        sold_qty,
                        cancelled_qty,
                        sold_qty + cancelled_qty,
                    ])

            std_oil_sold = oil_sold_counts.get(2500, 0)
            std_oil_cancelled = oil_cancelled_counts.get(2500, 0)
            if std_oil_sold > 0 or std_oil_cancelled > 0:
                writer.writerow([
                    "2500 (Standard)",
                    std_oil_sold,
                    std_oil_cancelled,
                    std_oil_sold + std_oil_cancelled,
                ])

            # Write any additional prices that appeared in orders, sorted descending by price
            extra_oil_prices = sorted(
                [
                    p
                    for p in set(oil_sold_counts.keys())
                    | set(oil_cancelled_counts.keys())
                    if p not in [2250, 2200, 2150, 2050, 2000, 2500, "Free"]
                ],
                reverse=True,
            )
            for price in extra_oil_prices:
                sold_qty = oil_sold_counts.get(price, 0)
                cancelled_qty = oil_cancelled_counts.get(price, 0)
                if sold_qty > 0 or cancelled_qty > 0:
                    writer.writerow([
                        price,
                        sold_qty,
                        cancelled_qty,
                        sold_qty + cancelled_qty,
                    ])

            free_oil_sold = oil_sold_counts.get("Free", 0)
            free_oil_cancelled = oil_cancelled_counts.get("Free", 0)
            if free_oil_sold > 0 or free_oil_cancelled > 0:
                writer.writerow([
                    "Free",
                    free_oil_sold,
                    free_oil_cancelled,
                    free_oil_sold + free_oil_cancelled,
                ])

            writer.writerow([
                "Total Oil Bottles",
                total_oil_sold,
                total_oil_cancelled,
                total_oil_sold + total_oil_cancelled,
            ])

        # Add Shampoo Bottles Sold By Price section
        total_shampoo_sold = sum(shampoo_sold_counts.values())
        total_shampoo_cancelled = sum(shampoo_cancelled_counts.values())
        if (total_shampoo_sold + total_shampoo_cancelled) > 0:
            writer.writerow([])  # Empty row for spacing
            writer.writerow(["Shampoo Bottles Sold By Price"])
            writer.writerow([
                "Price",
                "Quantity Sold",
                "Quantity Cancelled",
                "Total Quantity",
            ])

            for price in [900, 850, 830, 780]:
                sold_qty = shampoo_sold_counts.get(price, 0)
                cancelled_qty = shampoo_cancelled_counts.get(price, 0)
                if sold_qty > 0 or cancelled_qty > 0:
                    writer.writerow([
                        price,
                        sold_qty,
                        cancelled_qty,
                        sold_qty + cancelled_qty,
                    ])

            std_shampoo_sold = shampoo_sold_counts.get(1000, 0)
            std_shampoo_cancelled = shampoo_cancelled_counts.get(1000, 0)
            if std_shampoo_sold > 0 or std_shampoo_cancelled > 0:
                writer.writerow([
                    "1000 (Standard)",
                    std_shampoo_sold,
                    std_shampoo_cancelled,
                    std_shampoo_sold + std_shampoo_cancelled,
                ])

            free_shampoo_sold = shampoo_sold_counts.get("Free", 0)
            free_shampoo_cancelled = shampoo_cancelled_counts.get("Free", 0)
            if free_shampoo_sold > 0 or free_shampoo_cancelled > 0:
                writer.writerow([
                    "Free",
                    free_shampoo_sold,
                    free_shampoo_cancelled,
                    free_shampoo_sold + free_shampoo_cancelled,
                ])

            # Write any additional shampoo prices that appeared in orders, sorted descending by price
            extra_shampoo_prices = sorted(
                [
                    p
                    for p in set(shampoo_sold_counts.keys())
                    | set(shampoo_cancelled_counts.keys())
                    if p not in [900, 850, 830, 780, 1000, "Free"]
                ],
                reverse=True,
            )
            for price in extra_shampoo_prices:
                sold_qty = shampoo_sold_counts.get(price, 0)
                cancelled_qty = shampoo_cancelled_counts.get(price, 0)
                if sold_qty > 0 or cancelled_qty > 0:
                    writer.writerow([
                        price,
                        sold_qty,
                        cancelled_qty,
                        sold_qty + cancelled_qty,
                    ])

            writer.writerow([
                "Total Shampoo Bottles",
                total_shampoo_sold,
                total_shampoo_cancelled,
                total_shampoo_sold + total_shampoo_cancelled,
            ])

        # Add Hair Oil Sachets Sold By Price section
        total_oil_sachet_sold = sum(oil_sachet_sold_counts.values())
        total_oil_sachet_cancelled = sum(oil_sachet_cancelled_counts.values())
        if (total_oil_sachet_sold + total_oil_sachet_cancelled) > 0:
            writer.writerow([])  # Empty row for spacing
            writer.writerow(["Hair Oil Sachets Sold By Price"])
            writer.writerow([
                "Price",
                "Quantity Sold",
                "Quantity Cancelled",
                "Total Quantity",
            ])

            std_oil_sachet_sold = oil_sachet_sold_counts.get(990, 0)
            std_oil_sachet_cancelled = oil_sachet_cancelled_counts.get(990, 0)
            if std_oil_sachet_sold > 0 or std_oil_sachet_cancelled > 0:
                writer.writerow([
                    "990 (Standard)",
                    std_oil_sachet_sold,
                    std_oil_sachet_cancelled,
                    std_oil_sachet_sold + std_oil_sachet_cancelled,
                ])

            free_oil_sachet_sold = oil_sachet_sold_counts.get("Free", 0)
            free_oil_sachet_cancelled = oil_sachet_cancelled_counts.get("Free", 0)
            if free_oil_sachet_sold > 0 or free_oil_sachet_cancelled > 0:
                writer.writerow([
                    "Free",
                    free_oil_sachet_sold,
                    free_oil_sachet_cancelled,
                    free_oil_sachet_sold + free_oil_sachet_cancelled,
                ])

            extra_oil_sachet_prices = sorted(
                [
                    p
                    for p in set(oil_sachet_sold_counts.keys())
                    | set(oil_sachet_cancelled_counts.keys())
                    if p not in [990, "Free"]
                ],
                reverse=True,
            )
            for price in extra_oil_sachet_prices:
                sold_qty = oil_sachet_sold_counts.get(price, 0)
                cancelled_qty = oil_sachet_cancelled_counts.get(price, 0)
                if sold_qty > 0 or cancelled_qty > 0:
                    writer.writerow([
                        price,
                        sold_qty,
                        cancelled_qty,
                        sold_qty + cancelled_qty,
                    ])

            writer.writerow([
                "Total Hair Oil Sachets",
                total_oil_sachet_sold,
                total_oil_sachet_cancelled,
                total_oil_sachet_sold + total_oil_sachet_cancelled,
            ])

        # Add Shampoo Sachets Sold By Price section
        total_shampoo_sachet_sold = sum(shampoo_sachet_sold_counts.values())
        total_shampoo_sachet_cancelled = sum(shampoo_sachet_cancelled_counts.values())
        if (total_shampoo_sachet_sold + total_shampoo_sachet_cancelled) > 0:
            writer.writerow([])  # Empty row for spacing
            writer.writerow(["Shampoo Sachets Sold By Price"])
            writer.writerow([
                "Price",
                "Quantity Sold",
                "Quantity Cancelled",
                "Total Quantity",
            ])

            std_shampoo_sachet_sold = shampoo_sachet_sold_counts.get(100, 0)
            std_shampoo_sachet_cancelled = shampoo_sachet_cancelled_counts.get(100, 0)
            if std_shampoo_sachet_sold > 0 or std_shampoo_sachet_cancelled > 0:
                writer.writerow([
                    "100 (Standard)",
                    std_shampoo_sachet_sold,
                    std_shampoo_sachet_cancelled,
                    std_shampoo_sachet_sold + std_shampoo_sachet_cancelled,
                ])

            free_shampoo_sachet_sold = shampoo_sachet_sold_counts.get("Free", 0)
            free_shampoo_sachet_cancelled = shampoo_sachet_cancelled_counts.get(
                "Free", 0
            )
            if free_shampoo_sachet_sold > 0 or free_shampoo_sachet_cancelled > 0:
                writer.writerow([
                    "Free",
                    free_shampoo_sachet_sold,
                    free_shampoo_sachet_cancelled,
                    free_shampoo_sachet_sold + free_shampoo_sachet_cancelled,
                ])

            extra_shampoo_sachet_prices = sorted(
                [
                    p
                    for p in set(shampoo_sachet_sold_counts.keys())
                    | set(shampoo_sachet_cancelled_counts.keys())
                    if p not in [100, "Free"]
                ],
                reverse=True,
            )
            for price in extra_shampoo_sachet_prices:
                sold_qty = shampoo_sachet_sold_counts.get(price, 0)
                cancelled_qty = shampoo_sachet_cancelled_counts.get(price, 0)
                if sold_qty > 0 or cancelled_qty > 0:
                    writer.writerow([
                        price,
                        sold_qty,
                        cancelled_qty,
                        sold_qty + cancelled_qty,
                    ])

            writer.writerow([
                "Total Shampoo Sachets",
                total_shampoo_sachet_sold,
                total_shampoo_sachet_cancelled,
                total_shampoo_sachet_sold + total_shampoo_sachet_cancelled,
            ])

        # Add Yachu Facewash Sold By Price section
        total_facewash_sold = sum(facewash_sold_counts.values())
        total_facewash_cancelled = sum(facewash_cancelled_counts.values())
        if (total_facewash_sold + total_facewash_cancelled) > 0:
            writer.writerow([])  # Empty row for spacing
            writer.writerow(["Yachu Facewash Sold By Price"])
            writer.writerow([
                "Price",
                "Quantity Sold",
                "Quantity Cancelled",
                "Total Quantity",
            ])

            std_facewash_sold = facewash_sold_counts.get(300, 0)
            std_facewash_cancelled = facewash_cancelled_counts.get(300, 0)
            if std_facewash_sold > 0 or std_facewash_cancelled > 0:
                writer.writerow([
                    "300 (Standard)",
                    std_facewash_sold,
                    std_facewash_cancelled,
                    std_facewash_sold + std_facewash_cancelled,
                ])

            free_facewash_sold = facewash_sold_counts.get("Free", 0)
            free_facewash_cancelled = facewash_cancelled_counts.get("Free", 0)
            if free_facewash_sold > 0 or free_facewash_cancelled > 0:
                writer.writerow([
                    "Free",
                    free_facewash_sold,
                    free_facewash_cancelled,
                    free_facewash_sold + free_facewash_cancelled,
                ])

            extra_facewash_prices = sorted(
                [
                    p
                    for p in set(facewash_sold_counts.keys())
                    | set(facewash_cancelled_counts.keys())
                    if p not in [300, "Free"]
                ],
                reverse=True,
            )
            for price in extra_facewash_prices:
                sold_qty = facewash_sold_counts.get(price, 0)
                cancelled_qty = facewash_cancelled_counts.get(price, 0)
                if sold_qty > 0 or cancelled_qty > 0:
                    writer.writerow([
                        price,
                        sold_qty,
                        cancelled_qty,
                        sold_qty + cancelled_qty,
                    ])

            writer.writerow([
                "Total Yachu Facewash",
                total_facewash_sold,
                total_facewash_cancelled,
                total_facewash_sold + total_facewash_cancelled,
            ])

        # Add Yachu Body Lotion Sold By Price section
        total_body_lotion_sold = sum(body_lotion_sold_counts.values())
        total_body_lotion_cancelled = sum(body_lotion_cancelled_counts.values())
        if (total_body_lotion_sold + total_body_lotion_cancelled) > 0:
            writer.writerow([])  # Empty row for spacing
            writer.writerow(["Yachu Body Lotion Sold By Price"])
            writer.writerow([
                "Price",
                "Quantity Sold",
                "Quantity Cancelled",
                "Total Quantity",
            ])

            std_body_lotion_sold = body_lotion_sold_counts.get(900, 0)
            std_body_lotion_cancelled = body_lotion_cancelled_counts.get(900, 0)
            if std_body_lotion_sold > 0 or std_body_lotion_cancelled > 0:
                writer.writerow([
                    "900 (Standard)",
                    std_body_lotion_sold,
                    std_body_lotion_cancelled,
                    std_body_lotion_sold + std_body_lotion_cancelled,
                ])

            free_body_lotion_sold = body_lotion_sold_counts.get("Free", 0)
            free_body_lotion_cancelled = body_lotion_cancelled_counts.get("Free", 0)
            if free_body_lotion_sold > 0 or free_body_lotion_cancelled > 0:
                writer.writerow([
                    "Free",
                    free_body_lotion_sold,
                    free_body_lotion_cancelled,
                    free_body_lotion_sold + free_body_lotion_cancelled,
                ])

            extra_body_lotion_prices = sorted(
                [
                    p
                    for p in set(body_lotion_sold_counts.keys())
                    | set(body_lotion_cancelled_counts.keys())
                    if p not in [900, "Free"]
                ],
                reverse=True,
            )
            for price in extra_body_lotion_prices:
                sold_qty = body_lotion_sold_counts.get(price, 0)
                cancelled_qty = body_lotion_cancelled_counts.get(price, 0)
                if sold_qty > 0 or cancelled_qty > 0:
                    writer.writerow([
                        price,
                        sold_qty,
                        cancelled_qty,
                        sold_qty + cancelled_qty,
                    ])

            writer.writerow([
                "Total Yachu Body Lotion",
                total_body_lotion_sold,
                total_body_lotion_cancelled,
                total_body_lotion_sold + total_body_lotion_cancelled,
            ])

        # Add Yachu Brightening Cream Sold By Price section
        total_brightening_cream_sold = sum(brightening_cream_sold_counts.values())
        total_brightening_cream_cancelled = sum(
            brightening_cream_cancelled_counts.values()
        )
        if (total_brightening_cream_sold + total_brightening_cream_cancelled) > 0:
            writer.writerow([])  # Empty row for spacing
            writer.writerow(["Yachu Brightening Cream Sold By Price"])
            writer.writerow([
                "Price",
                "Quantity Sold",
                "Quantity Cancelled",
                "Total Quantity",
            ])

            std_brightening_cream_sold = brightening_cream_sold_counts.get(990, 0)
            std_brightening_cream_cancelled = brightening_cream_cancelled_counts.get(
                990, 0
            )
            if std_brightening_cream_sold > 0 or std_brightening_cream_cancelled > 0:
                writer.writerow([
                    "990 (Standard)",
                    std_brightening_cream_sold,
                    std_brightening_cream_cancelled,
                    std_brightening_cream_sold + std_brightening_cream_cancelled,
                ])

            free_brightening_cream_sold = brightening_cream_sold_counts.get("Free", 0)
            free_brightening_cream_cancelled = brightening_cream_cancelled_counts.get(
                "Free", 0
            )
            if free_brightening_cream_sold > 0 or free_brightening_cream_cancelled > 0:
                writer.writerow([
                    "Free",
                    free_brightening_cream_sold,
                    free_brightening_cream_cancelled,
                    free_brightening_cream_sold + free_brightening_cream_cancelled,
                ])

            extra_brightening_cream_prices = sorted(
                [
                    p
                    for p in set(brightening_cream_sold_counts.keys())
                    | set(brightening_cream_cancelled_counts.keys())
                    if p not in [990, "Free"]
                ],
                reverse=True,
            )
            for price in extra_brightening_cream_prices:
                sold_qty = brightening_cream_sold_counts.get(price, 0)
                cancelled_qty = brightening_cream_cancelled_counts.get(price, 0)
                if sold_qty > 0 or cancelled_qty > 0:
                    writer.writerow([
                        price,
                        sold_qty,
                        cancelled_qty,
                        sold_qty + cancelled_qty,
                    ])

            writer.writerow([
                "Total Yachu Brightening Cream",
                total_brightening_cream_sold,
                total_brightening_cream_cancelled,
                total_brightening_cream_sold + total_brightening_cream_cancelled,
            ])

        # Add applied filters information
        writer.writerow([])  # Empty row
        writer.writerow(["Applied Filters"])
        for key, value in request.GET.items():
            if value and key != "export":
                writer.writerow([key.replace("_", " ").title(), value])

        return response

    except Exception as e:
        return Response(
            {"error": f"Failed to export orders: {str(e)}"},
            status=status.HTTP_500_INTERNAL_SERVER_ERROR,
        )


class YachuFullOrderExportView(APIView):
    """
    Streams a full-data CSV of ALL orders where factory name contains "yachu".

    Each order occupies one row. Every unique product name gets its own
    column showing the quantity ordered (0 if not in that order).

    No filters are applied — the entire orders dataset for Yachu is exported.
    Uses StreamingHttpResponse + a Python generator so the whole result set
    is never held in memory at once — safe for 37 000+ rows.
    """

    # ---------- helpers ----------

    @staticmethod
    def _echo_row(writer_buffer, writer, row):
        """Write one CSV row and return the accumulated bytes, then reset."""
        writer.writerow(row)
        data = writer_buffer.getvalue()
        writer_buffer.truncate(0)
        writer_buffer.seek(0)
        return data

    # ---------- main ----------

    def get(self, request):
        base_qs = (
            Order.objects
            .filter(factory__name__icontains="yachu")
            .select_related(
                "franchise",
                "sales_person",
                "factory",
                "location",
            )
            .prefetch_related(
                Prefetch(
                    "order_products",
                    queryset=OrderProduct.objects.select_related("product__product"),
                )
            )
            .order_by("id")
        )

        # Extract and apply filter parameters
        start_date = request.GET.get("start_date") or request.GET.get("startdate")
        end_date = request.GET.get("end_date") or request.GET.get("enddate")
        franchise = request.GET.get("franchise") or request.GET.get("franchise_id")
        location = request.GET.get("location") or request.GET.get("location_name")

        if start_date:
            try:
                datetime.strptime(start_date, "%Y-%m-%d")
                base_qs = base_qs.filter(created_at__date__gte=start_date)
            except ValueError:
                return Response(
                    {"error": "Invalid start_date format. Use YYYY-MM-DD."},
                    status=status.HTTP_400_BAD_REQUEST,
                )

        if end_date:
            try:
                datetime.strptime(end_date, "%Y-%m-%d")
                base_qs = base_qs.filter(created_at__date__lte=end_date)
            except ValueError:
                return Response(
                    {"error": "Invalid end_date format. Use YYYY-MM-DD."},
                    status=status.HTTP_400_BAD_REQUEST,
                )

        if franchise:
            if franchise.isdigit():
                base_qs = base_qs.filter(franchise_id=franchise)
            else:
                base_qs = base_qs.filter(franchise__name__icontains=franchise)

        if location:
            base_qs = base_qs.filter(
                Q(delivery_address__icontains=location)
                | Q(landmark__icontains=location)
                | Q(city__icontains=location)
            )

        if not base_qs.exists():
            return Response(
                {"error": "No Yachu orders found matching the filter criteria."},
                status=404,
            )

        # -- PASS 1: collect all distinct product names (sorted) --------------
        # We do this in a single aggregation query — fast and light.
        product_names_qs = (
            OrderProduct.objects
            .filter(order__in=base_qs.values("id"))
            .values_list("product__product__name", flat=True)
            .distinct()
            .order_by("product__product__name")
        )
        product_names = list(product_names_qs)  # e.g. ["500ml Oil", "1L Oil", ...]

        # -- PASS 2: stream rows via generator --------------------------------
        filename = f"yachu_orders_{timezone.localtime().strftime('%Y%m%d_%H%M%S')}.csv"

        include_bill_no = _orders_have_bill_no(base_qs)
        response = StreamingHttpResponse(
            self._generate_rows(base_qs, product_names, include_bill_no),
            content_type="text/csv; charset=utf-8-sig",  # utf-8-sig adds BOM for Excel
        )
        response["Content-Disposition"] = f'attachment; filename="{filename}"'
        return response

    # ---------- generator ---------------------------------------------------

    def _generate_rows(self, queryset, product_names, include_bill_no=False):
        """
        Generator that yields CSV-encoded bytes one row at a time.
        Uses a StringIO / csv.writer pair so we never build the whole
        file in memory.
        """
        buf = io.StringIO()
        writer = csv.writer(buf)

        # -- header row -------------------------------------------------------
        fixed_headers = [
            "Franchise Name",
            "Sales Person",
            "Date",
            "Full Name",
            "Delivery Type",
            "City",
            "Delivery Address",
            "Logistic Location",
            "Phone Number",
            "Payment Method",
            "Prepaid Amount",
            "Total Amount",
            "Logistics",
            "Order Status",
        ]
        if include_bill_no:
            fixed_headers.append("Bill No")
        yield self._echo_row(buf, writer, fixed_headers + product_names)

        # -- data rows --------------------------------------------------------
        # iterate() avoids a massive queryset cache; chunk_size keeps memory low
        for order in queryset.iterator(chunk_size=500):
            # Build product qty map for this order
            product_qty: dict[str, int] = {}
            for op in order.order_products.all():
                try:
                    name = op.product.product.name
                    product_qty[name] = product_qty.get(name, 0) + op.quantity
                except AttributeError:
                    pass

            # Resolve FK display values safely
            franchise_name = (
                order.franchise.name if order.franchise_id and order.franchise else ""
            )
            sales_person_name = (
                f"{order.sales_person.first_name} {order.sales_person.last_name}".strip()
                if order.sales_person_id
                else ""
            )

            fixed_values = [
                franchise_name,
                sales_person_name,
                timezone.localtime(order.created_at).strftime("%Y-%m-%d %H:%M:%S")
                if order.created_at
                else "",
                order.full_name or "",
                order.delivery_type or "",
                order.city or "",
                order.delivery_address or "",
                order.location.name if order.location else "",
                order.phone_number or "",
                order.payment_method or "",
                float(order.prepaid_amount) if order.prepaid_amount else 0,
                float(order.total_amount) if order.total_amount else 0,
                order.logistics or "",
                order.order_status or "",
            ]
            if include_bill_no:
                fixed_values.append((order.bill_no or "").strip())

            # One column per product — 0 if the product wasn't in this order
            product_values = [product_qty.get(name, 0) for name in product_names]

            yield self._echo_row(buf, writer, fixed_values + product_values)


class UniqueOldOrdersExcelExportView(APIView):
    """
    Exports a unique list of historical orders (older than 6 months).
    The dataset is deduplicated on both customer name and phone number.
    Returns an Excel sheet (.xlsx) containing up to 7000 unique records.
    No authentication required.
    """

    permission_classes = []  # No authentication required

    def get(self, request):
        # Calculate date/time 6 months ago
        six_months_ago = timezone.now() - timedelta(days=180)

        # Query orders older than 6 months
        # We prefetch related fields to avoid N+1 queries
        orders_qs = (
            Order.objects
            .filter(created_at__lt=six_months_ago)
            .select_related("location")
            .prefetch_related(
                Prefetch(
                    "order_products",
                    queryset=OrderProduct.objects.select_related("product__product"),
                )
            )
            .order_by("-id")
        )

        unique_orders = []
        seen_phones = set()
        seen_names = set()

        # Iterate over base queryset to collect exactly 7000 unique entries
        # Deduplicating on phone number and customer name
        for order in orders_qs.iterator(chunk_size=1000):
            if len(unique_orders) >= 7000:
                break

            phone = order.phone_number.strip() if order.phone_number else ""
            name = order.full_name.strip().lower() if order.full_name else ""

            # Skip if phone or name is empty
            if not phone or not name:
                continue

            # Deduplicate
            if phone in seen_phones or name in seen_names:
                continue

            seen_phones.add(phone)
            seen_names.add(name)
            unique_orders.append(order)

        if not unique_orders:
            return Response(
                {"error": "No unique orders older than 6 months found."},
                status=status.HTTP_404_NOT_FOUND,
            )

        # Create Excel workbook using openpyxl
        wb = openpyxl.Workbook()
        ws = wb.active
        ws.title = "Unique Orders older than 6M"

        # Set sheet view gridlines to visible
        ws.views.sheetView[0].showGridLines = True

        # Define premium styles
        header_font = Font(name="Segoe UI", size=11, bold=True, color="FFFFFF")
        header_fill = PatternFill(
            start_color="1F497D", end_color="1F497D", fill_type="solid"
        )  # Dark premium blue
        header_alignment = Alignment(
            horizontal="center", vertical="center", wrap_text=True
        )

        data_font = Font(name="Segoe UI", size=10)
        data_alignment = Alignment(horizontal="left", vertical="center")
        center_alignment = Alignment(horizontal="center", vertical="center")

        # Header Row
        include_bill_no = _orders_have_bill_no(unique_orders)
        headers = [
            "S.N.",
            "Order Code",
            "Order Date",
            "Customer Name",
            "Contact Number",
            "Alternate Contact",
            "Delivery Address",
            "City",
            "Location",
            "Landmark",
            "Products Ordered",
            "Total Amount",
            "Prepaid Amount",
            "Payment Method",
            "Order Status",
            "Remarks",
        ]
        if include_bill_no:
            headers.append("Bill No")

        ws.append(headers)

        # Format Header row
        ws.row_dimensions[1].height = 28
        for col_num in range(1, len(headers) + 1):
            cell = ws.cell(row=1, column=col_num)
            cell.font = header_font
            cell.fill = header_fill
            cell.alignment = header_alignment

        # Write rows
        for index, order in enumerate(unique_orders, 1):
            # Format product details
            products = order.order_products.all()
            products_str = ", ".join([
                f"{p.quantity}x {p.product.product.name}" for p in products
            ])

            row_data = [
                index,
                order.order_code or "",
                timezone.localtime(order.created_at).strftime("%Y-%m-%d %H:%M:%S")
                if order.created_at
                else "",
                order.full_name,
                order.phone_number,
                order.alternate_phone_number or "",
                order.delivery_address,
                order.city or "",
                order.location.name if order.location else "",
                order.landmark or "",
                products_str,
                float(order.total_amount) if order.total_amount else 0.0,
                float(order.prepaid_amount) if order.prepaid_amount else 0.0,
                order.payment_method,
                order.order_status,
                order.remarks or "",
            ]
            if include_bill_no:
                row_data.append((order.bill_no or "").strip())

            ws.append(row_data)

            # Style current row
            row_num = index + 1
            ws.row_dimensions[row_num].height = 20

            for col_num in range(1, len(headers) + 1):
                cell = ws.cell(row=row_num, column=col_num)
                cell.font = data_font
                if col_num in [1, 2, 3, 5, 6, 14, 15]:
                    cell.alignment = center_alignment
                else:
                    cell.alignment = data_alignment

        # Auto-fit columns nicely
        for col in ws.columns:
            max_len = 0
            col_letter = col[0].column_letter
            for cell in col:
                if cell.value is not None:
                    max_len = max(max_len, len(str(cell.value)))
            # Add padding
            ws.column_dimensions[col_letter].width = max(max_len + 3, 10)

        # Create response
        response = HttpResponse(
            content_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
        )
        # Format filename with current timestamp
        filename = f"unique_orders_older_than_6m_{timezone.now().strftime('%Y%m%d_%H%M%S')}.xlsx"
        response["Content-Disposition"] = f'attachment; filename="{filename}"'

        wb.save(response)
        return response


class RemainingOldOrdersExcelExportView(APIView):
    """
    Exports all remaining historical orders (older than 6 months),
    excluding the first 7000 unique records extracted by UniqueOldOrdersExcelExportView.
    No authentication required.
    """

    permission_classes = []  # No authentication required

    def get(self, request):
        # Calculate date/time 6 months ago
        six_months_ago = timezone.now() - timedelta(days=180)

        # 1. Identify the exact 7000 unique orders that would be exported to exclude them.
        # We query only the fields needed for deduplication to be memory and query-efficient.
        exclude_qs = (
            Order.objects
            .filter(created_at__lt=six_months_ago)
            .only("id", "phone_number", "full_name")
            .order_by("-id")
        )

        excluded_ids = set()
        seen_phones = set()
        seen_names = set()

        for order in exclude_qs.iterator(chunk_size=1000):
            if len(excluded_ids) >= 7000:
                break

            phone = order.phone_number.strip() if order.phone_number else ""
            name = order.full_name.strip().lower() if order.full_name else ""

            # Skip if phone or name is empty
            if not phone or not name:
                continue

            # Deduplicate matching logic
            if phone in seen_phones or name in seen_names:
                continue

            seen_phones.add(phone)
            seen_names.add(name)
            excluded_ids.add(order.id)

        # 2. Query the remaining orders older than 6 months (excluding the 7000 unique records)
        orders_qs = (
            Order.objects
            .filter(created_at__lt=six_months_ago)
            .exclude(id__in=excluded_ids)
            .select_related("location")
            .prefetch_related(
                Prefetch(
                    "order_products",
                    queryset=OrderProduct.objects.select_related("product__product"),
                )
            )
            .order_by("-id")
        )

        # Create Excel workbook using openpyxl
        wb = openpyxl.Workbook()
        ws = wb.active
        ws.title = "Remaining Orders older than 6M"

        # Set sheet view gridlines to visible
        ws.views.sheetView[0].showGridLines = True

        # Define premium styles
        header_font = Font(name="Segoe UI", size=11, bold=True, color="FFFFFF")
        header_fill = PatternFill(
            start_color="1F497D", end_color="1F497D", fill_type="solid"
        )  # Dark premium blue
        header_alignment = Alignment(
            horizontal="center", vertical="center", wrap_text=True
        )

        data_font = Font(name="Segoe UI", size=10)
        data_alignment = Alignment(horizontal="left", vertical="center")
        center_alignment = Alignment(horizontal="center", vertical="center")

        # Header Row
        include_bill_no = _orders_have_bill_no(orders_qs)
        headers = [
            "S.N.",
            "Order Code",
            "Order Date",
            "Customer Name",
            "Contact Number",
            "Alternate Contact",
            "Delivery Address",
            "City",
            "Location",
            "Landmark",
            "Products Ordered",
            "Total Amount",
            "Prepaid Amount",
            "Payment Method",
            "Order Status",
            "Remarks",
        ]
        if include_bill_no:
            headers.append("Bill No")

        ws.append(headers)

        # Format Header row
        ws.row_dimensions[1].height = 28
        for col_num in range(1, len(headers) + 1):
            cell = ws.cell(row=1, column=col_num)
            cell.font = header_font
            cell.fill = header_fill
            cell.alignment = header_alignment

        # Write rows using iterator to keep memory consumption low
        has_data = False
        for index, order in enumerate(orders_qs.iterator(chunk_size=1000), 1):
            has_data = True
            # Format product details
            products = order.order_products.all()
            products_str = ", ".join([
                f"{p.quantity}x {p.product.product.name}" for p in products
            ])

            row_data = [
                index,
                order.order_code or "",
                timezone.localtime(order.created_at).strftime("%Y-%m-%d %H:%M:%S")
                if order.created_at
                else "",
                order.full_name,
                order.phone_number,
                order.alternate_phone_number or "",
                order.delivery_address,
                order.city or "",
                order.location.name if order.location else "",
                order.landmark or "",
                products_str,
                float(order.total_amount) if order.total_amount else 0.0,
                float(order.prepaid_amount) if order.prepaid_amount else 0.0,
                order.payment_method,
                order.order_status,
                order.remarks or "",
            ]
            if include_bill_no:
                row_data.append((order.bill_no or "").strip())

            ws.append(row_data)

            # Style current row
            row_num = index + 1
            ws.row_dimensions[row_num].height = 20

            for col_num in range(1, len(headers) + 1):
                cell = ws.cell(row=row_num, column=col_num)
                cell.font = data_font
                if col_num in [1, 2, 3, 5, 6, 14, 15]:
                    cell.alignment = center_alignment
                else:
                    cell.alignment = data_alignment

        if not has_data:
            return Response(
                {"error": "No remaining orders older than 6 months found."},
                status=status.HTTP_404_NOT_FOUND,
            )

        # Auto-fit columns nicely
        for col in ws.columns:
            max_len = 0
            col_letter = col[0].column_letter
            for cell in col:
                if cell.value is not None:
                    max_len = max(max_len, len(str(cell.value)))
            # Add padding
            ws.column_dimensions[col_letter].width = max(max_len + 3, 10)

        # Create response
        response = HttpResponse(
            content_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
        )
        # Format filename with current timestamp
        filename = f"remaining_orders_older_than_6m_{timezone.now().strftime('%Y%m%d_%H%M%S')}.xlsx"
        response["Content-Disposition"] = f'attachment; filename="{filename}"'

        wb.save(response)
        return response


class OrderSelectedExportView(APIView):
    """
    Exports selected orders based on order IDs into the specified courier template format:
    ItemType, StoreName, MerchantOrderId, RecipientName(*), RecipientPhone(*),
    RecipientCity(*), RecipientZone(*), RecipientArea, RecipientAddress(*),
    AmountToCollect(*), ItemQuantity, ItemWeight, ItemDesc, SpecialInstruction.

    RecipientCity and RecipientZone are left blank.
    RecipientAddress is populated with delivery address, city, and landmark if any.
    ItemType is set to 'package'.
    StoreName is matched from the order's franchise (or overridden if provided).
    Supports Excel (.xlsx) and CSV (.csv).
    Accepts:
        - order_ids: List of integer Order IDs (required)
        - export_format: 'xlsx' (default) or 'csv' (optional)
        - weight: Parcel weight, default 1.0 (optional)
        - store_name: Store name override (optional)
    """

    # permission_classes = [IsAuthenticated]

    def _export(self, request, data):
        serializer = OrderSelectedExportSerializer(data=data)
        if not serializer.is_valid():
            return Response(serializer.errors, status=status.HTTP_400_BAD_REQUEST)

        order_ids = serializer.validated_data["order_ids"]
        export_format = serializer.validated_data.get("export_format", "xlsx")
        weight = serializer.validated_data.get("weight", 1.0)
        store_name = serializer.validated_data.get("store_name", "")

        orders = OrderExportService.get_orders(order_ids)
        if not orders.exists():
            return Response(
                {"error": "No orders found for the provided order IDs."},
                status=status.HTTP_404_NOT_FOUND,
            )

        if export_format == "csv":
            return OrderExportService.export_to_csv(
                orders, weight=weight, store_name=store_name
            )
        return OrderExportService.export_to_excel(
            orders, weight=weight, store_name=store_name
        )

    def post(self, request, *args, **kwargs):
        return self._export(request, request.data)

    def get(self, request, *args, **kwargs):
        return self._export(request, request.query_params)


def _get_base_export_queryset():
    """
    Returns optimized base queryset excluding Office Visit orders.
    """
    return (
        Order.objects
        .select_related("location", "franchise", "sales_person")
        .prefetch_related(
            Prefetch(
                "order_products",
                queryset=OrderProduct.objects.select_related("product__product"),
            )
        )
        .exclude(payment_method="Office Visit")
        .order_by("-id")
    )


def _apply_export_filters(request, queryset, data):
    """
    Filters queryset by order_ids, start_date, end_date, franchise, and other criteria.
    """
    order_ids = data.get("order_ids")
    if order_ids:
        if isinstance(order_ids, str):
            cleaned = order_ids.strip("[]() ")
            if cleaned:
                id_list = [
                    int(x.strip()) for x in cleaned.split(",") if x.strip().isdigit()
                ]
                if id_list:
                    queryset = queryset.filter(id__in=id_list)
        elif isinstance(order_ids, list):
            id_list = [int(x) for x in order_ids if str(x).isdigit()]
            if id_list:
                queryset = queryset.filter(id__in=id_list)

    filterset = OrderCSVExportFilter(data, queryset=queryset)
    if filterset.is_valid():
        return filterset.qs
    return queryset


class OrderExportWithoutOfficeVisitView(APIView):
    """
    Export orders to General CSV format excluding 'Office Visit' payment method.
    No authentication required. Filters by start_date, end_date, franchise, and/or order_ids.
    """

    authentication_classes = []
    permission_classes = [AllowAny]

    def _export(self, request, data):
        queryset = _get_base_export_queryset()
        orders = _apply_export_filters(request, queryset, data)

        if not orders.exists():
            return Response(
                {"error": "No orders found to export"},
                status=status.HTTP_404_NOT_FOUND,
            )

        # Resolve franchise name if filtered by franchise
        franchise_val = data.get("franchise") or data.get("franchise_id")
        franchise_name = ""
        if franchise_val:
            val_str = str(franchise_val).strip()
            if val_str.isdigit():
                f_obj = Franchise.objects.filter(id=int(val_str)).first()
                franchise_name = f_obj.name if f_obj else f"franchise_{val_str}"
            else:
                f_obj = Franchise.objects.filter(name__icontains=val_str).first()
                franchise_name = f_obj.name if f_obj else val_str
        else:
            distinct_franchises = list(
                orders
                .values_list("franchise__name", flat=True)
                .exclude(franchise__isnull=True)
                .distinct()
            )
            if len(distinct_franchises) == 1 and distinct_franchises[0]:
                franchise_name = distinct_franchises[0]

        return OrderExportService.export_general_csv(
            orders, filename_prefix="orders", franchise_name=franchise_name
        )

    def get(self, request, *args, **kwargs):
        return self._export(request, request.query_params)

    def post(self, request, *args, **kwargs):
        return self._export(request, request.data)


class BulkOilOrdersExcelExportView(APIView):
    """
    Exports bulk oil orders (>= 3 oil bottles) between Oct 4 and Nov 16 (or custom date range).
    Generates a multi-sheet Excel file (.xlsx) with an overview sheet, an all-orders sheet,
    and individual dedicated sheets for each franchise.
    """

    permission_classes = [AllowAny]

    def _export(self, request, params):
        orders, start_date, end_date = get_bulk_oil_orders(params)

        if not orders:
            return Response(
                {
                    "error": (
                        f"No bulk orders with 3 or more oil bottles found "
                        f"between {start_date.strftime('%Y-%m-%d')} and {end_date.strftime('%Y-%m-%d')}."
                    )
                },
                status=status.HTTP_404_NOT_FOUND,
            )

        return BulkOilExportService.export_to_excel_response(
            orders=orders,
            start_date=start_date,
            end_date=end_date,
        )

    def get(self, request, *args, **kwargs):
        return self._export(request, request.query_params)

    def post(self, request, *args, **kwargs):
        return self._export(request, request.data)


class EasternFranchiseOrdersExcelExportView(APIView):
    """
    Downloads an Excel (.xlsx) of orders from Bhaktapur, Sankhamul, and Jhamsikhel
    franchises where the location is Dharan, Itahari, or nearby eastern areas.

    Date range: from the earliest order through the day before 3 months ago
    (the last 3 months of data are always excluded).

    Sheets:
      1. Overview Summary
      2. All Orders
      3. One sheet per franchise (Bhaktapur / Sankhamul / Jhamsikhel)

    Optional query params:
      - start_date / date_from (YYYY-MM-DD) — narrow from the start
      - order_status
    """

    permission_classes = [AllowAny]

    def _export(self, request, params):
        orders, start_date, end_date = get_eastern_franchise_orders(params)

        if not orders:
            period = f"through {end_date.strftime('%Y-%m-%d')} (excluding last 3 months)"
            if start_date:
                period = (
                    f"{start_date.strftime('%Y-%m-%d')} to "
                    f"{end_date.strftime('%Y-%m-%d')}"
                )
            return Response(
                {
                    "error": (
                        "No orders found for Bhaktapur / Sankhamul / Jhamsikhel "
                        f"with Dharan, Itahari or nearby locations ({period})."
                    )
                },
                status=status.HTTP_404_NOT_FOUND,
            )

        return EasternFranchiseExportService.export_to_excel_response(
            orders=orders,
            start_date=start_date,
            end_date=end_date,
        )

    def get(self, request, *args, **kwargs):
        return self._export(request, request.query_params)

    def post(self, request, *args, **kwargs):
        return self._export(request, request.data)

