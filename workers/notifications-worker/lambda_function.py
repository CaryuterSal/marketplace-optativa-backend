import json
from datetime import datetime, timezone
from shared.db_postgres import get_connection
from shared.db_dynamo import get_table
from shared.notifications import send_email, send_sms


def _get_user_by_id(cur, user_id: int) -> dict | None:
    cur.execute(
        """
        SELECT id, first_name, phone_numbers_country_code, phone_numbers_rest_number
        FROM users
        WHERE id = %s AND deleted_at IS NULL
        """,
        (user_id,),
    )
    return cur.fetchone()


def _get_user_by_order(cur, order_id: int) -> dict | None:
    cur.execute(
        """
        SELECT u.id, u.first_name, u.phone_numbers_country_code, u.phone_numbers_rest_number
        FROM orders o
        JOIN users u ON u.id = o.users_id
        WHERE o.carts_id = %s AND u.deleted_at IS NULL
        """,
        (order_id,),
    )
    return cur.fetchone()


def _notify_user(user: dict | None, sms_text: str, email_to: str | None = None, email_subject: str = "", template_name: str = "", context: dict | None = None):
    if user and user.get("phone_numbers_country_code") and user.get("phone_numbers_rest_number"):
        send_sms(
            user["phone_numbers_country_code"],
            user["phone_numbers_rest_number"],
            sms_text,
        )
    if email_to and template_name:
        send_email(email_to, email_subject, template_name, context or {})


def lambda_handler(event, context):
    """
    Consumidor SQS suscrito a 'OrderPaid' y 'ShipmentUpdated'.
    Agrega el estado global de la orden cuando cambia un envío y dispara notificaciones (SNS/SES).
    """
    conn_comm = get_connection("db_commerce")

    for record in event.get("Records", []):
        sqs_body = json.loads(record["body"])
        detail_type = sqs_body.get("detail-type", "")
        detail = sqs_body.get("detail", sqs_body)
        data = detail.get("data", detail)

        if detail_type == "OrderPaid":
            order_id = data["order_id"]
            total = data["total"]
            with conn_comm.cursor() as cur:
                user = _get_user_by_id(cur, data["user_id"])
            first_name = (user or {}).get("first_name", "cliente")
            _notify_user(
                user,
                sms_text=f"Hola {first_name}, recibimos tu pago de la orden #{order_id} por ${total} MXN.",
                email_to=data.get("email"),
                email_subject=f"Confirmación de compra - Orden #{order_id}",
                template_name="order_paid.html",
                context={"first_name": first_name, "order_id": order_id, "total": total},
            )

        elif detail_type == "ShipmentUpdated":
            order_id = data["order_id"]
            ship_status = data.get("status")
            tracking = data.get("tracking_number") or "Sin guía"
            carrier = data.get("carrier") or "Paquetería"

            with conn_comm.cursor() as cur:
                cur.execute(
                    "SELECT status FROM shipments WHERE order_carts_id = %s",
                    (order_id,),
                )
                statuses = [r["status"] for r in cur.fetchall()]
                if statuses:
                    if all(s == "DELIVERED" for s in statuses):
                        new_order_status = "COMPLETED"
                    elif any(s in ("SHIPPED", "IN_TRANSIT", "DELIVERED") for s in statuses):
                        new_order_status = "PARTIALLY_SHIPPED"
                    else:
                        new_order_status = None

                    if new_order_status:
                        cur.execute(
                            "UPDATE orders SET status = %s, updated_at = NOW() WHERE carts_id = %s",
                            (new_order_status, order_id),
                        )
                user = _get_user_by_order(cur, order_id)
            conn_comm.commit()

            seller_id = data.get("seller_id")
            if seller_id and ship_status in ("SHIPPED", "DELIVERED"):
                metrics_table = get_table("DYNAMO_SELLER_METRICS_TABLE", "SellerMetrics")
                attr = "ShipmentsDelivered" if ship_status == "DELIVERED" else "ShipmentsShipped"
                metrics_table.update_item(
                    Key={"SellerID": f"SELL-{seller_id}"},
                    UpdateExpression=f"SET UpdatedAt = :now ADD {attr} :inc",
                    ExpressionAttributeValues={
                        ":now": datetime.now(timezone.utc).isoformat(),
                        ":inc": 1,
                    },
                )

            first_name = (user or {}).get("first_name", "cliente")
            if ship_status == "DELIVERED":
                _notify_user(
                    user,
                    sms_text=f"Hola {first_name}, tu orden #{order_id} fue entregada ({carrier}, guía {tracking}).",
                    email_to=data.get("email"),
                    email_subject=f"Tu pedido #{order_id} fue entregado",
                    template_name="shipment_delivered.html",
                    context={
                        "first_name": first_name,
                        "order_id": order_id,
                        "carrier": carrier,
                        "tracking_number": tracking,
                    },
                )
            elif ship_status in ("SHIPPED", "IN_TRANSIT"):
                _notify_user(
                    user,
                    sms_text=f"Hola {first_name}, tu orden #{order_id} va en camino por {carrier}. Guía: {tracking}.",
                    email_to=data.get("email"),
                    email_subject=f"Tu pedido #{order_id} está en camino",
                    template_name="shipment_shipped.html",
                    context={
                        "first_name": first_name,
                        "order_id": order_id,
                        "carrier": carrier,
                        "tracking_number": tracking,
                        "status": ship_status,
                    },
                )

        print(f"[NOTIFICATION] Evento procesado: {detail_type} -> {json.dumps(data)}")

    return {"status": "ok"}
