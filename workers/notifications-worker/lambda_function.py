import json
from shared.db_mysql import get_connection


def lambda_handler(event, context):
    """
    Consumidor SQS suscrito a 'OrderPaid' y 'ShipmentUpdated'.
    Agrega el estado global de la orden cuando cambia un envío y dispara notificaciones (SES/SNS).
    """
    conn_comm = get_connection("db_commerce")

    for record in event.get("Records", []):
        sqs_body = json.loads(record["body"])
        detail_type = sqs_body.get("detail-type", "")
        detail = sqs_body.get("detail", sqs_body)
        data = detail.get("data", detail)

        if detail_type == "ShipmentUpdated":
            order_id = data["order_id"]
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
                            "UPDATE `order` SET status = %s, updated_at = NOW() WHERE carts_id = %s",
                            (new_order_status, order_id),
                        )
            conn_comm.commit()

        # Aquí se invoca boto3.client('sns').publish(...) o boto3.client('ses').send_email(...)
        print(f"[NOTIFICATION] Evento procesado: {detail_type} -> {json.dumps(data)}")

    return {"status": "ok"}
