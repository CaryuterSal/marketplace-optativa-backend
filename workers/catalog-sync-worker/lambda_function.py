import json
from decimal import Decimal
from shared.db_dynamo import get_table


def lambda_handler(event, context):
    """
    Consumidor SQS suscrito al evento 'ProductUpserted'.
    Sincroniza DynamoDB `Products` y actualiza `UsageCount` en `Tags`.
    """
    products_table = get_table("DYNAMO_PRODUCTS_TABLE", "Products")
    tags_table = get_table("DYNAMO_TAGS_TABLE", "Tags")

    for record in event.get("Records", []):
        sqs_body = json.loads(record["body"])
        detail = sqs_body.get("detail", sqs_body)
        data = detail.get("data", detail)

        action = data.get("action")
        pub_id = data["product_public_id"]

        if action == "CREATED":
            products_table.put_item(Item={
                "ProductID": pub_id,
                "SellerID": f"SELL-{data['seller_id']}",
                "Name": data["name"],
                "CategoryID": data["category_id"],
                "Price": Decimal(str(data["price"])),
                "Status": "ACTIVE" if int(data.get("stock", 0)) > 0 else "OUT_OF_STOCK",
                "Tags": data.get("tags", []),
                "Images": data.get("images", []),
                "Attributes": data.get("attributes", {}),
                "CreatedAt": data["created_at"],
            })

            for tag_name in data.get("tags", []):
                tag_id = f"TAG-{tag_name.upper().replace(' ', '-')}"
                tags_table.update_item(
                    Key={"TagID": tag_id},
                    UpdateExpression="SET #n = if_not_exists(#n, :n), Slug = if_not_exists(Slug, :s) ADD UsageCount :inc",
                    ExpressionAttributeNames={"#n": "Name"},
                    ExpressionAttributeValues={
                        ":n": tag_name,
                        ":s": tag_name.lower().replace(" ", "-"),
                        ":inc": 1,
                    },
                )

        elif action == "PRICE_UPDATED":
            products_table.update_item(
                Key={"ProductID": pub_id},
                UpdateExpression="SET Price = :p",
                ExpressionAttributeValues={":p": Decimal(str(data["price"]))},
            )

    return {"status": "ok"}
