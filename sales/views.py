import csv
import io
import json
import os
import urllib.request
import zipfile
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import date, datetime, time, timedelta

import openpyxl
from dateutil.relativedelta import relativedelta
from django.conf import settings
from django.contrib.auth.models import User
from django.db import transaction
from django.db.models import F, IntegerField, OuterRef, Q, Subquery, Sum
from django.db.models.functions import Coalesce
from django.http import HttpResponse, JsonResponse
from django.utils import timezone
from django.utils.dateparse import parse_date, parse_datetime
from django.utils.decorators import method_decorator
from django.views.decorators.csrf import csrf_exempt
from django_filters import rest_framework as django_filters
from django_filters.rest_framework import DjangoFilterBackend
from rest_framework import filters as rest_filters
from rest_framework import generics, serializers, status
from rest_framework.exceptions import ValidationError
from rest_framework.pagination import PageNumberPagination
from rest_framework.parsers import FormParser, JSONParser, MultiPartParser
from rest_framework.permissions import AllowAny, IsAuthenticated
from rest_framework.response import Response
from rest_framework.views import APIView

from account.models import CustomUser, Distributor, Factory, Franchise
from core.middleware import get_current_db_name, set_current_db_name
from logistics.models import AssignOrder
from logistics.utils import create_order_log

from .constants import EXCLUDED_STATUSES
from .filters import InventoryChangeLogExportFilter, UserInventoryLogFilter
from .models import (
    Commission,
    DatabaseMode,
    HistoricalDataConfig,
    Inventory,
    InventoryChangeLog,
    InventoryRequest,
    Location,
    Order,
    OrderProduct,
    Product,
    PromoCode,
)
from .serializers import (
    BulkOrderDateUpdateSerializer,
    ExportPaymentScreenshotsSerializer,
    FileUploadSerializer,
    InventoryChangeLogExportSerializer,
    InventoryChangeLogSerializer,
    InventoryRequestSerializer,
    InventorySerializer,
    InventorySnapshotSerializer,
    LocationSerializer,
    OrderExportSerializer,
    OrderSerializer,
    ProductSerializer,
    PromoCodeSerializer,
    RawMaterialSerializer,
)
from .services.inventory_export_service import InventoryChangeLogExportService
from .services.order_logistics_service import sync_order_to_ydm_if_needed
from .utils import (
    append_force_order_remark,
    append_order_status_comments,
    apply_force_order_remarks,
    deduct_order_inventory,
    deduct_single_inventory_item,
    format_inventory_list,
    format_product_inventory_list,
    get_inventory_by_user_role,
    get_owner_by_role,
    handle_free_delivery_toggle,
    parse_order_products,
    resolve_order_logistics_and_status,
    restore_order_inventory,
)

# Create your views here.


class InventoryListCreateView(generics.ListCreateAPIView):
    serializer_class = InventorySerializer
    permission_classes = [IsAuthenticated]

    def _format_inventory_data(self, inventory_queryset):
        """Helper method to format inventory data consistently"""
        return format_inventory_list(
            inventory_queryset, filter_ready=True, include_status=True
        )

    def _get_franchise_data(self, franchise):
        """Helper method to get franchise inventory data"""
        return {
            "id": franchise.id,
            "inventory": self._format_inventory_data(franchise.inventory.all()),
        }

    def _get_distributor_data(self, distributor):
        """Helper method to get distributor and its franchises inventory data"""
        distributor_data = {
            "id": distributor.id,
            "inventory": self._format_inventory_data(distributor.inventory.all()),
            "franchises": {},
        }

        franchises = Franchise.objects.filter(distributor=distributor)
        for franchise in franchises:
            distributor_data["franchises"][franchise.name] = self._get_franchise_data(
                franchise
            )

        return distributor_data

    def list(self, request, *args, **kwargs):
        user = self.request.user

        if user.role == "SuperAdmin":
            factories = Factory.objects.prefetch_related("inventory")
            inventory_summary = {}

            for factory in factories:
                factory_data = {
                    "id": factory.id,
                    "inventory": self._format_inventory_data(factory.inventory.all()),
                    "distributors": {},
                }

                distributors = Distributor.objects.prefetch_related("inventory")
                for distributor in distributors:
                    factory_data["distributors"][distributor.name] = (
                        self._get_distributor_data(distributor)
                    )

                inventory_summary[factory.name] = factory_data

            return Response(inventory_summary)

        elif user.role == "Distributor":
            inventory_summary = {
                user.distributor.name: self._get_distributor_data(user.distributor)
            }
            return Response(inventory_summary)

        elif user.role in ["Franchise", "Packaging"]:
            inventory_summary = {
                user.franchise.name: self._get_franchise_data(user.franchise)
            }
            return Response(inventory_summary)

        return super().list(request, *args, **kwargs)

    def perform_create(self, serializer):
        user = self.request.user
        product = serializer.validated_data["product"]
        quantity = serializer.validated_data["quantity"]
        status = serializer.validated_data.get("status", None)

        owner, owner_type = get_owner_by_role(user)
        if (
            user.role not in ["SuperAdmin", "Distributor", "Franchise", "Packaging"]
            or not owner
        ):
            raise serializers.ValidationError(
                "User does not have permission to create inventory"
            )

        def update_or_create_inventory(owner, owner_type):
            """Helper method to handle inventory update or creation"""
            filter_kwargs = {f"{owner_type}": owner, "product": product}
            existing_inventory = Inventory.objects.filter(**filter_kwargs).first()
            if existing_inventory:
                # Update existing inventory
                new_quantity = existing_inventory.quantity + quantity
                InventoryChangeLog.objects.create(
                    inventory=existing_inventory,
                    user=user,
                    old_quantity=existing_inventory.quantity,
                    new_quantity=new_quantity,
                    action="update",
                )
                existing_inventory.quantity = new_quantity
                if status is not None:
                    existing_inventory.status = status
                existing_inventory.save()
                return existing_inventory
            else:
                # Create new inventory
                create_kwargs = {owner_type: owner}
                if status is not None:
                    create_kwargs["status"] = status
                inventory = serializer.save(**create_kwargs)
                InventoryChangeLog.objects.create(
                    inventory=inventory,
                    user=user,
                    old_quantity=0,
                    new_quantity=quantity,
                    action="add",
                )
                return inventory

        return update_or_create_inventory(owner, owner_type)


class FactoryInventoryFilter(django_filters.FilterSet):
    status = django_filters.CharFilter(field_name="status", lookup_expr="exact")

    class Meta:
        model = Inventory
        fields = ["status"]


class FactoryInventoryListView(generics.ListAPIView):
    serializer_class = InventorySerializer
    queryset = Inventory.objects.all()
    filter_backends = [DjangoFilterBackend]
    filterset_class = FactoryInventoryFilter

    def list(self, request, *args, **kwargs):
        user = self.request.user
        if user.factory:
            # Apply filters to the user's factory inventory
            inventory_queryset = self.filter_queryset(
                Inventory.objects.filter(factory=user.factory)
            )
            return Response({
                "factory": user.factory.name,
                "inventory": format_inventory_list(
                    inventory_queryset, filter_ready=False, include_status=True
                ),
            })

        return Response(
            {"detail": "User has no assigned factory."},
            status=status.HTTP_400_BAD_REQUEST,
        )


class DistributorInventoryListView(generics.ListAPIView):
    serializer_class = InventorySerializer
    queryset = Inventory.objects.all()

    def _format_inventory_data(self, inventory_queryset):
        """Helper method to format inventory data consistently"""
        return format_inventory_list(
            inventory_queryset, filter_ready=False, include_status=True
        )

    def _get_distributor_data(self, distributor):
        """Helper method to get distributor inventory data"""
        return {"inventory": self._format_inventory_data(distributor.inventory.all())}

    def list(self, request, *args, **kwargs):
        user = self.request.user

        if user.role == "SuperAdmin":
            distributors = Distributor.objects.filter(
                factory=user.factory
            ).prefetch_related("inventory")
            inventory_summary = {
                distributor.name: self._get_distributor_data(distributor)
                for distributor in distributors
            }
            return Response(inventory_summary)

        elif user.role == "Distributor":
            inventory_summary = {
                user.distributor.name: self._get_distributor_data(user.distributor)
            }
            return Response(inventory_summary)

        elif user.role in ["Franchise", "Packaging"]:
            inventory_summary = {
                user.franchise.name: {
                    "inventory": self._format_inventory_data(
                        user.franchise.inventory.all()
                    )
                }
            }
            return Response(inventory_summary)

        # Return an empty Response for non-authorized users
        return Response([])


class FranchiseInventoryListView(generics.ListAPIView):
    serializer_class = InventorySerializer
    queryset = Inventory.objects.all()

    def _format_inventory_data(self, inventory_queryset):
        """Helper method to format inventory data consistently"""
        return format_inventory_list(
            inventory_queryset, filter_ready=True, include_status=False
        )

    def list(self, request, *args, **kwargs):
        user = self.request.user

        if user.role in ("SuperAdmin", "InventorySupervisor"):
            # Franchises under this user's factory only
            franchises = Franchise.objects.filter(
                distributor__factory=user.factory
            ).prefetch_related("inventory", "distributor")
            inventory_summary = {}

            for franchise in franchises:
                inventory_summary[franchise.name] = {
                    "distributor_name": franchise.distributor.name
                    if franchise.distributor
                    else "No Distributor",
                    "inventory": self._format_inventory_data(franchise.inventory.all()),
                }

            return Response(inventory_summary)

        elif user.role == "Distributor":
            # Get franchises under this distributor
            franchises = Franchise.objects.filter(
                distributor=user.distributor
            ).prefetch_related("inventory")
            inventory_summary = {}

            for franchise in franchises:
                inventory_summary[franchise.name] = {
                    "distributor_name": user.distributor.name,
                    "inventory": self._format_inventory_data(franchise.inventory.all()),
                }

            return Response(inventory_summary)

        elif user.role in ["Franchise", "Packaging"]:
            # Get only this franchise's inventory
            inventory_summary = {
                user.franchise.name: {
                    "distributor_name": user.franchise.distributor.name
                    if user.franchise.distributor
                    else "No Distributor",
                    "inventory": self._format_inventory_data(
                        user.franchise.inventory.all()
                    ),
                }
            }
            return Response(inventory_summary)

        return Response({})  # Return empty dict for unauthorized users


class CustomPagination(PageNumberPagination):
    page_size = 20
    page_size_query_param = "page_size"
    max_page_size = 100


class OrderFilter(django_filters.FilterSet):
    franchise = django_filters.CharFilter(
        field_name="franchise__id", lookup_expr="exact"
    )
    distributor = django_filters.CharFilter(
        field_name="distributor__id", lookup_expr="exact"
    )
    sales_person = django_filters.CharFilter(
        field_name="sales_person__id", lookup_expr="exact"
    )
    order_status = django_filters.CharFilter(
        field_name="order_status", lookup_expr="icontains"
    )
    city = django_filters.CharFilter(field_name="city", lookup_expr="icontains")
    date = django_filters.DateFilter(field_name="date", lookup_expr="exact")
    payment_method = django_filters.CharFilter(
        field_name="payment_method", lookup_expr="icontains"
    )
    start_date = django_filters.DateFilter(field_name="date", lookup_expr="gte")
    end_date = django_filters.DateFilter(field_name="date", lookup_expr="lte")
    oil_type = django_filters.CharFilter(
        field_name="order_products__product__product__name", lookup_expr="icontains"
    )
    delivery_type = django_filters.CharFilter(
        field_name="delivery_type", lookup_expr="icontains"
    )
    logistics = django_filters.CharFilter(field_name="logistics", lookup_expr="exact")
    is_assigned = django_filters.BooleanFilter(
        method="filter_by_assigned_status", label="Filter by assignment status"
    )
    is_bulk_order = django_filters.BooleanFilter(method="filter_bulk_orders")
    ydm_start_date = django_filters.DateFilter(
        method="filter_ydm_start_date", label="YDM Sent Start Date"
    )
    ydm_end_date = django_filters.DateFilter(
        method="filter_ydm_end_date", label="YDM Sent End Date"
    )

    def filter_ydm_start_date(self, queryset, name, value):
        if value:
            from django.db.models import OuterRef, Subquery
            from django.db.models.functions import TruncDate

            from logistics.models import OrderChangeLog

            first_ydm_change = Subquery(
                OrderChangeLog.objects
                .filter(order_id=OuterRef("pk"), new_status="Sent to YDM")
                .annotate(change_date=TruncDate("changed_at"))
                .order_by("changed_at")
                .values("change_date")[:1]
            )
            return queryset.annotate(first_ydm_date=first_ydm_change).filter(
                first_ydm_date__gte=value
            )
        return queryset

    def filter_ydm_end_date(self, queryset, name, value):
        if value:
            from django.db.models import OuterRef, Subquery
            from django.db.models.functions import TruncDate

            from logistics.models import OrderChangeLog

            first_ydm_change = Subquery(
                OrderChangeLog.objects
                .filter(order_id=OuterRef("pk"), new_status="Sent to YDM")
                .annotate(change_date=TruncDate("changed_at"))
                .order_by("changed_at")
                .values("change_date")[:1]
            )
            return queryset.annotate(first_ydm_date=first_ydm_change).filter(
                first_ydm_date__lte=value
            )
        return queryset

    def filter_by_assigned_status(self, queryset, name, value):
        if value is not None:
            if value:  # If True, return assigned orders
                return queryset.filter(assign_orders__isnull=False)
            # If False, return unassigned orders
            return queryset.filter(assign_orders__isnull=True)
        return queryset

    def filter_bulk_orders(self, queryset, name, value):
        """Filter for bulk orders (orders with >3 quantity of matching products)"""
        if value is None or not value:
            return queryset  # Return all orders if is_bulk_order is False or not set

            # Use default keywords from BulkOrdersView
        product_keywords = "oil bottle"
        keywords_list = [kw.strip().lower() for kw in product_keywords.split(",")]

        keyword_filters = Q()
        for keyword in keywords_list:
            keyword_filters |= Q(
                order_products__product__product__name__icontains=keyword
            )

        annotated_orders = queryset.annotate(
            matching_products_qty=Sum(
                "order_products__quantity", filter=keyword_filters
            )
        )

        # Filter for bulk orders when is_bulk_order=True
        return annotated_orders.filter(matching_products_qty__gte=3)

    class Meta:
        model = Order
        fields = [
            "distributor",
            "sales_person",
            "order_status",
            "date",
            "start_date",
            "end_date",
            "city",
            "oil_type",
            "payment_method",
            "delivery_type",
            "logistics",
            "franchise",
            "is_assigned",
            "is_bulk_order",
            "ydm_start_date",
            "ydm_end_date",
        ]


class FranchiseOrdersListView(generics.ListAPIView):
    """
    API view to list orders filtering only by Franchise ID.
    Supports filters (such as start_date, end_date, etc.) from OrderFilter.
    """

    serializer_class = OrderSerializer
    permission_classes = []
    filterset_class = OrderFilter
    filter_backends = [
        DjangoFilterBackend,
        rest_filters.SearchFilter,
        rest_filters.OrderingFilter,
    ]
    search_fields = ["phone_number", "full_name", "order_code", "delivery_address"]
    ordering_fields = ["__all__"]
    pagination_class = CustomPagination

    def get_queryset(self):
        franchise_id = self.kwargs.get("franchise_id")
        if not franchise_id:
            franchise_id = self.request.query_params.get("franchise_id")

        if not franchise_id:
            return Order.objects.none()

        return Order.objects.filter(franchise_id=franchise_id).order_by("-id")


class OrderSearchView(generics.ListAPIView):
    """
    Search orders across every factory, distributor, and franchise.

    Office Visit orders are excluded unless they are bulk oil-bottle orders
    (combined oil bottle quantity of 3 or more).
    """

    serializer_class = OrderSerializer
    permission_classes = [IsAuthenticated]
    filterset_class = OrderFilter
    filter_backends = [
        DjangoFilterBackend,
        rest_filters.SearchFilter,
        rest_filters.OrderingFilter,
    ]
    search_fields = [
        "phone_number",
        "alternate_phone_number",
        "full_name",
        "order_code",
        "delivery_address",
        "city",
        "bill_no",
    ]
    ordering_fields = ["__all__"]
    pagination_class = CustomPagination

    def get_queryset(self):
        if getattr(self.request.user, "role", None) != "OrderSupervisor":
            return Order.objects.none()

        oil_bottle_qty = (
            OrderProduct.objects
            .filter(
                order_id=OuterRef("pk"),
                product__product__name__icontains="oil bottle",
            )
            .values("order")
            .annotate(total_qty=Sum("quantity"))
            .values("total_qty")
        )

        return (
            Order.objects
            .annotate(
                oil_bottle_qty=Coalesce(
                    Subquery(oil_bottle_qty, output_field=IntegerField()),
                    0,
                )
            )
            .filter(~Q(payment_method="Office Visit") | Q(oil_bottle_qty__gte=3))
            .order_by("-id")
        )

    def list(self, request, *args, **kwargs):
        if getattr(request.user, "role", None) != "OrderSupervisor":
            return Response(
                {"detail": "Only Order Supervisor can search orders."},
                status=status.HTTP_403_FORBIDDEN,
            )

        search = (request.query_params.get("search") or "").strip()
        if not search:
            return Response(
                {"detail": "A search query is required."},
                status=status.HTTP_400_BAD_REQUEST,
            )

        queryset = self.filter_queryset(self.get_queryset())
        status_filter = request.query_params.get("order_status")

        page = self.paginate_queryset(queryset)
        if page is not None:
            serializer = self.get_serializer(page, many=True)
            serializer_data = append_order_status_comments(
                serializer.data, status_filter
            )
            return self.get_paginated_response(serializer_data)

        serializer = self.get_serializer(queryset, many=True)
        serializer_data = append_order_status_comments(serializer.data, status_filter)
        return Response(serializer_data)


class OrderListCreateView(generics.ListCreateAPIView):
    queryset = Order.objects.all().order_by("-id")
    serializer_class = OrderSerializer
    permission_classes = [IsAuthenticated]
    filterset_class = OrderFilter
    filter_backends = [
        DjangoFilterBackend,
        rest_filters.SearchFilter,
        rest_filters.OrderingFilter,
    ]
    search_fields = ["phone_number", "full_name", "order_code", "delivery_address"]
    ordering_fields = ["__all__"]
    pagination_class = CustomPagination
    parser_classes = (JSONParser, FormParser, MultiPartParser)

    def list(self, request, *args, **kwargs):
        queryset = self.filter_queryset(self.get_queryset())
        status_filter = request.query_params.get("order_status")

        page = self.paginate_queryset(queryset)
        if page is not None:
            serializer = self.get_serializer(page, many=True)
            serializer_data = append_order_status_comments(
                serializer.data, status_filter
            )
            return self.get_paginated_response(serializer_data)

        serializer = self.get_serializer(queryset, many=True)
        serializer_data = append_order_status_comments(serializer.data, status_filter)
        return Response(serializer_data)

    def create(self, request, *args, **kwargs):
        try:
            # Handle both form-data and raw JSON formats
            order_products, error_response = parse_order_products(request.data)
            if error_response:
                return Response(error_response, status=status.HTTP_400_BAD_REQUEST)

            # Validate order products
            if not order_products:
                return Response(
                    {"error": "At least one product is required"},
                    status=status.HTTP_400_BAD_REQUEST,
                )

            # Create the modified data dictionary
            modified_data = {
                "full_name": request.data.get("full_name"),
                "city": request.data.get("city"),
                "delivery_address": request.data.get("delivery_address"),
                "landmark": request.data.get("landmark"),
                "phone_number": request.data.get("phone_number"),
                "alternate_phone_number": request.data.get("alternate_phone_number"),
                "delivery_charge": request.data.get("delivery_charge"),
                "payment_method": request.data.get("payment_method"),
                "total_amount": request.data.get("total_amount"),
                "promo_code": request.data.get("promo_code"),
                "remarks": request.data.get("remarks"),
                "prepaid_amount": request.data.get("prepaid_amount"),
                "delivery_type": request.data.get("delivery_type"),
                "force_order": request.data.get("force_order"),
                "logistics": request.data.get("logistics"),
                "location": request.data.get("location"),
                "country_code": request.data.get("country_code"),
                "bill_no": request.data.get("bill_no"),
                "order_products": order_products,
            }

            # Handle payment screenshot file
            if "payment_screenshot" in request.FILES:
                modified_data["payment_screenshot"] = request.FILES[
                    "payment_screenshot"
                ]
            elif request.data.get("payment_screenshot"):
                # Handle base64 image data
                modified_data["payment_screenshot"] = request.data.get(
                    "payment_screenshot"
                )

            # Update the request data
            request._full_data = modified_data

            # Call the parent create method
            return super().create(request, *args, **kwargs)
        except serializers.ValidationError as exc:
            # Check for your specific error
            error_detail = exc.detail
            if (
                isinstance(error_detail, dict)
                and error_detail.get("status") == status.HTTP_403_FORBIDDEN
            ):
                return Response(error_detail, status=status.HTTP_403_FORBIDDEN)
            # Otherwise, return as 400
            return Response(error_detail, status=status.HTTP_400_BAD_REQUEST)
        except Exception as e:
            # Catch all other exceptions and return the actual error message
            return Response(
                {"error": str(e), "detail": "An error occurred during order creation"},
                status=status.HTTP_400_BAD_REQUEST,
            )

    def get_queryset(self):
        user = self.request.user
        if user.role == "Distributor":
            return Order.objects.filter(distributor=user.distributor).order_by("-id")
        elif user.role == "SalesPerson":
            two_weeks_ago = timezone.now() - timedelta(days=14)
            return Order.objects.filter(
                sales_person=user, created_at__gte=two_weeks_ago
            ).order_by("-id")
        elif user.role == "Franchise":
            return Order.objects.filter(franchise=user.franchise).order_by("-id")
        elif user.role == "SuperAdmin":
            return Order.objects.filter(factory=user.factory).order_by("-id")
        elif user.role == "Packaging":
            return Order.objects.filter(franchise=user.franchise).order_by("-id")
        elif user.role == "YDM_Rider":
            assigned_order_ids = AssignOrder.objects.filter(user=user).values_list(
                "order_id", flat=True
            )
            return Order.objects.filter(
                id__in=assigned_order_ids,
                logistics="YDM",
            ).order_by("-id")
        elif user.role == "YDM_Logistics":
            return (
                Order.objects
                .filter(logistics="YDM")
                .order_by("-id")
                .exclude(
                    order_status__in=[
                        "Pending",
                        "Processing",
                        "Confirmed",
                        "Sent to Dash",
                        "Indrive",
                        "Returned By PicknDrop",
                        "Sent to Daraz",
                        "Sent to PicknDrop",
                        "Sent to Pathao",
                        "Return By Dash",
                        "Returned By Dash",
                        "Returned By Daraz",
                        "Returned By Pathao",
                    ]
                )
            )
        elif user.role == "YDM_Operator":
            return (
                Order.objects
                .filter(logistics="YDM")
                .order_by("-id")
                .exclude(
                    order_status__in=[
                        "Pending",
                        "Processing",
                        "Confirmed",
                        "Sent to Dash",
                        "Indrive",
                        "Returned By PicknDrop",
                        "Sent to Daraz",
                        "Sent to PicknDrop",
                        "Sent to Pathao",
                        "Return By Dash",
                        "Returned By Dash",
                        "Returned By Daraz",
                        "Returned By Pathao",
                    ]
                )
            )
        return Order.objects.none()

    def perform_create(self, serializer):
        salesperson = self.request.user
        phone_number = self.request.data.get("phone_number")
        order_products_data = self.request._full_data.get("order_products", [])
        payment_method = self.request.data.get("payment_method")
        prepaid_amount = self.request.data.get("prepaid_amount", 0)

        # Get force_order flag from request data (default to False if not provided)
        force_order = self.request._full_data.get("force_order", False)
        if isinstance(force_order, str):
            # Convert string to bool if needed (e.g., from form-data)
            force_order = force_order.lower() in ["true", "1", "yes", "y"]

        if force_order:
            serializer.validated_data["remarks"] = append_force_order_remark(
                serializer.validated_data.get("remarks"), salesperson
            )
        else:
            # ---------------------------------------------------------
            # 1. Check for Active Orders (Last 7 days)
            # ---------------------------------------------------------
            seven_days_ago = timezone.now() - timezone.timedelta(days=7)
            recent_orders = Order.objects.filter(
                Q(phone_number=phone_number) | Q(alternate_phone_number=phone_number),
                created_at__gte=seven_days_ago,
            ).exclude(
                order_status__in=[
                    "Cancelled",
                    "Returned By Customer",
                    "Returned By Dash",
                    "Delivered",
                    "Indrive",
                    "Returned By PicknDrop",
                    "Returned By YDM",
                    "Returned By Daraz",
                    "Returned By Pathao",
                ]
            )

            if recent_orders.exists():
                recent_order = recent_orders.first()
                error_details = {
                    "key": "Active order found",
                    "error": f"Customer with phone number {phone_number} has an active order of within the last 7 days.",
                    "status": status.HTTP_403_FORBIDDEN,
                    "existing_order": {
                        "order_id": recent_order.id,
                        "created_at": recent_order.created_at,
                        "salesperson": {
                            "name": recent_order.sales_person.get_full_name()
                            or recent_order.sales_person.first_name,
                            "phone": recent_order.sales_person.phone_number,
                        },
                        "location": {
                            "franchise": recent_order.franchise.name
                            if recent_order.franchise
                            else None,
                            "distributor": recent_order.distributor.name
                            if recent_order.distributor
                            else None,
                        },
                        "order_status": recent_order.order_status,
                    },
                }
                raise serializers.ValidationError(error_details)

            # ---------------------------------------------------------
            # 2. Check for Cancelled/Returned Orders (Only if no Active Order)
            # ---------------------------------------------------------
            cancelled_statuses = EXCLUDED_STATUSES
            delivered_statuses = ["Delivered", "Indrive"]

            previous_orders = Order.objects.filter(phone_number=phone_number)
            cancelled_orders = previous_orders.filter(
                order_status__in=cancelled_statuses
            )

            if cancelled_orders.exists():
                cancelled_count = cancelled_orders.count()
                delivered_orders_count = previous_orders.filter(
                    order_status__in=delivered_statuses
                ).count()

                # Get franchises from cancelled orders
                cancelled_franchises = set()
                for order in cancelled_orders:
                    if order.franchise and order.franchise.name:
                        cancelled_franchises.add(order.franchise.name)

                franchise_names = (
                    ", ".join(sorted(list(cancelled_franchises)))
                    if cancelled_franchises
                    else "Unknown Franchise"
                )

                # Prepare details for all cancelled orders
                existing_orders_data = []
                for ord_obj in cancelled_orders.order_by("-created_at"):
                    existing_orders_data.append({
                        "order_id": ord_obj.id,
                        "created_at": ord_obj.created_at,
                        "salesperson": {
                            "name": ord_obj.sales_person.get_full_name()
                            or ord_obj.sales_person.first_name,
                            "phone": ord_obj.sales_person.phone_number,
                        },
                        "location": {
                            "franchise": ord_obj.franchise.name
                            if ord_obj.franchise
                            else None,
                            "distributor": ord_obj.distributor.name
                            if ord_obj.distributor
                            else None,
                        },
                        "order_status": ord_obj.order_status,
                    })

                # Check if prepaid_amount is provided and is greater than 0
                if not prepaid_amount or float(prepaid_amount) <= 0:
                    error_details = {
                        "key": "Cancelled/Returned order found",
                        "error": f"Customer has {cancelled_count} Cancelled/Returned orders and {delivered_orders_count} Delivered orders.",
                        "status": status.HTTP_403_FORBIDDEN,
                        "requires_prepayment": True,
                        "stats": {
                            "cancelled_count": cancelled_count,
                            "delivered_count": delivered_orders_count,
                            "cancelled_from_franchises": list(cancelled_franchises),
                        },
                        "existing_orders": existing_orders_data,
                        "message": f"Customer has {cancelled_count} cancelled orders (from {franchise_names}) and {delivered_orders_count} delivered orders. Please ask for prepayment or Force Order.",
                    }
                    raise serializers.ValidationError(error_details)

        # Validate all products exist in inventory before proceeding
        for order_product_data in order_products_data:
            product_id = order_product_data.get("product_id")
            try:
                quantity = int(order_product_data.get("quantity", 0))
            except (ValueError, TypeError):
                raise serializers.ValidationError(
                    f"Invalid quantity format for product ID {product_id}"
                )

            try:
                # Get the inventory item based on user role
                inventory_item = get_inventory_by_user_role(
                    salesperson, product_id
                ).get()

                # Check if there's enough quantity
                if inventory_item.quantity < quantity:
                    error_details = {
                        "key": "Insufficient inventory",
                        "error": f"Insufficient inventory for product {inventory_item.product.name}.",
                        "status": status.HTTP_403_FORBIDDEN,
                        "inventory_details": {
                            "product_name": inventory_item.product.name,
                            "available_quantity": inventory_item.quantity,
                            "requested_quantity": quantity,
                        },
                    }
                    raise serializers.ValidationError(error_details)

            except Inventory.DoesNotExist:
                raise serializers.ValidationError(
                    f"Product with ID {product_id} not found"
                )

        # Set order status to Delivered if payment method is Office Visit
        if payment_method == "Office Visit":
            serializer.validated_data["order_status"] = "Delivered"
        elif payment_method == "Indrive":
            serializer.validated_data["order_status"] = "Delivered"

        # Create the order based on user role
        if salesperson.role in ["Franchise", "SalesPerson"]:
            order = serializer.save(
                sales_person=salesperson,
                franchise=salesperson.franchise,
                distributor=salesperson.distributor,
                factory=salesperson.factory,
            )
        elif salesperson.role == "Distributor":
            order = serializer.save(
                distributor=salesperson.distributor,
                sales_person=salesperson,
                factory=salesperson.factory,
            )
        elif salesperson.role == "SuperAdmin":
            order = serializer.save(
                factory=salesperson.factory, sales_person=salesperson
            )
        else:
            order = serializer.save(sales_person=salesperson)

        if force_order:
            apply_force_order_remarks(
                order=order,
                user=salesperson,
                phone_number=phone_number,
                alternate_phone_number=self.request.data.get("alternate_phone_number"),
            )

        # Update inventory after order creation
        for order_product_data in order_products_data:
            product_id = order_product_data.get("product_id")
            quantity = int(order_product_data.get("quantity"))

            # Get the inventory item again
            inventory_item = get_inventory_by_user_role(salesperson, product_id).get()

            # Update inventory
            old_quantity = inventory_item.quantity
            inventory_item.quantity -= quantity
            inventory_item.save()

            # Create log
            InventoryChangeLog.objects.create(
                inventory=inventory_item,
                user=salesperson,
                old_quantity=old_quantity,
                new_quantity=inventory_item.quantity,
                action="order_created",
            )

        try:
            from sales_game.models import check_order_for_games

            check_order_for_games(order)
        except ImportError:
            pass

        return order


class OrderUpdateView(generics.UpdateAPIView):
    queryset = Order.objects.all()
    serializer_class = OrderSerializer
    permission_classes = [IsAuthenticated]

    def update(self, request, *args, **kwargs):
        partial = kwargs.pop("partial", False)
        order = self.get_object()
        previous_status = order.order_status
        previous_logistics = order.logistics
        comment = request.data.get("comment", None)
        req_logistics = request.data.get("logistics", None) or None
        req_status = request.data.get("order_status", None) or None

        data = (
            request.data.copy() if hasattr(request.data, "copy") else dict(request.data)
        )

        # -----------------------------------------
        # 1️⃣ LOGISTICS CHANGE LOGIC & ORDER STATUS SHORTCUTS
        # -----------------------------------------
        if req_logistics is not None or req_status is not None:
            resolved_logistics, resolved_status = resolve_order_logistics_and_status(
                req_logistics,
                req_status,
                previous_status,
                current_logistics=previous_logistics,
            )
            data["logistics"] = resolved_logistics
            data["order_status"] = resolved_status
        else:
            resolved_logistics = previous_logistics
            resolved_status = previous_status

        # Never let stale Daraz tracking_code/package_code in payload overwrite YDM values
        if (
            resolved_status == "Sent to YDM"
            and resolved_logistics == "YDM"
            and (
                previous_status != "Sent to YDM"
                or previous_logistics != "YDM"
                or bool(order.package_code)
            )
        ):
            data.pop("tracking_code", None)
            data.pop("package_code", None)

        serializer = self.get_serializer(order, data=data, partial=partial)
        serializer.is_valid(raise_exception=True)

        with transaction.atomic():
            # -----------------------------------------
            # 2️⃣ HANDLE FREE DELIVERY TOGGLE (+/- 100)
            # -----------------------------------------
            new_is_delivery_free = request.data.get("is_delivery_free", None)
            if new_is_delivery_free is not None:
                handle_free_delivery_toggle(order, new_is_delivery_free)
                order.save(update_fields=["is_delivery_free", "total_amount"])

            # -----------------------------------------
            # 3️⃣ PERFORM DRF NORMAL UPDATE, INVENTORY SYNC & YDM PUSH
            # -----------------------------------------
            order = serializer.save()
            new_status = order.order_status

            return_statuses = [
                "Cancelled",
                "Returned By Customer",
                "Returned By Dash",
                "Returned By YDM",
                "Returned By PicknDrop",
                "Returned By Daraz",
                "Returned By Pathao",
            ]

            is_returning = new_status in return_statuses
            was_returning = previous_status in return_statuses

            if is_returning != was_returning:
                if is_returning:
                    restore_order_inventory(order, request.user)
                else:
                    deduct_order_inventory(order, request.user)

            sync_order_to_ydm_if_needed(order, previous_status, previous_logistics)

            # -----------------------------------------
            # 4️⃣ ORDER STATUS CHANGE LOG ENTRY
            # -----------------------------------------
            if new_status != previous_status:
                create_order_log(
                    order,
                    previous_status,
                    new_status,
                    user=request.user,
                    comment=comment,
                )
                # If logistics is YDM, manage the cancelled charge on AssignOrder based on status transitions
                if order.logistics == "YDM":
                    cancelled_statuses = [
                        "Cancelled",
                        "Return Pending",
                        "Returned By Customer",
                        "Returned By YDM",
                    ]
                    if (
                        new_status in cancelled_statuses
                        and previous_status not in cancelled_statuses
                    ):
                        from logistics.models import YdmLogisticsSetting

                        setting = YdmLogisticsSetting.load()
                        for assignment in order.assign_orders.all():
                            assignment.ydm_cancelled_charge = setting.cancelled_charge
                            assignment.save()
                    elif (
                        previous_status in cancelled_statuses
                        and new_status not in cancelled_statuses
                    ):
                        for assignment in order.assign_orders.all():
                            assignment.ydm_cancelled_charge = None
                            assignment.save()

        order.refresh_from_db()
        return Response(self.get_serializer(order).data)


class CommissionPaymentView(generics.UpdateAPIView):
    permission_classes = [IsAuthenticated]

    def post(self, request, salesperson_id):
        """Handle the commission payment for a specific salesperson."""
        distributor = request.user  # The logged-in distributor

        try:
            # Retrieve the salesperson and their commission details
            # Assuming User is the model for salespersons
            salesperson = User.objects.get(id=salesperson_id)

            # Check if the distributor of the salesperson matches the logged-in distributor
            if salesperson.distributor != distributor:
                return Response(
                    {
                        "detail": "You do not have permission to pay this salesperson's commission."
                    },
                    status=status.HTTP_403_FORBIDDEN,
                )

            commission = Commission.objects.get(
                distributor=distributor, sales_person=salesperson
            )

            # Logic to mark the commission as paid
            commission.paid = (
                True  # Assuming there's a 'paid' field in the Commission model
            )
            commission.save()  # Save the updated commission record

            # Optionally, update the salesperson's total commission amount
            # Assuming 'amount' is the commission amount
            salesperson.commission_amount += commission.amount
            salesperson.save()  # Save the updated salesperson

            return Response(
                {"detail": "Commission marked as paid."}, status=status.HTTP_200_OK
            )

        except User.DoesNotExist:
            return Response(
                {"detail": "Salesperson not found."}, status=status.HTTP_404_NOT_FOUND
            )
        except Commission.DoesNotExist:
            return Response(
                {"detail": "Commission not found for this salesperson."},
                status=status.HTTP_404_NOT_FOUND,
            )
        except ValueError as e:
            return Response({"detail": str(e)}, status=status.HTTP_400_BAD_REQUEST)


class ProductListView(generics.ListAPIView):
    serializer_class = ProductSerializer

    def get_queryset(self):
        user = self.request.user
        if user.role in [
            "Franchise",
            "SalesPerson",
            "Distributor",
            "SuperAdmin",
            "Offline_SalesPerson",
        ]:
            include_status = user.role == "SuperAdmin"
            inventory_qs = get_inventory_by_user_role(user)
            return format_product_inventory_list(
                inventory_qs, include_status=include_status
            )
        return Product.objects.none()

    def list(self, request, *args, **kwargs):
        queryset = self.get_queryset()
        if isinstance(queryset, list):  # If it's our custom product list
            return Response(queryset)
        return super().list(request, *args, **kwargs)


class InventoryDetailView(generics.RetrieveUpdateDestroyAPIView):
    queryset = Inventory.objects.all()
    serializer_class = InventorySerializer
    # permission_classes = [IsAuthenticated]

    def get_queryset(self):
        return get_inventory_by_user_role(self.request.user)

    def perform_update(self, serializer):
        inventory_item = self.get_object()
        user = self.request.user

        # Retrieve the new quantity from the request data
        new_quantity = self.request.data.get("new_quantity")
        # Create a log entry before updating
        InventoryChangeLog.objects.create(
            inventory=inventory_item,
            user=user,
            old_quantity=inventory_item.quantity,
            new_quantity=new_quantity
            if new_quantity is not None
            else inventory_item.quantity,
            action="update",
        )

        # Update the inventory item's quantity if new_quantity is provided
        if new_quantity is not None:
            inventory_item.quantity = new_quantity

        # Save the updated inventory item using the serializer
        serializer.save(quantity=inventory_item.quantity)

    def perform_destroy(self, instance):
        user = self.request.user

        # Create a log entry before deleting
        InventoryChangeLog.objects.create(
            inventory=instance,
            user=user,
            old_quantity=instance.quantity,
            new_quantity=0,
            action="deleted",
        )

        # Perform the deletion
        instance.delete()


class InventoryChangeLogView(generics.ListAPIView):
    serializer_class = InventoryChangeLogSerializer
    queryset = InventoryChangeLog.objects.all()

    def get_queryset(self):
        # Use 'pk' instead of 'id'
        inventory_pk = self.kwargs.get("pk")
        if inventory_pk is not None:
            logs = InventoryChangeLog.objects.filter(
                inventory__id=inventory_pk
            )  # Filter by inventory PK
            return logs
        # Return an empty queryset if 'pk' is not provided
        return InventoryChangeLog.objects.none()


class Inventorylogs(generics.ListAPIView):
    serializer_class = InventoryChangeLogSerializer
    queryset = InventoryChangeLog.objects.all().order_by("-id")
    pagination_class = CustomPagination


class InventoryRequestFilterSet(django_filters.FilterSet):
    status = django_filters.CharFilter(field_name="status", lookup_expr="icontains")

    class Meta:
        model = InventoryRequest
        fields = {
            "status": ["icontains"],
        }


class InventoryRequestView(generics.ListCreateAPIView):
    serializer_class = InventoryRequestSerializer
    filter_backends = [DjangoFilterBackend]
    pagination_class = CustomPagination
    filterset_class = InventoryRequestFilterSet

    def get_queryset(self):
        user = self.request.user
        if user.role == "SuperAdmin":
            return InventoryRequest.objects.all().order_by("-id")
        elif user.role == "Franchise":
            return InventoryRequest.objects.filter(
                franchise=getattr(user, "franchise", None)
            ).order_by("-id")
        return InventoryRequest.objects.none()

    def perform_create(self, serializer):
        user = self.request.user
        factory = getattr(user, "factory", None)
        serializer.save(user=user, factory=factory)


class InventoryRequestDetailView(generics.RetrieveUpdateDestroyAPIView):
    queryset = InventoryRequest.objects.all()
    serializer_class = InventoryRequestSerializer
    # permission_classes = [IsAuthenticated]

    def patch(self, request, *args, **kwargs):
        partial = True  # Allow partial updates
        return self.update(request, *args, partial=partial, **kwargs)

    def perform_update(self, serializer):
        instance = serializer.instance
        old_status = instance.status
        new_status = self.request.data.get("status")
        total_amount = self.request.data.get("total_amount")

        if total_amount is not None:
            instance.total_amount = total_amount

        if new_status == "Accepted" and old_status != "Accepted":
            with transaction.atomic():
                # Process items from InventoryRequestItem (Multi-product support)
                request_items = instance.request_items.all()
                processed_anything = False

                for item in request_items:
                    source_inventory = None
                    if instance.factory:
                        try:
                            source_inventory = Inventory.objects.get(
                                factory=instance.factory,
                                product=item.product,
                                status="ready_to_dispatch",
                            )
                        except Inventory.DoesNotExist:
                            raise serializers.ValidationError(
                                f"Factory inventory not found for product {item.product.name}"
                            )

                    if source_inventory:
                        if source_inventory.quantity < item.quantity:
                            raise serializers.ValidationError(
                                f"Insufficient quantity in source inventory for {item.product.name}. Available: {source_inventory.quantity}"
                            )

                        # Deduct from source
                        old_source_qty = source_inventory.quantity
                        source_inventory.quantity -= item.quantity
                        source_inventory.save()

                        InventoryChangeLog.objects.create(
                            inventory=source_inventory,
                            user=self.request.user,
                            old_quantity=old_source_qty,
                            new_quantity=source_inventory.quantity,
                            action="update",
                        )

                    # Destination: Franchise
                    if instance.franchise:
                        dest_inventory, created = Inventory.objects.get_or_create(
                            franchise=instance.franchise,
                            product=item.product,
                            status="ready_to_dispatch",
                            defaults={"quantity": 0},
                        )

                        old_dest_qty = dest_inventory.quantity
                        dest_inventory.quantity += item.quantity
                        dest_inventory.save()

                        InventoryChangeLog.objects.create(
                            inventory=dest_inventory,
                            user=self.request.user,
                            old_quantity=old_dest_qty,
                            new_quantity=dest_inventory.quantity,
                            action="update",
                        )
                    processed_anything = True

                if not processed_anything:
                    raise serializers.ValidationError("Request has no products.")

                instance.status = "Accepted"
                instance.save()
        else:
            if new_status is not None:
                instance.status = new_status
            instance.save()


class AllProductFilterSet(django_filters.FilterSet):
    status = django_filters.CharFilter(field_name="status", lookup_expr="icontains")

    class Meta:
        model = Product
        fields = ["status"]


class AllProductsListView(generics.ListCreateAPIView):
    serializer_class = ProductSerializer
    queryset = Product.objects.all()
    filter_backends = [
        DjangoFilterBackend,
        rest_filters.SearchFilter,
        rest_filters.OrderingFilter,
    ]
    search_fields = ["name"]
    ordering_fields = ["name", "id"]
    pagination_class = CustomPagination
    filterset_class = AllProductFilterSet

    def get_queryset(self):
        user = self.request.user
        if user.is_authenticated and user.role == "SuperAdmin":
            return Product.objects.all()
        return Product.objects.filter(is_factory_ingredient=False)

    def perform_create(self, serializer):
        user = self.request.user
        if user.role != "SuperAdmin":
            raise serializers.ValidationError("Only SuperAdmin can create products")
        serializer.save()

    def list(self, request, *args, **kwargs):
        queryset = self.get_queryset()
        if isinstance(queryset, list):  # If it's our custom product list
            return Response(queryset)
        # Otherwise, use default serializer behavior
        return super().list(request, *args, **kwargs)


class UserInventoryLogs(generics.ListAPIView):
    serializer_class = InventoryChangeLogSerializer
    pagination_class = CustomPagination
    permission_classes = [IsAuthenticated]
    filter_backends = [DjangoFilterBackend]
    filterset_class = UserInventoryLogFilter

    def get_queryset(self):
        user = self.request.user
        base_queryset = InventoryChangeLog.objects.select_related(
            "inventory",
            "inventory__product",
            "inventory__factory",
            "inventory__distributor",
            "inventory__franchise",
            "user",
        ).order_by("-id")

        if user.role == "SalesPerson":
            return base_queryset.filter(user=user)

        if user.role == "InventorySupervisor":
            return base_queryset

        owner, owner_field = get_owner_by_role(user)
        if owner and owner_field:
            filter_kwargs = {f"inventory__{owner_field}": owner}
            return base_queryset.filter(**filter_kwargs)

        return InventoryChangeLog.objects.none()


class RawMaterialListView(generics.ListAPIView):
    serializer_class = RawMaterialSerializer
    permission_classes = [IsAuthenticated]

    def get_queryset(self):
        user = self.request.user

        # Only SuperAdmin can access raw materials
        if user.role == "SuperAdmin":
            return Inventory.objects.filter(factory=user.factory, status="raw_material")

        # Return empty queryset for all other roles
        return Inventory.objects.none()

    def list(self, request, *args, **kwargs):
        if request.user.role != "SuperAdmin":
            return Response(
                {"detail": "Only SuperAdmin can access raw materials."},
                status=status.HTTP_403_FORBIDDEN,
            )

        queryset = self.get_queryset()
        serializer = self.get_serializer(queryset, many=True)

        return Response({"count": queryset.count(), "results": serializer.data})


class PromoCodeListCreateView(generics.ListCreateAPIView):
    queryset = PromoCode.objects.all()
    serializer_class = PromoCodeSerializer

    def get_queryset(self):
        # user = self.request.user
        user = CustomUser.objects.get(id=1)
        if user.role == "SuperAdmin":
            return PromoCode.objects.all()
        return PromoCode.objects.filter(
            is_active=True,
            valid_from__lte=timezone.now(),
            valid_until__gte=timezone.now(),
        )


class PromoCodeDetailView(generics.RetrieveUpdateDestroyAPIView):
    queryset = PromoCode.objects.all()
    serializer_class = PromoCodeSerializer


class ValidatePromoCodeView(generics.GenericAPIView):
    permission_classes = [IsAuthenticated]

    def post(self, request):
        promo_code = request.data.get("promo_code")
        if not promo_code:
            return Response(
                {"error": "Promo code is required"}, status=status.HTTP_400_BAD_REQUEST
            )

        try:
            promo_code_instance = PromoCode.objects.get(
                code=promo_code,
                is_active=True,
                valid_from__lte=timezone.now(),
                valid_until__gte=timezone.now(),
            )
            if (
                promo_code_instance.max_uses
                and promo_code_instance.times_used >= promo_code_instance.max_uses
            ):
                return Response(
                    {"error": "Promo code has reached its maximum usage limit"},
                    status=status.HTTP_400_BAD_REQUEST,
                )

            return Response({
                "valid": True,
                "code": promo_code_instance.code,
                "discount_percentage": promo_code_instance.discount_percentage,
                "message": "Promo code applied successfully",
            })

        except PromoCode.DoesNotExist:
            return Response(
                {"error": "Invalid promo code"}, status=status.HTTP_400_BAD_REQUEST
            )


class OrderDetailUpdateView(generics.RetrieveUpdateAPIView):
    queryset = Order.objects.all()
    serializer_class = OrderSerializer
    permission_classes = [IsAuthenticated]
    parser_classes = (JSONParser, FormParser, MultiPartParser)

    def get_queryset(self):
        """Filter orders based on user role"""
        user = self.request.user
        if user.role == "SuperAdmin":
            return Order.objects.filter(factory=user.factory)
        elif user.role == "Distributor":
            return Order.objects.filter(distributor=user.distributor)
        elif user.role in ["Franchise", "SalesPerson", "Packaging"]:
            return Order.objects.filter(franchise=user.franchise)
        elif user.role == "YDM_Logistics":
            return Order.objects.filter(logistics="YDM")

        return Order.objects.none()

    def update(self, request, *args, **kwargs):
        try:
            instance = self.get_object()
            old_status = instance.order_status
            previous_logistics = instance.logistics
            comment = request.data.get("comment", None)
            # Create a dictionary only with fields that are actually provided in the request
            modified_data = {}

            # Handle order products separately
            order_products = None

            logistics = request.data.get("logistics", None) or None
            order_status = request.data.get("order_status", None) or None
            if logistics is not None or order_status is not None:
                resolved_logistics, resolved_status = (
                    resolve_order_logistics_and_status(
                        logistics,
                        order_status,
                        old_status,
                        current_logistics=previous_logistics,
                    )
                )
                modified_data["logistics"] = resolved_logistics
                modified_data["order_status"] = resolved_status

            # Check if order_products is provided and parse it
            if "order_products" in request.data:
                order_products, error_resp = parse_order_products(request.data)
                if error_resp:
                    return Response(error_resp, status=status.HTTP_400_BAD_REQUEST)

            # ----------------------------
            # 2️⃣ Handle free delivery toggle
            # ----------------------------
            if "is_delivery_free" in request.data:
                handle_free_delivery_toggle(
                    instance, request.data.get("is_delivery_free")
                )
                modified_data["is_delivery_free"] = instance.is_delivery_free

            # Only include fields that are actually provided in the request
            fields_to_check = [
                "full_name",
                "city",
                "delivery_address",
                "landmark",
                "phone_number",
                "alternate_phone_number",
                "delivery_charge",
                "payment_method",
                "total_amount",
                "promo_code",
                "remarks",
                "location",
                "bill_no",
                "prepaid_amount",
                "delivery_type",
                "country_code",
                "created_at",
                "updated_at",
            ]

            for field in fields_to_check:
                if field in request.data:
                    modified_data[field] = request.data.get(field)

            # Handle payment screenshot if provided
            if "payment_screenshot" in request.FILES:
                modified_data["payment_screenshot"] = request.FILES[
                    "payment_screenshot"
                ]
            elif request.data.get("payment_screenshot"):
                modified_data["payment_screenshot"] = request.data.get(
                    "payment_screenshot"
                )

            # Validate promo code if provided
            if "promo_code" in modified_data:
                promo_code = modified_data["promo_code"]
                try:
                    promo_code_instance = PromoCode.objects.get(
                        code=promo_code,
                        is_active=True,
                        valid_from__lte=timezone.now(),
                        valid_until__gte=timezone.now(),
                    )
                    if (
                        promo_code_instance.max_uses
                        and promo_code_instance.times_used
                        >= promo_code_instance.max_uses
                    ):
                        return Response(
                            {"error": "Promo code has reached its maximum usage limit"},
                            status=status.HTTP_400_BAD_REQUEST,
                        )
                except PromoCode.DoesNotExist:
                    return Response(
                        {"error": "Invalid promo code"},
                        status=status.HTTP_400_BAD_REQUEST,
                    )

            # Update the instance with only the modified fields
            serializer = self.get_serializer(instance, data=modified_data, partial=True)
            serializer.is_valid(raise_exception=True)

            # ---------------------------------------------------------
            # 3️⃣ Handle order update, inventory sync, and YDM push atomically
            # ---------------------------------------------------------
            inventoried_statuses = [
                "Pending",
                "Processing",
                "Verified",
                "Confirmed",
                "Sent to Dash",
                "Sent to YDM",
                "Sent to Daraz",
                "Sent to PicknDrop",
                "Sent to Pathao",
                "Delivered",
                "Indrive",
                "Out For Delivery",
                "Rescheduled",
            ]

            return_statuses = [
                "Cancelled",
                "Returned By Customer",
                "Returned By Dash",
                "Returned By YDM",
                "Returned By PicknDrop",
                "Returned By Daraz",
                "Returned By Pathao",
            ]

            with transaction.atomic():
                order = serializer.save()

                old_status_sync = instance.order_status
                new_status_sync = modified_data.get("order_status", old_status_sync)

                was_active = old_status_sync in inventoried_statuses
                is_active = new_status_sync in inventoried_statuses

                is_returning = new_status_sync in return_statuses
                was_returning = old_status_sync in return_statuses

                products_updated = order_products is not None
                status_changed = new_status_sync != old_status_sync

                if products_updated:
                    # If it was active, restore the OLD products back to stock
                    if was_active:
                        restore_order_inventory(instance, request.user)

                    # Delete existing products
                    instance.order_products.all().delete()

                    # Create new products and deduct if NEW status is active
                    for product_data in order_products:
                        qty = int(product_data["quantity"])
                        inv_id = product_data["product_id"]

                        OrderProduct.objects.create(
                            order=instance, product_id=inv_id, quantity=qty
                        )

                        if is_active:
                            deduct_single_inventory_item(
                                request.user, instance, inv_id, qty
                            )

                elif status_changed:
                    # Scenario: Products didn't change, but status moved
                    if was_active and is_returning:
                        # Moving from Active -> Return/Cancelled
                        # Restore CURRENT products to stock
                        restore_order_inventory(instance, request.user)

                    elif was_returning and not is_returning:
                        # Moving from Return/Cancelled -> Any other stage
                        # Deduct CURRENT products from stock
                        deduct_order_inventory(order, request.user)

                # Push to YDM & clear stale Daraz tracking/package codes if transitioning to YDM
                sync_order_to_ydm_if_needed(order, old_status, previous_logistics)

                new_status = order.order_status
                create_order_log(
                    order, old_status, new_status, user=request.user, comment=comment
                )

                # Update promo code usage if changed and provided
                if (
                    "promo_code" in modified_data
                    and instance.promo_code != promo_code_instance
                ):
                    if instance.promo_code:
                        # Decrease usage count of old promo code
                        instance.promo_code.times_used -= 1
                        instance.promo_code.save()

                    # Increase usage count of new promo code
                    promo_code_instance.times_used += 1
                    promo_code_instance.save()

                    # Update order's promo code
                    instance.promo_code = promo_code_instance
                    instance.save()

            order.refresh_from_db()
            return Response(self.get_serializer(order).data)

        except ValidationError as e:
            detail = (
                e.detail[0] if isinstance(e.detail, list) and e.detail else e.detail
            )
            return Response(
                {"error": str(detail), "detail": e.detail},
                status=status.HTTP_400_BAD_REQUEST,
            )
        except Exception as e:
            return Response(
                {"error": f"Failed to update order: {str(e)}"},
                status=status.HTTP_400_BAD_REQUEST,
            )


class InventoryCheckView(generics.GenericAPIView):
    permission_classes = [IsAuthenticated]

    def _get_low_quantity_items(self, inventory_queryset, critical_threshold=50):
        """Helper method to get low quantity items from inventory queryset"""
        low_quantity_items = []
        for item in inventory_queryset:
            if item.quantity < critical_threshold:
                low_quantity_items.append({
                    "product_name": item.product.name,
                    "quantity": item.quantity,
                    "status": "critical" if item.quantity <= 25 else "low",
                })
        return sorted(low_quantity_items, key=lambda x: x["quantity"])

    def _format_inventory_response(self, low_quantity_items):
        """Helper method to format inventory response"""
        return {
            "low_quantity_items": low_quantity_items,
            "total_low_items": len(low_quantity_items),
        }

    def _get_inventory_by_owner(self, owner_type, owner):
        """Helper method to get inventory by owner type"""
        return Inventory.objects.filter(**{owner_type: owner})

    def get(self, request):
        franchise = request.query_params.get("franchise")
        user = self.request.user
        critical_threshold = 50

        try:
            if user.role == "SuperAdmin":
                if franchise:
                    inventory_items = self._get_inventory_by_owner(
                        "franchise", franchise
                    )
                    low_quantity_items = self._get_low_quantity_items(
                        inventory_items, critical_threshold
                    )
                    return Response(self._format_inventory_response(low_quantity_items))

                response_data = {
                    "factory": {"low_quantity_items": [], "total_low_items": 0},
                    "franchises": {},
                }

                # Get factory inventory
                factory_inventory = self._get_inventory_by_owner(
                    "factory", user.factory
                )
                factory_low_items = self._get_low_quantity_items(
                    factory_inventory, critical_threshold
                )
                response_data["factory"].update(
                    self._format_inventory_response(factory_low_items)
                )

                # Get franchise inventory
                for fran in Franchise.objects.filter(distributor__factory=user.factory):
                    fran_inventory = self._get_inventory_by_owner("franchise", fran)
                    fran_low_items = self._get_low_quantity_items(
                        fran_inventory, critical_threshold
                    )
                    if fran_low_items:
                        response_data["franchises"][fran.name] = (
                            self._format_inventory_response(fran_low_items)
                        )

                return Response(response_data)

            elif user.role == "Distributor":
                inventory_items = self._get_inventory_by_owner(
                    "distributor", user.distributor
                )
                low_quantity_items = self._get_low_quantity_items(
                    inventory_items, critical_threshold
                )
                return Response(self._format_inventory_response(low_quantity_items))

            elif user.role in ["Franchise", "SalesPerson", "Packaging"]:
                inventory_items = self._get_inventory_by_owner(
                    "franchise", user.franchise
                )
                low_quantity_items = self._get_low_quantity_items(
                    inventory_items, critical_threshold
                )
                return Response(self._format_inventory_response(low_quantity_items))

            else:
                return Response(
                    {"error": "Unauthorized access"}, status=status.HTTP_403_FORBIDDEN
                )

        except Exception as e:
            return Response(
                {"error": f"Failed to check inventory: {str(e)}"},
                status=status.HTTP_400_BAD_REQUEST,
            )


class SearchInJSONFieldFilter(DjangoFilterBackend):
    def filter_queryset(self, request, queryset, view):
        queryset = super().filter_queryset(request, queryset, view)
        search_query = request.query_params.get("search", "").strip().lower()
        if not search_query:
            return queryset

        filtered_queryset = []

        for location in queryset:
            match_in_name = search_query in location.name.lower()
            match_in_coverage = any(
                search_query in area.lower() for area in location.coverage_areas
            )

            if match_in_name or match_in_coverage:
                filtered_queryset.append(location)

        return filtered_queryset


class LocationFilter(django_filters.FilterSet):
    logistics = django_filters.CharFilter(
        field_name="logistics", lookup_expr="icontains"
    )

    class Meta:
        model = Location
        fields = ["logistics"]


class LocationSearchAPIView(generics.ListAPIView):
    queryset = Location.objects.all()
    serializer_class = LocationSerializer
    filter_backends = [SearchInJSONFieldFilter]
    filterset_class = LocationFilter


class LocationUploadView(APIView):
    serializer_class = FileUploadSerializer

    def post(self, request):
        serializer = self.serializer_class(data=request.data)
        if not serializer.is_valid():
            return Response(serializer.errors, status=400)

        uploaded_file = serializer.validated_data.get("file")
        logistics_choice = serializer.validated_data.get("logistics")

        filename = uploaded_file.name.lower()

        try:
            # Initialize storage for parsed rows
            rows = []
            if filename.endswith(".xlsx"):
                # Read Excel file in-memory
                wb = openpyxl.load_workbook(uploaded_file, read_only=True)
                sheet = wb.active
                headers = [cell.value for cell in sheet[1]]

                loc_idx = headers.index("Location Name")
                area_idx = headers.index("Coverage Area")

                for row in sheet.iter_rows(min_row=2, values_only=True):
                    # Validate row length before indexing to prevent "tuple index out of range"
                    if len(row) > max(loc_idx, area_idx):
                        rows.append([row[loc_idx], row[area_idx]])

            elif filename.endswith(".csv"):
                # Read CSV file in-memory
                decoded_file = uploaded_file.read().decode("utf-8")
                io_string = io.StringIO(decoded_file)
                reader = csv.reader(io_string)
                headers = next(reader)

                loc_idx = headers.index("Location Name")
                area_idx = headers.index("Coverage Area")

                for row in reader:
                    # Validate row length before indexing to prevent "tuple index out of range"
                    if len(row) > max(loc_idx, area_idx):
                        rows.append([row[loc_idx], row[area_idx]])

            else:
                return Response(
                    {"error": "Unsupported file type. Use .xlsx or .csv"}, status=400
                )

        except Exception as e:
            return Response({"error": f"Failed to process file: {str(e)}"}, status=400)

        # Save to DB
        created, updated = 0, 0
        for location_name, coverage_raw in rows:
            if not location_name or not coverage_raw:
                continue

            location_name = str(location_name).strip()
            coverage_list = [
                area.strip() for area in str(coverage_raw).split(",") if area.strip()
            ]

            location, is_created = Location.objects.get_or_create(
                name=location_name, logistics=logistics_choice
            )

            if is_created:
                location.coverage_areas = coverage_list
                created += 1
            else:
                # Merge new areas without duplicates
                merged = list(set(location.coverage_areas + coverage_list))
                if merged != location.coverage_areas:
                    location.coverage_areas = merged
                    updated += 1

            location.save()

        return Response(
            {
                "message": "Upload successful",
                "locations_created": created,
                "locations_updated": updated,
            },
            status=201,
        )


@csrf_exempt
def switch_db(request):
    if request.method != "POST":
        return JsonResponse({"error": "Only POST allowed"}, status=405)

    try:
        data = json.loads(request.body)
    except json.JSONDecodeError:
        return JsonResponse({"error": "Invalid JSON body"}, status=400)

    demo = data.get("demo_data", None)
    print("demo", demo)
    if demo is None:
        return JsonResponse(
            {"error": 'Missing "demo_data" key in request body'}, status=400
        )
    if isinstance(demo, str):
        demo = demo.lower() == "true"
    print("demo", demo)

    if not isinstance(demo, bool):
        return JsonResponse(
            {"error": '"demo_data" must be a boolean (true or false)'}, status=400
        )

    try:
        # Set demo_data in both databases as per your logic
        main_config = DatabaseMode.objects.using("default").get_or_create(pk=1)[0]
        demo_config = DatabaseMode.objects.using("demo").get_or_create(pk=1)[0]

        if demo:
            main_config.demo_data = False
            demo_config.demo_data = True
            main_config.save(using="default")
            demo_config.save(using="demo")
            set_current_db_name(True)  # Switch to demo
            current_mode = "demo"
        else:
            main_config.demo_data = False
            demo_config.demo_data = True
            main_config.save(using="default")
            demo_config.save(using="demo")
            set_current_db_name(False)  # Switch to main
            current_mode = "main"

        return JsonResponse(
            {
                "message": f"Switched to {current_mode} database",
                "current_mode": current_mode,
                "success": True,
            },
            status=200,
        )

    except Exception as e:
        return JsonResponse(
            {"error": f"Failed to switch database: {str(e)}"}, status=500
        )


@method_decorator(csrf_exempt, name="dispatch")
class CurrentDatabaseModeView(APIView):
    """
    Returns which database is currently active.
    Response: { "is_demodatabase": true/false }
    """

    def get(self, request):
        try:
            # Use your middleware's getter to check which DB is active
            is_demo = get_current_db_name() == "demo"
            return Response({"is_demodatabase": is_demo})
        except Exception as e:
            return Response({"error": str(e)}, status=500)


class InventoryDateSnapshotView(generics.GenericAPIView):
    """
    Get inventory snapshot at end of a specific date

    Usage Examples:
    - GET /api/inventory-date-snapshot/?date=2024-01-15
    - GET /api/inventory-date-snapshot/?date=2024-01-15&product_id=1
    - GET /api/inventory-date-snapshot/?date=2024-01-15&status=ready_to_dispatch

    Returns: All inventory items with their quantities as they were at the end of the specified date
    """

    permission_classes = [IsAuthenticated]
    serializer_class = InventorySnapshotSerializer

    def get(self, request, *args, **kwargs):
        # Get query parameters
        date_param = request.query_params.get("date")
        product_id = request.query_params.get("product_id")
        inventory_status = request.query_params.get("status")

        if not date_param:
            return Response(
                {
                    "error": "Date parameter is required. Format: YYYY-MM-DD",
                    "example": "GET /api/inventory-date-snapshot/?date=2024-01-15",
                },
                status=status.HTTP_400_BAD_REQUEST,
            )

        # Parse the date
        try:
            target_date = parse_date(date_param)
            if not target_date:
                # Try parsing as datetime and extract date
                target_datetime = parse_datetime(date_param)
                if target_datetime:
                    target_date = target_datetime.date()
                else:
                    raise ValueError("Invalid date format")
        except (ValueError, TypeError):
            return Response(
                {
                    "error": "Invalid date format. Use YYYY-MM-DD",
                    "examples": ["2024-01-15", "2024-12-31"],
                },
                status=status.HTTP_400_BAD_REQUEST,
            )

        # Set end of day for the target date (23:59:59)
        end_of_day = timezone.make_aware(datetime.combine(target_date, time.max))

        user = request.user
        snapshot_data = []

        # Build role-based inventory filter
        try:
            inventory_queryset = self._get_user_inventories(
                user, end_of_day, product_id, inventory_status
            )
        except ValueError as e:
            return Response({"error": str(e)}, status=status.HTTP_403_FORBIDDEN)

        # Process each inventory item
        for inventory in inventory_queryset:
            snapshot_item = self._get_inventory_snapshot_item(inventory, end_of_day)
            if snapshot_item:
                snapshot_data.append(snapshot_item)

        # Sort by product name for consistency
        snapshot_data.sort(key=lambda x: x["product_name"])

        return Response({"results": snapshot_data})

    def _get_user_inventories(
        self, user, end_of_day, product_id=None, inventory_status=None
    ):
        """Get inventories based on user role and filters"""

        # Base filter - only inventories that existed by the target date
        base_filter = Q(created_at__lte=end_of_day)

        # Apply role-based filtering
        if not hasattr(user, "role"):
            raise ValueError("User role not found")

        if user.role == "SuperAdmin":
            if hasattr(user, "factory"):
                base_filter &= Q(factory=user.factory)
            else:
                raise ValueError("SuperAdmin user must have factory assigned")

        elif user.role == "Distributor":
            if hasattr(user, "distributor"):
                base_filter &= Q(distributor=user.distributor)
            else:
                raise ValueError("Distributor user must have distributor assigned")

        elif user.role == "Franchise":
            if hasattr(user, "franchise"):
                base_filter &= Q(franchise=user.franchise)
            else:
                raise ValueError("Franchise user must have franchise assigned")

        elif user.role == "SalesPerson":
            # For sales person, get inventories they have interacted with
            inventory_ids = (
                InventoryChangeLog.objects
                .filter(user=user, changed_at__lte=end_of_day)
                .values_list("inventory_id", flat=True)
                .distinct()
            )
            base_filter &= Q(id__in=inventory_ids)
        else:
            raise ValueError(f"Invalid user role: {user.role}")

        # Apply additional filters
        if product_id:
            base_filter &= Q(product_id=product_id)
        if inventory_status:
            base_filter &= Q(status=inventory_status)

        return Inventory.objects.filter(base_filter).select_related(
            "product", "factory", "distributor", "franchise"
        )

    def _get_inventory_snapshot_item(self, inventory, end_of_day):
        """Get snapshot data for a single inventory item"""

        # Get the latest change log for this inventory up to the target date
        latest_log = (
            InventoryChangeLog.objects
            .filter(inventory=inventory, changed_at__lte=end_of_day)
            .order_by("-changed_at")
            .first()
        )

        if latest_log:
            # Use quantity from the latest log
            current_quantity = latest_log.new_quantity
        else:
            # If no change logs exist up to this date, check if inventory existed
            if inventory.created_at <= end_of_day:
                # Use the original quantity from inventory
                current_quantity = inventory.quantity
            else:
                # Skip this inventory as it didn't exist at the target date
                return None

        return {
            "inventory_id": inventory.id,
            "product_id": inventory.product.id,
            "product_name": inventory.product.name,
            "quantity": current_quantity,
        }

    def _get_location_info(self, inventory):
        """Get location type and name for inventory"""
        if inventory.factory:
            return "Factory", str(inventory.factory)
        elif inventory.distributor:
            return "Distributor", str(inventory.distributor)
        elif inventory.franchise:
            return "Franchise", str(inventory.franchise)
        else:
            return "Unknown", "No Location Set"


class BulkUpdateFranchiseOrderDateView(APIView):
    """
    API to bulk update today's franchise orders to a specific date.
    """

    permission_classes = []  # No permission required as per request
    serializer_class = BulkOrderDateUpdateSerializer

    def post(self, request, *args, **kwargs):
        serializer = self.serializer_class(data=request.data)
        if serializer.is_valid():
            target_date = serializer.validated_data["target_date"]
            franchise_id = serializer.validated_data.get("franchise_id")

            # Determine franchise
            franchise = None
            if franchise_id:
                try:
                    franchise = franchise_id
                except Franchise.DoesNotExist:
                    return Response(
                        {"error": "Franchise not found"},
                        status=status.HTTP_404_NOT_FOUND,
                    )
            elif request.user.is_authenticated and hasattr(request.user, "franchise"):
                franchise = request.user.franchise
            elif request.user.is_authenticated and request.user.role == "Franchise":
                # Fallback if hasattr fails but role is correct (should be covered by hasattr)
                try:
                    franchise = request.user.franchise
                except Exception:
                    pass

            if not franchise:
                return Response(
                    {
                        "error": "Franchise identifier required (franchise_id or authenticated franchise user)"
                    },
                    status=status.HTTP_400_BAD_REQUEST,
                )

            # Get today's date
            today = timezone.now().date()

            # Find orders created today by this franchise
            orders = Order.objects.filter(franchise=franchise, created_at__date=today)

            orders_count = orders.count()

            if orders_count == 0:
                return Response(
                    {
                        "message": f"No orders found for franchise {franchise.name} created on {today}"
                    },
                    status=status.HTTP_404_NOT_FOUND,
                )

            # Update orders
            # preserving time component of created_at but changing date
            updated_orders = []
            for order in orders:
                # Update date field
                order.date = target_date

                # Update created_at date part, keeping time part
                current_time = (
                    order.created_at.time()
                    if order.created_at
                    else timezone.now().time()
                )
                # Construct new datetime with target date and old time
                # We need to make it timezone aware
                new_dt = datetime.combine(target_date, current_time)
                if timezone.is_naive(new_dt):
                    new_dt = timezone.make_aware(new_dt)

                order.created_at = new_dt
                updated_orders.append(order)

            # Bulk update
            Order.objects.bulk_update(updated_orders, ["date", "created_at"])

            return Response(
                {
                    "message": f"Successfully updated {orders_count} orders to date {target_date}",
                    "franchise": franchise.name,
                    "updated_count": orders_count,
                    "target_date": target_date,
                },
                status=status.HTTP_200_OK,
            )
        return Response(serializer.errors, status=status.HTTP_400_BAD_REQUEST)


class FactoryInventoryUsageView(APIView):
    permission_classes = [IsAuthenticated]

    def post(self, request, *args, **kwargs):
        user = request.user
        if not user.factory:
            return Response(
                {
                    "error": "Only users with an assigned factory can use factory inventory."
                },
                status=status.HTTP_403_FORBIDDEN,
            )

        inventory_data = request.data
        if not isinstance(inventory_data, list):
            return Response(
                {"error": "Expected a list of inventory usage details."},
                status=status.HTTP_400_BAD_REQUEST,
            )

        try:
            with transaction.atomic():
                for item in inventory_data:
                    inventory_id = item.get("inventory_id")
                    quantity_to_deduct = item.get("quantity")

                    if not inventory_id or quantity_to_deduct is None:
                        raise ValueError(
                            "inventory_id and quantity are required for each item."
                        )

                    try:
                        quantity_to_deduct = int(quantity_to_deduct)
                        if quantity_to_deduct <= 0:
                            raise ValueError("Quantity must be a positive integer.")
                    except (ValueError, TypeError):
                        raise ValueError("Invalid quantity format.")

                    try:
                        inventory_item = Inventory.objects.get(
                            id=inventory_id, factory=user.factory
                        )
                    except Inventory.DoesNotExist:
                        raise ValueError(
                            f"Inventory item with ID {inventory_id} not found in your factory."
                        )

                    if inventory_item.quantity < quantity_to_deduct:
                        raise ValueError(
                            f"Insufficient inventory for {inventory_item.product.name}. Available: {inventory_item.quantity}, Requested: {quantity_to_deduct}"
                        )

                    old_quantity = inventory_item.quantity
                    inventory_item.quantity -= quantity_to_deduct
                    inventory_item.save()

                    InventoryChangeLog.objects.create(
                        inventory=inventory_item,
                        user=user,
                        old_quantity=old_quantity,
                        new_quantity=inventory_item.quantity,
                        action="update",
                    )

            return Response(
                {"message": "Inventory updated successfully."},
                status=status.HTTP_200_OK,
            )

        except ValueError as e:
            return Response({"error": str(e)}, status=status.HTTP_400_BAD_REQUEST)
        except Exception as e:
            return Response(
                {"error": f"An unexpected error occurred: {str(e)}"},
                status=status.HTTP_500_INTERNAL_SERVER_ERROR,
            )


class HistoricalOrderPagination(PageNumberPagination):
    page_size_query_param = "page_size"
    max_page_size = 1000

    def paginate_queryset(self, queryset, request, view=None):
        count = queryset.count()

        # Change this to 12 when you want exactly 12 pages for the 12 salespersons
        target_pages = 12

        # The math to divide exactly into 'target_pages' pages is:
        # (count + target_pages - 1) // target_pages
        self.page_size = max(1, (count + target_pages - 1) // target_pages)

        return super().paginate_queryset(queryset, request, view)


class FranchiseHistoricalOrderView(generics.ListAPIView):
    """
    API to view order data of the franchise from 6 months ago.
    The data window rotates every day (sequential week rotation).
    Returns up to 250 records by default. Configurable via page_size.
    Restricted to specific roles.
    """

    serializer_class = OrderSerializer
    permission_classes = [IsAuthenticated]
    pagination_class = HistoricalOrderPagination

    def get_queryset(self):
        user = self.request.user

        # Restriction: Role must be Franchise or SalesPerson
        if user.role not in ["Franchise", "SalesPerson"]:
            return Order.objects.none()

        franchise = getattr(user, "franchise", None)

        # Calculation logic using HistoricalDataConfig
        config = HistoricalDataConfig.get_solo()
        today = timezone.now().date()

        # 1. Target month is months_ago from today
        target_month_start = (today - relativedelta(months=config.months_ago)).replace(
            day=1
        )

        # 2. Sequential daily rotation logic:
        # Each day past base_date increments effective_week by 1
        rotation_offset = (today - config.base_date).days
        effective_week = config.base_week + rotation_offset

        # Each rotation shows a 7-day window
        start_date = target_month_start + timedelta(days=(effective_week - 1) * 7)
        end_date = start_date + timedelta(days=6)

        return Order.objects.filter(
            franchise=franchise, date__range=[start_date, end_date]
        ).order_by("-id")

    def list(self, request, *args, **kwargs):
        user = self.request.user

        # Preliminary check for role
        if user.role not in ["Franchise", "SalesPerson"]:
            return Response(
                {"error": "Access restricted to Franchise and SalesPerson only."},
                status=status.HTTP_403_FORBIDDEN,
            )

        franchise = getattr(user, "franchise", None)
        queryset = self.filter_queryset(self.get_queryset())
        page = self.paginate_queryset(queryset)

        # Include range info in response for better UX
        config = HistoricalDataConfig.get_solo()
        today = timezone.now().date()
        target_month_start = (today - relativedelta(months=config.months_ago)).replace(
            day=1
        )

        rotation_offset = (today - config.base_date).days
        effective_week = config.base_week + rotation_offset

        start_date = target_month_start + timedelta(days=(effective_week - 1) * 7)
        end_date = start_date + timedelta(days=6)

        rotation_data = {
            "rotation_index": effective_week,
            "franchise": franchise.name if franchise else None,
            "date_range": {"start": start_date, "end": end_date},
        }

        if page is not None:
            serializer = self.get_serializer(page, many=True)
            response = self.get_paginated_response(serializer.data)
            # Add custom fields to paginated response
            response.data.update(rotation_data)
            return response

        serializer = self.get_serializer(queryset, many=True)
        response_data = {"count": queryset.count()}
        response_data.update(rotation_data)
        response_data["results"] = serializer.data
        return Response(response_data)


class OrderExportCSVView(generics.GenericAPIView):
    queryset = Order.objects.all()
    serializer_class = OrderExportSerializer

    def post(self, request, *args, **kwargs):
        serializer = self.get_serializer(data=request.data)
        serializer.is_valid(raise_exception=True)

        franchise = serializer.validated_data["franchise"]
        location_name = serializer.validated_data["location_name"]

        excluded_statuses = EXCLUDED_STATUSES

        # Filter orders
        orders = (
            Order.objects
            .filter(
                franchise=franchise,
                total_amount__lte=3650,
            )
            .exclude(order_status__in=excluded_statuses)
            .filter(
                Q(location__name__icontains=location_name)
                | Q(delivery_address__icontains=location_name)
            )
            .select_related("location")
        )

        if not orders.exists():
            return Response(
                {"detail": "No orders found matching the criteria."},
                status=status.HTTP_404_NOT_FOUND,
            )

        # Create the HttpResponse object with the appropriate CSV header.
        response = HttpResponse(content_type="text/csv")
        response["Content-Disposition"] = (
            f'attachment; filename="orders_export_{datetime.now().strftime("%Y%m%d_%H%M%S")}.csv"'
        )

        writer = csv.writer(response)
        writer.writerow(["Name", "Phone Number", "Location"])

        for order in orders:
            writer.writerow([
                order.full_name,
                order.phone_number,
                order.delivery_address if order.delivery_address else "N/A",
            ])

        return response


def _fetch_single_payment_screenshot(item):
    archive_path, screenshot_field, abs_url = item
    file_data = None

    # 1. Try reading via Storage / S3 API
    try:
        file_obj = screenshot_field.open("rb")
        file_data = file_obj.read()
        file_obj.close()
    except Exception:
        file_data = None

    # 2. Fallback: If S3 / Storage failed or file is missing, search in local media folder
    if not file_data and screenshot_field.name:
        clean_name = str(screenshot_field.name).lstrip("/")
        clean_relative_name = clean_name.replace("public/yachuSales/", "").replace(
            "yachuSales/", ""
        )
        file_basename = os.path.basename(clean_name)

        possible_local_paths = [
            os.path.join(settings.MEDIA_ROOT, clean_name),
            os.path.join(settings.MEDIA_ROOT, clean_relative_name),
            os.path.join(settings.MEDIA_ROOT, "payment_screenshots", file_basename),
            os.path.join(settings.BASE_DIR, "media", clean_name),
            os.path.join(settings.BASE_DIR, "media", clean_relative_name),
            os.path.join(
                settings.BASE_DIR, "media", "payment_screenshots", file_basename
            ),
            os.path.join(settings.BASE_DIR, clean_name),
        ]

        for path in possible_local_paths:
            if os.path.exists(path) and os.path.isfile(path):
                try:
                    with open(path, "rb") as f:
                        file_data = f.read()
                    if file_data:
                        break
                except Exception:
                    continue

    # 3. Fallback: Try downloading via HTTP URL if local media search also failed
    if not file_data and abs_url:
        try:
            req = urllib.request.Request(abs_url, headers={"User-Agent": "Mozilla/5.0"})
            with urllib.request.urlopen(req, timeout=5) as resp:
                file_data = resp.read()
        except Exception:
            pass

    return archive_path, file_data


class ExportPaymentScreenshotsView(generics.GenericAPIView):
    serializer_class = ExportPaymentScreenshotsSerializer

    def get(self, request, *args, **kwargs):
        return self._export_screenshots(request.query_params)

    def post(self, request, *args, **kwargs):
        return self._export_screenshots(request.data)

    def _export_screenshots(self, data):
        serializer = self.get_serializer(data=data)
        serializer.is_valid(raise_exception=True)

        franchise = serializer.validated_data.get("franchise")
        franchise_id = franchise.id if franchise else None

        if not franchise_id:
            raw_id = data.get("franchise_id") or data.get("franchise")
            if raw_id:
                try:
                    franchise_id = int(raw_id)
                except (ValueError, TypeError):
                    pass

        if not franchise_id:
            if hasattr(self.request.user, "franchise") and self.request.user.franchise:
                franchise_id = self.request.user.franchise.id
            else:
                return Response(
                    {"detail": "franchise is required."},
                    status=status.HTTP_400_BAD_REQUEST,
                )

        start_date = serializer.validated_data.get("start_date") or date(2025, 9, 25)
        end_date = serializer.validated_data.get("end_date") or timezone.localdate()

        orders = (
            Order.objects
            .filter(franchise_id=franchise_id)
            .filter(
                Q(created_at__date__gte=start_date, created_at__date__lte=end_date)
                | Q(date__gte=start_date, date__lte=end_date)
            )
            .exclude(Q(payment_screenshot="") | Q(payment_screenshot__isnull=True))
            .only("id", "order_code", "payment_screenshot", "created_at", "date")
            .order_by("id")
        )

        if not orders.exists():
            return Response(
                {
                    "detail": f"No payment screenshots found for franchise ID {franchise_id} between {start_date} and {end_date}."
                },
                status=status.HTTP_404_NOT_FOUND,
            )

        folder_name = f"payment_screenshots_franchise_{franchise_id}"
        date_file_counts = {}
        task_list = []

        for order in orders:
            if not order.payment_screenshot:
                continue

            orig_basename = os.path.basename(order.payment_screenshot.name)
            ext = os.path.splitext(orig_basename)[1]
            if not ext or len(ext) > 5:
                ext = ".jpg"

            if order.created_at:
                date_str = order.created_at.strftime("%Y-%m-%d")
            elif order.date:
                date_str = order.date.strftime("%Y-%m-%d")
            else:
                date_str = "unknown_date"

            if date_str in date_file_counts:
                date_file_counts[date_str] += 1
                image_name = f"{date_str}_{date_file_counts[date_str]}{ext}"
            else:
                date_file_counts[date_str] = 0
                image_name = f"{date_str}{ext}"

            archive_path = f"{folder_name}/{image_name}"

            abs_url = None
            if (
                hasattr(order.payment_screenshot, "url")
                and order.payment_screenshot.url
            ):
                url = order.payment_screenshot.url
                if not url.startswith("http"):
                    abs_url = self.request.build_absolute_uri(url)
                else:
                    abs_url = url

            task_list.append((archive_path, order.payment_screenshot, abs_url))

        if not task_list:
            return Response(
                {"detail": "No valid payment screenshot files found."},
                status=status.HTTP_404_NOT_FOUND,
            )

        buffer = io.BytesIO()
        added_files = 0

        with zipfile.ZipFile(buffer, "w", zipfile.ZIP_STORED) as zf:
            with ThreadPoolExecutor(max_workers=20) as executor:
                futures = [
                    executor.submit(_fetch_single_payment_screenshot, item)
                    for item in task_list
                ]
                for future in as_completed(futures):
                    try:
                        arc_path, data = future.result()
                        if data:
                            zf.writestr(arc_path, data)
                            added_files += 1
                    except Exception:
                        continue

        if added_files == 0:
            return Response(
                {
                    "detail": "Could not retrieve image data for any of the payment screenshots."
                },
                status=status.HTTP_404_NOT_FOUND,
            )

        buffer.seek(0)
        zip_filename = f"payment_screenshots_franchise_{franchise_id}_{start_date}_to_{end_date}.zip"
        response = HttpResponse(buffer.getvalue(), content_type="application/zip")
        response["Content-Disposition"] = f'attachment; filename="{zip_filename}"'
        return response


class InventoryChangeLogExportView(generics.GenericAPIView):
    """
    API endpoint to export InventoryChangeLog data for 'add' and 'update' actions only.
    Filters:
      - franchise: Franchise ID or Franchise name
      - start_date: Start date (YYYY-MM-DD)
      - end_date: End date (YYYY-MM-DD)
    Exports in Excel (.xlsx) format.
    """

    permission_classes = [AllowAny]
    serializer_class = InventoryChangeLogExportSerializer
    filter_backends = [DjangoFilterBackend]
    filterset_class = InventoryChangeLogExportFilter

    def get_queryset(self):
        queryset = (
            InventoryChangeLog.objects
            .filter(action__in=["add", "update"])
            .select_related(
                "inventory",
                "inventory__product",
                "inventory__franchise",
                "inventory__distributor",
                "inventory__factory",
                "user",
            )
            .order_by("inventory__product__name", "-changed_at")
        )

        return queryset

    # def get(self, request, *args, **kwargs):
    #     return self._export(request, request.query_params)

    def post(self, request, *args, **kwargs):
        data = request.data if request.data else request.query_params
        return self._export(request, data)

    def _export(self, request, raw_data):
        serializer = self.get_serializer(data=raw_data)
        serializer.is_valid(raise_exception=True)
        validated_data = serializer.validated_data

        queryset = self.get_queryset()

        if validated_data.get("franchise"):
            queryset = queryset.filter(inventory__franchise=validated_data["franchise"])
        if validated_data.get("start_date"):
            queryset = queryset.filter(
                changed_at__date__gte=validated_data["start_date"]
            )
        if validated_data.get("end_date"):
            queryset = queryset.filter(changed_at__date__lte=validated_data["end_date"])

        ordering = validated_data.get("ordering", "product_name")
        if ordering == "product_name":
            queryset = queryset.order_by(
                F("inventory__product__name").asc(nulls_last=True), "-changed_at"
            )
        elif ordering == "-product_name":
            queryset = queryset.order_by(
                F("inventory__product__name").desc(nulls_last=True), "-changed_at"
            )
        elif ordering == "changed_at":
            queryset = queryset.order_by(
                "changed_at", F("inventory__product__name").asc(nulls_last=True)
            )
        elif ordering == "-changed_at":
            queryset = queryset.order_by(
                "-changed_at", F("inventory__product__name").asc(nulls_last=True)
            )

        if not queryset.exists():
            return Response(
                {"detail": "No inventory change logs found for the selected criteria."},
                status=status.HTTP_404_NOT_FOUND,
            )

        return InventoryChangeLogExportService.export_to_excel(queryset)
