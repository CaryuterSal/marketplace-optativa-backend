import json
from shared.db_mysql import get_connection


def lambda_handler(event, context):
    """
    Consumidor SQS suscrito al evento 'OrderPaid'.
    Descuenta stock en db_catalog.inventory con bloqueo pesimista (FOR UPDATE).
    """
    conn_cat = get_connection("db_catalog")

    for record in event.get("Records", []):
        sqs_body = json.loads(record["body"])
        detail = sqs_body.get("detail", sqs_body)
        data = detail.get("data", detail)

        try:
            with conn_cat.cursor() as cur:
                for item in data.get("items", []):
                    pid = item["product_id"]
                    remaining = int(item["quantity"])

                    cur.execute(
                        "SELECT id, stock_quantity FROM inventory WHERE products_id = %s FOR UPDATE",
                        (pid,),
                    )
                    for inv in cur.fetchall():
                        if remaining <= 0:
                            break
                        deduct = min(int(inv["stock_quantity"]), remaining)
                        if deduct > 0:
                            cur.execute(
                                "UPDATE inventory SET stock_quantity = stock_quantity - %s WHERE id = %s",
                                (deduct, inv["id"]),
                            )
                            remaining -= deduct
            conn_cat.commit()
        except Exception:
            conn_cat.rollback()
            raise

    return {"status": "ok"}
