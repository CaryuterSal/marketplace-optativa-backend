import json
from collections import defaultdict
from datetime import datetime, timezone
from decimal import Decimal
from shared.db_postgres import get_connection
from shared.db_dynamo import get_table


def lambda_handler(event, context):
    """
    Consumidor SQS suscrito al evento 'OrderPaid'.
    Divide los order_items por vendedor (sellers_id) y crea 1 envío por seller + shipment_items.
    """
    conn_comm = get_connection("db_commerce")

    for record in event.get("Records", []):
        sqs_body = json.loads(record["body"])
        detail = sqs_body.get("detail", sqs_body)
        data = detail.get("data", detail)

        order_id = data["order_id"]
        address_id = data["shipping_address_id"]

        try:
            with conn_comm.cursor() as cur:
                cur.execute("SELECT id FROM shipments WHERE order_carts_id = %s LIMIT 1", (order_id,))
                if cur.fetchone():
                    continue

                by_seller = defaultdict(list)
                for it in data.get("items", []):
                    by_seller[int(it["seller_id"])].append(it)

                for seller_id, items in by_seller.items():
                    first = items[0]
                    cur.execute(
                        """
                        INSERT INTO shipments (
                            tracking_number, shipping_cost, status, order_carts_id,
                            shipping_methods_id, sellers_id, address_id
                        )
                        VALUES ('', %s, 'PREPARING', %s, %s, %s, %s)
                        RETURNING id
                        """,
                        (first["shipping_cost"], order_id, first["shipping_method_id"], seller_id, address_id),
                    )
                    shipment_id = cur.fetchone()["id"]

                    for it in items:
                        cur.execute(
                            "INSERT INTO shipment_items (quantity, shipments_id, order_items_id) VALUES (%s, %s, %s)",
                            (it["quantity"], shipment_id, it["order_item_id"]),
                        )
            conn_comm.commit()

            metrics_table = get_table("DYNAMO_SELLER_METRICS_TABLE", "SellerMetrics")
            now_iso = datetime.now(timezone.utc).isoformat()
            for seller_id, items in by_seller.items():
                units = sum(int(it.get("quantity", 0)) for it in items)
                revenue = sum(Decimal(str(it.get("final_price", 0))) for it in items)
                metrics_table.update_item(
                    Key={"SellerID": f"SELL-{seller_id}"},
                    UpdateExpression=(
                        "SET UpdatedAt = :now "
                        "ADD TotalOrders :one, TotalUnitsSold :units, "
                        "TotalRevenue :rev, ShipmentsPreparing :one"
                    ),
                    ExpressionAttributeValues={
                        ":now": now_iso,
                        ":one": 1,
                        ":units": units,
                        ":rev": revenue,
                    },
                )
        except Exception:
            conn_comm.rollback()
            raise

    return {"status": "ok"}
