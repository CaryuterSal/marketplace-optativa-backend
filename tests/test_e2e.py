"""
Suite End-to-End (E2E) del Marketplace Backend.

Prueba el flujo completo desde el registro de usuario hasta el envío de la orden,
conectando todos los servicios y workers contra PostgreSQL (db_commerce) y MySQL (db_catalog),
con DynamoDB y EventBridge simulados en memoria para encadenar eventos reales.

Uso con Docker local:
  docker compose -f tests/docker-compose.yml up -d
  PG_HOST=127.0.0.1 PG_PORT=5432 PG_USER=commerce_user PG_PASSWORD=commerce_password \
  MYSQL_HOST=127.0.0.1 MYSQL_PORT=3306 MYSQL_USER=catalog_user MYSQL_PASSWORD=catalog_password \
  JWT_SECRET=test-secret \
  python3 -m unittest tests/test_e2e.py -v
"""

import importlib.util
import json
import os
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "shared" / "python"))

from shared import db_dynamo, db_mysql, db_postgres, event_bus


def _load_lambda(rel_path: str, module_name: str):
    path = ROOT / rel_path
    spec = importlib.util.spec_from_file_location(module_name, path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class _InMemoryTable:
    def __init__(self, key_name: str):
        self.key_name = key_name
        self.items: dict[str, dict] = {}

    def put_item(self, Item: dict):
        self.items[str(Item[self.key_name])] = dict(Item)

    def get_item(self, Key: dict):
        item = self.items.get(str(Key[self.key_name]))
        return {"Item": dict(item)} if item else {}

    def delete_item(self, Key: dict):
        self.items.pop(str(Key[self.key_name]), None)

    def scan(self):
        return {"Items": list(self.items.values())}

    def update_item(self, Key: dict, UpdateExpression: str, ExpressionAttributeValues: dict, ExpressionAttributeNames=None):
        k = str(Key[self.key_name])
        item = self.items.setdefault(k, {self.key_name: k})
        if ":p" in ExpressionAttributeValues:
            item["Price"] = ExpressionAttributeValues[":p"]
        if ":now" in ExpressionAttributeValues:
            item["UpdatedAt"] = ExpressionAttributeValues[":now"]
        if " ADD " in f" {UpdateExpression} ":
            add_part = UpdateExpression.split(" ADD ", 1)[1]
            for pair in add_part.split(","):
                attr, val_key = pair.strip().split()
                item[attr] = item.get(attr, 0) + ExpressionAttributeValues[val_key]


class TestMarketplaceE2E(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        os.environ.setdefault("JWT_SECRET", "e2e-test-secret-key-min-32-bytes!!")
        os.environ.setdefault("SMS_ENABLED", "false")
        os.environ.setdefault("EMAIL_ENABLED", "false")
        cls.tables = {
            "UserSessions": _InMemoryTable("SessionID"),
            "Products": _InMemoryTable("ProductID"),
            "Categories": _InMemoryTable("CategoryID"),
            "Tags": _InMemoryTable("TagID"),
            "SellerMetrics": _InMemoryTable("SellerID"),
        }
        cls.published_events: list[dict] = []

        def fake_get_table(env_var_name: str, default_table_name: str):
            name = os.environ.get(env_var_name, default_table_name)
            return cls.tables.setdefault(name, _InMemoryTable("id"))

        def fake_publish_event(source: str, detail_type: str, detail: dict):
            cls.published_events.append({
                "source": source,
                "detail-type": detail_type,
                "detail": {"data": detail},
            })
            return f"evt-{len(cls.published_events)}"

        db_dynamo.get_table = fake_get_table
        event_bus.publish_event = fake_publish_event

        # Cargar todos los servicios y workers
        cls.auth_svc = _load_lambda("services/auth-service/lambda_function.py", "auth_service")
        cls.profile_svc = _load_lambda("services/user-profile-service/lambda_function.py", "user_profile_service")
        cls.payment_svc = _load_lambda("services/payment-methods-service/lambda_function.py", "payment_methods_service")
        cls.seller_svc = _load_lambda("services/seller-catalog-service/lambda_function.py", "seller_catalog_service")
        cls.catalog_svc = _load_lambda("services/catalog-read-service/lambda_function.py", "catalog_read_service")
        cls.cart_svc = _load_lambda("services/cart-service/lambda_function.py", "cart_service")
        cls.logistics_svc = _load_lambda("services/logistics-shipping-service/lambda_function.py", "logistics_shipping_service")
        cls.checkout_svc = _load_lambda("services/checkout-orders-service/lambda_function.py", "checkout_orders_service")

        cls.catalog_sync_wk = _load_lambda("workers/catalog-sync-worker/lambda_function.py", "catalog_sync_worker")
        cls.inventory_wk = _load_lambda("workers/inventory-worker/lambda_function.py", "inventory_worker")
        cls.logistics_wk = _load_lambda("workers/logistics-order-worker/lambda_function.py", "logistics_order_worker")
        cls.notifications_wk = _load_lambda("workers/notifications-worker/lambda_function.py", "notifications_worker")

        # Asegurar método de envío base en db_commerce
        conn_pg = db_postgres.get_connection("db_commerce")
        with conn_pg.cursor() as cur:
            cur.execute("SELECT id FROM shipping_methods LIMIT 1")
            if not cur.fetchone():
                cur.execute(
                    """
                    INSERT INTO shipping_methods (name, carrier, estimated_days, base_cost)
                    VALUES ('Envío Estándar', 'DHL', 3, 99.00)
                    """
                )
        conn_pg.commit()

    def _call(self, svc, method: str, path: str, body=None, token: str = None, query: dict = None, path_params: dict = None):
        headers = {}
        if token:
            headers["Authorization"] = f"Bearer {token}"
        event = {
            "httpMethod": method,
            "path": path,
            "headers": headers,
            "body": json.dumps(body) if body is not None else None,
            "queryStringParameters": query or {},
            "pathParameters": path_params or {},
        }
        res = svc.lambda_handler(event, None)
        payload = json.loads(res["body"]) if res.get("body") else None
        return res["statusCode"], payload

    def test_full_marketplace_flow(self):
        # 1. Auth: enviar OTP -> verificar (nuevo usuario) -> registrar -> obtener JWT
        phone = "5599887766"
        status, data = self._call(self.auth_svc, "POST", "/auth/phone/send-code", {
            "country_code": "MX",
            "phone_number": phone,
        })
        self.assertEqual(status, 200, data)

        conn_pg = db_postgres.get_connection("db_commerce")
        with conn_pg.cursor() as cur:
            cur.execute(
                "SELECT code FROM validation_codes WHERE phone_numbers_rest_number = %s ORDER BY id DESC LIMIT 1",
                (phone,),
            )
            otp = cur.fetchone()["code"]

        status, data = self._call(self.auth_svc, "POST", "/auth/phone/verify", {
            "country_code": "MX",
            "phone_number": phone,
            "code": otp,
        })
        self.assertEqual(status, 200, data)
        self.assertTrue(data["is_new_user"])

        status, data = self._call(self.auth_svc, "POST", "/auth/register", {
            "onboarding_token": data["onboarding_token"],
            "first_name": "Ana",
            "last_name": "López",
            "birthday": "1995-05-10",
        })
        self.assertEqual(status, 201, data)
        token = data["access_token"]

        # 2. Perfil y dirección (Postgres POINT)
        status, profile = self._call(self.profile_svc, "GET", "/users/me", token=token)
        self.assertEqual(status, 200, profile)
        self.assertEqual(profile["first_name"], "Ana")

        status, addr = self._call(self.profile_svc, "POST", "/users/me/addresses", {
            "country_code": "MX",
            "postal_code": "06700",
            "state": "CDMX",
            "city": "Cuauhtémoc",
            "street": "Av. Álvaro Obregón",
            "ext_num": "120",
            "coordinates": {"lat": 19.417, "lng": -99.162},
        }, token=token)
        self.assertEqual(status, 201, addr)
        address_id = addr["id"]

        # 3. Método de pago (Postgres BOOLEAN)
        status, pm = self._call(self.payment_svc, "POST", "/users/me/payment-methods", {
            "provider": "STRIPE",
            "payment_type": "CREDIT_CARD",
            "provider_token": "tok_visa_e2e",
            "card_brand": "VISA",
            "card_last_four": "4242",
            "exp_month": 12,
            "exp_year": 2030,
            "is_default": True,
            "billing_address_id": address_id,
        }, token=token)
        self.assertEqual(status, 201, pm)
        payment_method_id = pm["id"]

        # 4. Seller onboarding + bodega + producto (Postgres + MySQL + EventBridge)
        status, seller = self._call(self.seller_svc, "POST", "/sellers/onboarding", {
            "rfc": "LOPA950510ABC",
        }, token=token)
        self.assertIn(status, (200, 201), seller)
        seller_id = seller["seller_id"]

        status, wh = self._call(self.seller_svc, "POST", "/sellers/me/warehouses", {
            "name": "Bodega Centro",
            "address_id": address_id,
        }, token=token)
        self.assertEqual(status, 201, wh)

        self.published_events.clear()
        status, prod = self._call(self.seller_svc, "POST", "/sellers/me/products", {
            "name": "Teclado Mecánico E2E",
            "category_id": "CAT-TECH",
            "price": 1500.00,
            "initial_stock": 10,
            "warehouse_id": wh["id"],
            "images": ["https://example.com/teclado.jpg"],
            "tags": ["gaming"],
            "attributes": {"switch": "red"},
        }, token=token)
        self.assertEqual(status, 201, prod)
        prod_public_id = prod["public_id"]

        # 5. Worker catalog-sync-worker procesa ProductUpserted
        prod_events = [e for e in self.published_events if e["detail-type"] == "ProductUpserted"]
        self.assertEqual(len(prod_events), 1)
        self.catalog_sync_wk.lambda_handler(
            {"Records": [{"body": json.dumps(prod_events[0])}]},
            None,
        )

        # 6. Lectura en catalog-read-service (MySQL + DynamoDB)
        status, prod_detail = self._call(
            self.catalog_svc, "GET", f"/products/{prod_public_id}",
            path_params={"public_id": prod_public_id},
        )
        self.assertEqual(status, 200, prod_detail)
        self.assertEqual(prod_detail["name"], "Teclado Mecánico E2E")

        # 7. Carrito: agregar producto y consultar
        status, cart = self._call(self.cart_svc, "POST", "/cart/items", {
            "product_public_id": prod_public_id,
            "quantity": 2,
        }, token=token)
        self.assertEqual(status, 200, cart)
        self.assertEqual(len(cart["items"]), 1)

        # 8. Opciones de envío
        status, ship_opts = self._call(
            self.logistics_svc, "GET", "/checkout/shipping-options",
            token=token, query={"address_id": str(address_id)},
        )
        self.assertEqual(status, 200, ship_opts)
        shipping_method_id = ship_opts[0]["methods"][0]["shipping_method_id"]

        # 9. Checkout
        self.published_events.clear()
        status, order = self._call(self.checkout_svc, "POST", "/checkout", {
            "payment_method_id": payment_method_id,
            "shipping_address_id": address_id,
            "seller_shipping_selections": [
                {"seller_id": seller_id, "shipping_method_id": shipping_method_id}
            ],
        }, token=token)
        self.assertEqual(status, 201, order)
        order_id = order["order_id"]

        # 10. Workers de OrderPaid: inventory-worker (MySQL) y logistics-order-worker (Postgres)
        order_events = [e for e in self.published_events if e["detail-type"] == "OrderPaid"]
        self.assertEqual(len(order_events), 1)
        sqs_order_event = {"Records": [{"body": json.dumps(order_events[0])}]}
        self.inventory_wk.lambda_handler(sqs_order_event, None)
        self.logistics_wk.lambda_handler(sqs_order_event, None)

        # 11. Seller actualiza envío -> notifications-worker actualiza orden a COMPLETED
        status, shipments = self._call(self.logistics_svc, "GET", "/sellers/me/shipments", token=token)
        self.assertEqual(status, 200, shipments)
        shipment_id = next(s["id"] for s in shipments if s["seller_id"] == seller_id)

        self.published_events.clear()
        status, updated_ship = self._call(
            self.logistics_svc, "PATCH", f"/sellers/me/shipments/{shipment_id}",
            {"tracking_number": "TRK-E2E-123", "status": "DELIVERED"},
            token=token, path_params={"shipment_id": str(shipment_id)},
        )
        self.assertEqual(status, 200, updated_ship)

        ship_events = [e for e in self.published_events if e["detail-type"] == "ShipmentUpdated"]
        self.assertEqual(len(ship_events), 1)
        self.notifications_wk.lambda_handler(
            {"Records": [{"body": json.dumps(ship_events[0])}]},
            None,
        )

        # 12. Verificar orden finalizada y métricas del seller en DynamoDB
        status, final_order = self._call(
            self.checkout_svc, "GET", f"/orders/{order_id}",
            token=token, path_params={"order_id": str(order_id)},
        )
        self.assertEqual(status, 200, final_order)
        self.assertEqual(final_order["status"], "COMPLETED")
        self.assertEqual(final_order["shipments"][0]["tracking_number"], "TRK-E2E-123")

        status, metrics = self._call(self.seller_svc, "GET", "/sellers/me/metrics", token=token)
        self.assertEqual(status, 200, metrics)
        self.assertEqual(metrics["total_products"], 1)
        self.assertEqual(metrics["total_orders"], 1)
        self.assertEqual(metrics["total_units_sold"], 2)
        self.assertEqual(metrics["total_revenue"], 3000.0)
        self.assertEqual(metrics["shipments"]["delivered"], 1)


if __name__ == "__main__":
    unittest.main()
