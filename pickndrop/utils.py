import os

import requests


def create_pickndrop_order(order, pickndrop):
    """
    Create and send an order to Pick n Drop API.

    Args:
        order: Order instance
        pickndrop: PickNDrop instance with API credentials

    Returns:
        dict: API response from Frappe
    """

    base_url = (os.getenv("PICKNDROP_BASE_URL") or "").rstrip("/")
    endpoint = f"{base_url}/api/v2/method/logi360.api.create_order"

    client_key = pickndrop.client_key
    client_secret = pickndrop.client_secret
    print(client_key, client_secret)

    headers = {
        "Authorization": f"token {client_key}:{client_secret}",
        "Content-Type": "application/json",
    }

    # ------------------------------
    # Build order description
    # ------------------------------
    order_items = order.order_products.all()

    if order_items.exists():
        order_description = ", ".join([
            f"{item.product.product.name} x {item.quantity}" for item in order_items
        ])
    else:
        order_description = order.order_code

    # ------------------------------
    # Calculate COD Amount
    # ------------------------------
    product_price = float(order.total_amount)

    if order.prepaid_amount:
        product_price -= float(order.prepaid_amount)

    payload = {
        "codAmount": product_price,
        "orderDescription": order_description,
        "customerName": order.full_name,
        "primaryMobileNo": order.phone_number,
        "secondaryMobileNo": order.alternate_phone_number or "",
        "landmark": order.landmark if order.landmark else order.delivery_address,
        "destinationBranch": order.location.name.upper()
        if order.location
        else "KATHMANDU",
        "instruction": order.remarks or "",
        "destinationCityArea": order.delivery_address,
    }

    try:
        response = requests.post(endpoint, json=payload, headers=headers, timeout=10)
        try:
            data = response.json()
            print("PickNDrop create_webhook response:", response.status_code, data)
        except ValueError:
            return {
                "status": "error",
                "message": f"PickNDrop returned non-JSON response (HTTP {response.status_code})",
                "response": response.text[:500],
            }

        # ------------------------------
        # HANDLE FAILURE RESPONSE (400)
        # ------------------------------
        if response.status_code == 400 or data.get("success") is False:
            return {
                "status": "error",
                "error_code": data.get("error_code"),
                "message": data.get("message"),
                "data": data.get("data", {}),
            }

        # ------------------------------
        # HANDLE SUCCESS RESPONSE (200)
        # ------------------------------
        message = data.get("data") or data.get("message") or {}
        if isinstance(message, dict) and message.get("status") == "success":
            delivery_data = message.get("data", {})
            tracking_url = delivery_data.get("tracking_url")
            tracking_code = delivery_data.get("orderID") or (
                tracking_url.rstrip("/").split("/")[-1] if tracking_url else None
            )

            # SAVE LOGISTICS + TRACKING CODE
            order.logistics = "PicknDrop"
            order.tracking_code = tracking_code
            order.order_status = "Sent to PicknDrop"
            order.save(update_fields=["logistics", "tracking_code", "order_status"])

            return {
                "status": "success",
                "message": message.get("message"),
                "tracking_code": tracking_code,
                "pickup_order_id": delivery_data.get("orderID"),
                "tracking_url": delivery_data.get("tracking_url"),
            }

        # Unexpected format → treat as error
        return {
            "status": "error",
            "message": "Unexpected response format from PickNDrop",
            "response": data,
        }

    except requests.RequestException as e:
        return {"status": "error", "message": str(e)}


def register_pickndrop_webhook(pickndrop, request_url, webhook_secret, enabled=True):
    """
    Create or update the webhook URL and secret on PickNDrop.
    """
    base_url = (os.getenv("PICKNDROP_BASE_URL") or "").rstrip("/")
    endpoint = f"{base_url}/api/v2/create_webhook"

    headers = {
        "Authorization": f"token {pickndrop.client_key}:{pickndrop.client_secret}",
        "Content-Type": "application/json",
    }
    payload = {
        "request_url": request_url,
        "webhook_secret": webhook_secret,
        "enabled": bool(enabled),
    }
    print("PickNDrop create_webhook endpoint:", endpoint)
    print("PickNDrop create_webhook payload:", payload)

    try:
        response = requests.post(endpoint, json=payload, headers=headers, timeout=10)
        try:
            data = response.json()
            print("PickNDrop create_webhook response:", response.status_code, data)
        except ValueError:
            return {
                "status": "error",
                "message": f"PickNDrop returned non-JSON response (HTTP {response.status_code})",
                "response": response.text[:500],
            }

        inner = data.get("data") or data.get("message") or data
        if (
            response.status_code == 200
            and isinstance(inner, dict)
            and inner.get("status") == "success"
        ):
            return {
                "status": "success",
                "message": inner.get("message", "Webhook created successfully"),
                "data": inner,
            }

        return {
            "status": "error",
            "message": inner.get("message", "Failed to create/update PickNDrop webhook")
            if isinstance(inner, dict)
            else "Failed to create/update PickNDrop webhook",
            "details": data,
        }
    except requests.RequestException as e:
        return {"status": "error", "message": str(e)}
