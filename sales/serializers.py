from datetime import date

from django.utils import timezone
from rest_framework import serializers

from account.models import CustomUser, Franchise
from account.serializers import SmallUserSerializer, UserSmallSerializer
from daraz.models import DarazLocation
from logistics.serializers import OrderCommentSerializer

from .models import (
    Inventory,
    InventoryChangeLog,
    InventoryRequest,
    InventoryRequestItem,
    Location,
    Order,
    OrderProduct,
    Product,
    PromoCode,
)


class ProductSerializer(serializers.ModelSerializer):
    class Meta:
        model = Product
        fields = ["id", "name", "description", "image"]


class RawMaterialSerializer(serializers.ModelSerializer):
    product = ProductSerializer(read_only=True)

    class Meta:
        model = Inventory
        fields = ["id", "product", "quantity", "status"]


class InventorySerializer(serializers.ModelSerializer):
    product = ProductSerializer(read_only=True)
    product_id = serializers.PrimaryKeyRelatedField(
        queryset=Product.objects.all(), write_only=True, source="product"
    )

    class Meta:
        model = Inventory
        fields = [
            "id",
            "distributor",
            "franchise",
            "factory",
            "product",
            "product_id",
            "quantity",
            "status",
        ]
        read_only_fields = [
            "distributor",
            "franchise",
            "factory",
        ]  # These will be set in the view


class InventoryChangeLogSerializer(serializers.ModelSerializer):
    product_name = serializers.SerializerMethodField()
    user_name = serializers.SerializerMethodField()
    organization = serializers.SerializerMethodField()

    class Meta:
        model = InventoryChangeLog
        fields = [
            "id",
            "product_name",
            "old_quantity",
            "new_quantity",
            "action",
            "user_name",
            "organization",
            "changed_at",
        ]

    def get_product_name(self, obj):
        return obj.inventory.product.name if obj.inventory else "Unknown Product"

    def get_user_name(self, obj):
        return obj.user.username if obj.user else "Unknown User"

    def get_organization(self, obj):
        if not obj.inventory:
            return "Unknown Organization"

        if obj.inventory.factory:
            return f"Factory: {obj.inventory.factory}"
        elif obj.inventory.distributor:
            return f"Distributor: {obj.inventory.distributor}"
        elif obj.inventory.franchise:
            return f"Franchise: {obj.inventory.franchise}"
        return "No Organization"


class InventorySmallSerializer(serializers.ModelSerializer):
    product = serializers.SerializerMethodField()

    class Meta:
        model = Inventory
        fields = ["id", "product", "quantity", "status"]

    def get_product(self, obj):
        return {"id": obj.product.id, "name": obj.product.name}


class ProductSmallSerializer(serializers.ModelSerializer):
    class Meta:
        model = Product
        fields = ["id", "name"]


class PromoCodeSerializer(serializers.ModelSerializer):
    class Meta:
        model = PromoCode
        fields = [
            "id",
            "code",
            "discount_percentage",
            "valid_from",
            "valid_until",
            "max_uses",
            "times_used",
            "is_active",
        ]
        read_only_fields = ["times_used"]

    def validate(self, data):
        if data.get("valid_from") and data.get("valid_until"):
            if data["valid_until"] <= data["valid_from"]:
                raise serializers.ValidationError(
                    "Valid until date must be after valid from date"
                )
        if data.get("discount_percentage") and (
            data["discount_percentage"] <= 0 or data["discount_percentage"] > 100
        ):
            raise serializers.ValidationError(
                "Discount percentage must be between 0 and 100"
            )

        return data


class ValidatePromoCodeSerializer(serializers.ModelSerializer):
    class Meta:
        model = PromoCode
        fields = ["id", "code"]


class OrderProductSerializer(serializers.ModelSerializer):
    product = serializers.SerializerMethodField()
    product_id = serializers.PrimaryKeyRelatedField(
        queryset=Inventory.objects.all(), write_only=True, source="product"
    )

    class Meta:
        model = OrderProduct
        fields = ["id", "product", "product_id", "quantity"]

    def get_product(self, obj):
        return {"id": obj.product.id, "name": obj.product.product.name}


class OrderSerializer(serializers.ModelSerializer):
    sales_person = UserSmallSerializer(read_only=True)
    order_products = OrderProductSerializer(many=True, required=False)
    promo_code = serializers.CharField(required=False, allow_null=True)
    payment_screenshot = serializers.FileField(required=False, allow_null=True)
    location = serializers.PrimaryKeyRelatedField(
        queryset=Location.objects.all(),
        required=False,
        allow_null=True,
        write_only=True,
    )
    daraz_location = serializers.PrimaryKeyRelatedField(
        queryset=DarazLocation.objects.all(),
        required=False,
        allow_null=True,
        write_only=True,
    )
    location_name = serializers.SerializerMethodField(read_only=True)
    ydm_rider = serializers.SerializerMethodField(read_only=True)
    ydm_rider_name = serializers.SerializerMethodField(read_only=True)
    is_rider_verified = serializers.SerializerMethodField(read_only=True)
    comments = serializers.SerializerMethodField(read_only=True)
    sent_to_ydm_date = serializers.SerializerMethodField(read_only=True)
    won_game = serializers.SerializerMethodField(read_only=True)

    class Meta:
        model = Order
        fields = [
            "id",
            "order_code",
            "sales_person",
            "full_name",
            "city",
            "delivery_address",
            "landmark",
            "country_code",
            "phone_number",
            "daraz_location",
            "alternate_phone_number",
            "payment_method",
            "location",
            "payment_screenshot",
            "order_status",
            "date",
            "bill_no",
            "created_at",
            "updated_at",
            "order_products",
            "total_amount",
            "delivery_charge",
            "remarks",
            "promo_code",
            "prepaid_amount",
            "delivery_type",
            "logistics",
            "location_name",
            "tracking_code",
            "package_code",
            "ydm_rider",
            "ydm_rider_name",
            "comments",
            "sent_to_ydm_date",
            "is_delivery_free",
            "is_rider_verified",
            "won_game",
        ]

    def get_won_game(self, obj):
        try:
            from sales_game.models import GameWinner

            winner = GameWinner.objects.filter(order=obj).first()
            if winner:
                return {
                    "game_name": winner.game.name,
                    "condition_name": winner.condition.name,
                    "message": winner.message,
                }
        except Exception:
            pass
        return None

    def get_ydm_rider(self, obj):
        # Get the assigned user using select_related to optimize the query
        assignment = obj.assign_orders.select_related("user").first()
        return assignment.user.phone_number if assignment and assignment.user else None

    def get_ydm_rider_name(self, obj):
        assignment = obj.assign_orders.select_related("user").first()
        return assignment.user.first_name if assignment and assignment.user else None

    def get_is_rider_verified(self, obj):
        assignment = obj.assign_orders.first()
        return assignment.is_rider_verified if assignment else False

    def get_location_name(self, obj):
        if obj.location:
            return obj.location.name
        if obj.daraz_location:
            return obj.daraz_location.area
        return None

    def get_comments(self, obj):
        latest_comment = obj.comments.order_by("-id").first()
        if latest_comment:
            return OrderCommentSerializer(latest_comment).data
        return None

    def get_sent_to_ydm_date(self, obj):
        sent_to_ydm_log = (
            obj.change_logs
            .filter(new_status="Sent to YDM")
            .order_by("changed_at")
            .first()
        )

        if sent_to_ydm_log:
            return sent_to_ydm_log.changed_at
        return None

    def create(self, validated_data):
        order_products_data = validated_data.pop("order_products", [])
        promo_code = validated_data.pop("promo_code", None)
        promo_code_instance = None

        # ✅ Validate promo code
        if promo_code:
            try:
                promo_code_instance = PromoCode.objects.get(
                    code=promo_code,
                    is_active=True,
                    valid_from__lte=timezone.now(),
                    valid_until__gte=timezone.now(),
                )
            except PromoCode.DoesNotExist:
                raise serializers.ValidationError({"promo_code": "Invalid promo code"})

        # ✅ Create Order
        order = Order.objects.create(**validated_data, promo_code=promo_code_instance)

        # ✅ Create Order Products
        for order_product_data in order_products_data:
            product = order_product_data["product"]
            quantity = order_product_data["quantity"]
            OrderProduct.objects.create(order=order, product=product, quantity=quantity)

        # ✅ Update promo code usage count
        if promo_code_instance:
            promo_code_instance.times_used += 1
            promo_code_instance.save()

        return order

    def update(self, instance, validated_data):
        order_products_data = validated_data.pop("order_products", None)
        instance = super().update(instance, validated_data)

        # ✅ Update order products if provided
        if order_products_data is not None:
            instance.order_products.all().delete()
            for order_product_data in order_products_data:
                OrderProduct.objects.create(order=instance, **order_product_data)

        return instance


class ProductSerializer(serializers.ModelSerializer):
    class Meta:
        model = Product
        fields = ["id", "name", "description", "image"]


class SalesPersonSerializer(serializers.ModelSerializer):
    class Meta:
        model = CustomUser
        fields = ["id", "username", "email"]  # Add more fields as needed


class OrderDetailSerializer(serializers.ModelSerializer):
    sales_person = SalesPersonSerializer()
    order_products = OrderProductSerializer(many=True)  # Include order products

    class Meta:
        model = Order
        fields = [
            "id",
            "order_status",
            "total_amount",
            "created_at",
            "sales_person",
            "order_products",
        ]  # Add more fields as needed


class InventoryRequestItemSerializer(serializers.ModelSerializer):
    product_name = serializers.ReadOnlyField(source="product.name")
    product_id = serializers.PrimaryKeyRelatedField(
        queryset=Product.objects.all(), source="product"
    )

    class Meta:
        model = InventoryRequestItem
        fields = ["id", "product_id", "product_name", "quantity"]


class InventoryRequestSerializer(serializers.ModelSerializer):
    request_items = InventoryRequestItemSerializer(many=True, required=False)
    user = SmallUserSerializer(read_only=True)
    franchise_name = serializers.ReadOnlyField(source="franchise.name")

    class Meta:
        model = InventoryRequest
        fields = [
            "id",
            "user",
            "request_items",
            "factory",
            "franchise",
            "status",
            "franchise_name",
            "total_amount",
            "created_at",
        ]
        read_only_fields = ["total_amount", "user", "factory"]

    def validate(self, data):
        user = self.context["request"].user

        # Skip validation for updates (PATCH/PUT requests)
        if self.instance is not None:
            return data

        # Get factory from user (automated)
        factory = getattr(user, "factory", None)
        franchise = data.get("franchise")
        request_items = data.get("request_items", [])

        # Validation for create only
        if not self.instance:
            # Check that at least one destination is specified
            if not any([factory, franchise]):
                raise serializers.ValidationError(
                    "Must specify at least one destination (factory or franchise)"
                )

            # Check if there are items
            if not request_items:
                raise serializers.ValidationError("Must specify a list of items")

            # Franchise validation
            if user.role == "Franchise":
                if not hasattr(user, "franchise"):
                    raise serializers.ValidationError(
                        "User is not associated with a franchise"
                    )

            elif user.role == "SuperAdmin":
                pass

            else:
                raise serializers.ValidationError(
                    f"Users with role {user.role} cannot make inventory requests"
                )

        return data

    def create(self, validated_data):
        request_items_data = validated_data.pop("request_items", [])
        inventory_request = InventoryRequest.objects.create(**validated_data)

        for item_data in request_items_data:
            InventoryRequestItem.objects.create(
                inventory_request=inventory_request, **item_data
            )

        return inventory_request


class TopSalespersonSerializer(serializers.ModelSerializer):
    total_sales = serializers.FloatField(read_only=True)
    sales_count = serializers.IntegerField(read_only=True)

    class Meta:
        model = CustomUser
        fields = ("first_name", "last_name", "total_sales", "sales_count")


class ProductSalesSerializer(serializers.Serializer):
    product_name = serializers.CharField()
    quantity_sold = serializers.IntegerField()


class SalesPersonStatisticsSerializer(serializers.Serializer):
    user = SmallUserSerializer()
    total_orders = serializers.IntegerField()
    total_cancelled_orders = serializers.IntegerField()
    total_amount = serializers.FloatField()
    total_cancelled_amount = serializers.FloatField()
    total_delivery_charge = serializers.FloatField()
    product_sales = ProductSalesSerializer(many=True)
    cancelled_product_sales = ProductSalesSerializer(many=True)


class LocationSerializer(serializers.ModelSerializer):
    class Meta:
        model = Location
        fields = ["id", "logistics", "name", "coverage_areas"]


class FileUploadSerializer(serializers.Serializer):
    file = serializers.FileField()
    logistics = serializers.ChoiceField(
        choices=Location.LOGISTICS_CHOICES, required=True
    )


class InventorySnapshotSerializer(serializers.Serializer):
    inventory_id = serializers.IntegerField()
    product_id = serializers.IntegerField()
    product_name = serializers.CharField()
    quantity = serializers.IntegerField()


class BulkOrderDateUpdateSerializer(serializers.Serializer):
    target_date = serializers.DateField(required=True)
    franchise_id = serializers.PrimaryKeyRelatedField(
        queryset=Franchise.objects.all(), required=False, allow_null=True
    )


class OrderExportSerializer(serializers.Serializer):
    franchise = serializers.PrimaryKeyRelatedField(
        queryset=Franchise.objects.all(), required=True
    )
    location_name = serializers.CharField(required=True)


class ExportPaymentScreenshotsSerializer(serializers.Serializer):
    franchise = serializers.PrimaryKeyRelatedField(
        queryset=Franchise.objects.all(),
        required=False,
        allow_null=True,
        help_text="Select franchise to filter payment screenshots for.",
    )
    start_date = serializers.DateField(
        required=False,
        default=date(2025, 9, 25),
        help_text="Start date for filtering orders (YYYY-MM-DD). Defaults to 2025-09-25.",
    )
    end_date = serializers.DateField(
        required=False,
        default=timezone.localdate,
        help_text="End date for filtering orders (YYYY-MM-DD). Defaults to today.",
    )

    def validate(self, attrs):
        start_date = attrs.get("start_date")
        end_date = attrs.get("end_date")
        if start_date and end_date and start_date > end_date:
            raise serializers.ValidationError({
                "start_date": "start_date cannot be after end_date."
            })
        return attrs


class InventoryChangeLogExportSerializer(serializers.Serializer):
    franchise = serializers.PrimaryKeyRelatedField(
        queryset=Franchise.objects.all(),
        required=False,
        allow_null=True,
        help_text="Select franchise to filter inventory change logs for.",
    )
    start_date = serializers.DateField(
        required=False,
        allow_null=True,
        help_text="Start date for filtering change logs (YYYY-MM-DD).",
    )
    end_date = serializers.DateField(
        required=False,
        allow_null=True,
        help_text="End date for filtering change logs (YYYY-MM-DD).",
    )

    ordering = serializers.ChoiceField(
        choices=[
            ("product_name", "Product Name (A-Z)"),
            ("-product_name", "Product Name (Z-A)"),
            ("-changed_at", "Date (Newest First)"),
            ("changed_at", "Date (Oldest First)"),
        ],
        default="product_name",
        required=False,
        help_text="Order logs by: product_name (A-Z), -product_name (Z-A), -changed_at (newest), changed_at (oldest).",
    )

    def to_internal_value(self, data):
        if hasattr(data, "copy"):
            data = data.copy()
        elif hasattr(data, "dict"):
            data = data.dict()
        else:
            data = dict(data)

        if "order_by" in data and "ordering" not in data:
            data["ordering"] = data["order_by"]

        return super().to_internal_value(data)

    def validate(self, attrs):
        start_date = attrs.get("start_date")
        end_date = attrs.get("end_date")
        if start_date and end_date and start_date > end_date:
            raise serializers.ValidationError({
                "start_date": "start_date cannot be after end_date."
            })
        return attrs
