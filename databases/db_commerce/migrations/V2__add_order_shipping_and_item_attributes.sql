-- =========================================================
-- DB_COMMERCE - PostgreSQL (V2)
-- Agrega columnas usadas por cart-service y checkout-orders-service
-- =========================================================

ALTER TABLE cart_items
    ADD COLUMN IF NOT EXISTS selected_attributes JSONB NULL;

ALTER TABLE orders
    ADD COLUMN IF NOT EXISTS shipping_address_id BIGINT NULL REFERENCES address(id);

ALTER TABLE order_items
    ADD COLUMN IF NOT EXISTS selected_attributes JSONB NULL;
