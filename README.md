# 🛒 Marketplace Serverless Backend (AWS)

Backend serverless para una plataforma de **Marketplace multi-vendedor**, construido en **Python 3.12** bajo una arquitectura **orientada a eventos (Event-Driven)**, **CQRS** y **persistencia políglota** sobre **AWS**.

---

## 📋 Tabla de Contenidos

- [Visión General de la Arquitectura](#-visión-general-de-la-arquitectura)
- [Persistencia Políglota y Modelo de Datos](#-persistencia-políglota-y-modelo-de-datos)
- [Microservicios Síncronos y API Gateway](#-microservicios-síncronos-y-api-gateway)
- [Procesamiento Asíncrono (EventBridge + SQS + Workers)](#-procesamiento-asíncrono-eventbridge--sqs--workers)
- [Red, VPC y Seguridad en AWS](#-red-vpc-y-seguridad-en-aws)
- [Estructura del Repositorio](#-estructura-del-repositorio)
- [Pruebas Locales y Contratos](#-pruebas-locales-y-contratos)
- [Decisiones Técnicas y Mejoras para Producción](#-decisiones-técnicas-y-mejoras-para-producción)

---

## 🏛️ Visión General de la Arquitectura

El sistema separa el tráfico en dos capas principales para garantizar baja latencia en la experiencia de usuario y resiliencia en los procesos de negocio:

1. **Capa Síncrona (Request / Response):** Exposición de endpoints REST/HTTP mediante **Amazon API Gateway (HTTP API v2)** hacia **8 funciones AWS Lambda** que atienden autenticación, perfil, catálogo, carrito, checkout, gestión de vendedores y logística.
2. **Capa Asíncrona (Event-Driven + Fan-Out):** Los eventos de dominio (`OrderPaid`, `ProductUpserted`, `ShipmentUpdated`) se publican en **Amazon EventBridge** (`marketplace-events-bus`), que los distribuye hacia colas **Amazon SQS** para ser procesados por **4 Workers Lambda** encargados de descontar inventario, dividir envíos por vendedor, sincronizar la vista de lectura en DynamoDB y enviar notificaciones por **SNS (SMS)** y **SES (Email HTML)**.

![Diagrama de Arquitectura Serverless en AWS](docs/architecture-diagram.png)

### Flujo de eventos principal

```mermaid
flowchart LR
    Client["Cliente / App / Postman"] --> APIGW["API Gateway HTTP v2\n(stage: prod)"]
    APIGW --> Sync["8 Lambdas Síncronas\n(VPC - us-east-1a)"]

    Sync -- "OrderPaid / ProductUpserted / ShipmentUpdated" --> EB["EventBridge\nmarketplace-events-bus"]

    EB -- "on-order-paid" --> QShip["SQS: shipments-creation-queue"]
    EB -- "on-order-paid" --> QInv["SQS: inventory-deduction-queue"]
    EB -- "on-order-paid & on-shipment-updated" --> QNotif["SQS: notifications-queue"]
    EB -- "on-product-paid" --> QSync["SQS: catalog-dynamo-sync-queue"]

    QShip --> WLog["logistics-order-worker"]
    QInv --> WInv["inventory-worker"]
    QNotif --> WNotif["notifications-worker"]
    QSync --> WSync["catalog-sync-worker"]

    WLog --> PG[("RDS PostgreSQL\ndb-commerce")]
    WInv --> MY[("RDS MySQL\ndb-catalog")]
    WSync --> DDB[("DynamoDB\nCQRS / Sesiones")]
    WNotif --> SNS["Amazon SNS (SMS)"]
    WNotif --> SES["Amazon SES (Email HTML)"]
```

---

## 🗄️ Persistencia Políglota y Modelo de Datos

En lugar de forzar un único motor para todo el sistema, cada dominio utiliza la base de datos que mejor se adapta a sus patrones de acceso:

![Diagrama Entidad-Relación (ERD)](docs/erd.png)

| Motor / Servicio | Instancia / Tablas | AZ / Modo | Responsabilidad en el Marketplace |
| :--- | :--- | :--- | :--- |
| **RDS PostgreSQL 18.3** | `db-commerce` (`db.t4g.micro`, `20 GB gp2`) | `us-east-1d` (Single-AZ) | **Núcleo transaccional y geoespacial:** usuarios, teléfonos, códigos OTP (`validation_codes`), códigos postales, direcciones con `geo_point`, vendedores, métodos de pago tokenizados, carritos, órdenes y envíos multi-vendedor. |
| **RDS MySQL 8.4.11** | `db-catalog` (`db.t4g.micro`, `20 GB gp2`) | `us-east-1d` (Single-AZ) | **Fuente de verdad de catálogo e inventario:** productos (`products`), historial de precios (`product_revisions`), descuentos (`discounts`), almacenes (`warehouses`) y stock (`inventory`) con bloqueo pesimista `FOR UPDATE`. |
| **Amazon DynamoDB** | `Products`, `Categories`, `Tags`, `UserSessions` | `PAY_PER_REQUEST` (On-Demand) | **Lecturas de alta concurrencia (CQRS) y sesiones:** proyección rápida del catálogo con atributos dinámicos y etiquetas en tendencia (`UsageCount`), además de validación de sesiones JWT en milisegundos con **TTL automático** (`ExpiresAt`) en `UserSessions`. |

### Tablas de DynamoDB

| Tabla | Partition Key | TTL | Descripción |
| :--- | :--- | :--- | :--- |
| `Products` | `ProductID` (`S`) | Desactivado | Vista de lectura rápida (CQRS): `SellerID`, `Name`, `CategoryID`, `Price`, `Status`, `Tags`, `Images`, `Attributes`, `CreatedAt`. |
| `Categories` | `CategoryID` (`S`) | Desactivado | Catálogo público de categorías para consultas rápidas (`GET /categories`). |
| `Tags` | `TagID` (`S`) | Desactivado | Etiquetas con contador atómico `UsageCount` y `Slug` para `GET /tags/trending`. |
| `UserSessions` | `SessionID` (`S`) | **Activado** (`ExpiresAt`) | Sesiones JWT activas (`UserID`, `AuthToken`, `DeviceInfo`, `IPAddress`, `CreatedAt`). Permite revocación inmediata y expiración automática a las 24 h. |

---

## ⚡ Microservicios Síncronos y API Gateway

- **API Gateway:** `Marketplace BFF and Commerce API` (HTTP API v2, ID `f7r77j0fic`, stage `prod`)
- **Endpoint base:** `https://f7r77j0fic.execute-api.us-east-1.amazonaws.com`
- **Autenticación:** Las rutas utilizan validación manual de **JWT HS256** dentro de cada Lambda (`shared.jwt_auth.require_auth(event)`), verificando firma y existencia de la sesión activa en DynamoDB `UserSessions`.
- **Runtime común:** Python 3.12 (`x86_64`), handler `lambda_function.lambda_handler`, rol `marketplace-lambda-role` y capa compartida `marketplace-shared-layer` (`PyJWT`, `PyMySQL`, `psycopg2`, `cryptography` y módulo interno `shared/`).

### Mapa de rutas y microservicios

| Microservicio Lambda | Mem / Timeout | Bases / Servicios | Rutas en API Gateway y Función |
| :--- | :--- | :--- | :--- |
| `lambda-auth-service` | `512 MB` / `60s` | PG, DynamoDB (`UserSessions`), SNS | `POST /auth/phone/send-code`, `POST /auth/phone/verify`, `POST /auth/register` *(y `handle_logout` implementado)*. Autenticación passwordless con OTP de 5 dígitos vía SMS. |
| `lambda-user-profile-service` | `128 MB` / `10s` | PG | `GET /users/me`, `PATCH /users/me`, `GET /users/me/addresses`, `POST /users/me/addresses`. Perfil y direcciones con coordenadas `geo_point`. |
| `lambda-payment-methods-service` | `128 MB` / `3s` | PG | `GET /users/me/payment-methods`, `POST /users/me/payment-methods`. Registro y consulta de métodos de pago tokenizados. |
| `lambda-catalog-read-service` | `128 MB` / `3s` | DynamoDB, MySQL | `GET /categories`, `GET /tags/trending`, `GET /products`, `GET /products/{public_id}`. **Lado de lectura CQRS**: lee DynamoDB y enriquece en tiempo real con stock y descuentos activos desde MySQL. |
| `lambda-cart-service` | `128 MB` / `3s` | PG, MySQL, DynamoDB | `GET /cart`, `POST /cart/items`, `DELETE /cart/items/{item_id}`. Gestión de carrito activo con validación de precios/descuentos en MySQL e imágenes en DynamoDB. |
| `lambda-checkout-orders-service` | `128 MB` / `3s` | PG, MySQL, **EventBridge** | `POST /checkout`, `GET /orders`, `GET /orders/{order_id}`. Convierte el carrito en orden pagada en PG y publica **`OrderPaid`**. |
| `seller-catalog-service` | `128 MB` / `3s` | PG, MySQL, **EventBridge** | `POST /sellers/onboarding`, `GET /sellers/me/warehouses`, `POST /sellers/me/warehouses`, `POST /sellers/me/products`, `PATCH /sellers/me/products/{public_id}/price`, `POST /sellers/me/products/{public_id}/discounts`. **Lado de escritura del vendedor**; publica **`ProductUpserted`**. |
| `logistics-shipping-service` | `128 MB` / `3s` | PG, MySQL, **EventBridge** | `GET /checkout/shipping-options`, `GET /sellers/me/shipments`, `PATCH /sellers/me/shipments/{shipment_id}`. Cotización y seguimiento de envíos; publica **`ShipmentUpdated`**. |

---

## 🔄 Procesamiento Asíncrono (EventBridge + SQS + Workers)

El bus personalizado **`marketplace-events-bus`** enruta los eventos hacia 4 colas principales en **Amazon SQS** (`VisibilityTimeout = 30s`, retención `4 días`), cada una consumida por un Worker Lambda (`BatchSize = 10`):

| Regla EventBridge | Evento (`detail-type`) | Cola SQS | Worker Lambda | Responsabilidad |
| :--- | :--- | :--- | :--- | :--- |
| `on-product-paid` | `ProductUpserted` | `catalog-dynamo-sync-queue` | `catalog-sync-worker` | Sincroniza productos nuevos (`CREATED`) o cambios de precio (`PRICE_UPDATED`) hacia DynamoDB `Products` y actualiza `UsageCount` en `Tags`. |
| `on-order-paid` | `OrderPaid` | `inventory-deduction-queue` | `inventory-worker` | Descuenta el stock en MySQL dentro de una transacción con **bloqueo pesimista (`SELECT ... FOR UPDATE`)** para evitar sobreventa. |
| `on-order-paid` | `OrderPaid` | `shipments-creation-queue` | `logistics-order-worker` | Verifica idempotencia, agrupa los `order_items` **por vendedor (`sellers_id`)** y crea envíos independientes en PostgreSQL. |
| `on-order-paid` / `on-shipment-updated` | `OrderPaid`, `ShipmentUpdated` | `notifications-queue` | `notifications-worker` | Consulta datos del usuario en PostgreSQL y envía SMS (**SNS**, formato E.164) y/o correos HTML (**SES**) usando las plantillas de `email-templates/`. |

> Cada cola principal cuenta con su respectiva Dead-Letter Queue asociada (`catalog-sync-dlq`, `inventory-dlq`, `notifications-dql`, `shipments-dlq`) para aislamiento de fallos.

---

## 🌐 Red, VPC y Seguridad en AWS

Toda la infraestructura opera en la región **`us-east-1`** (N. Virginia) dentro de la VPC **`vpc-08a3a03e9aecd84a5`** (`172.31.0.0/16`):

| Recurso | Identificador | AZ | Propósito |
| :--- | :--- | :--- | :--- |
| **Subred privada (12 Lambdas)** | `subnet-09ed3c4fc245002cd` (`172.31.0.0/20`) | `us-east-1a` | Aísla las Lambdas con acceso local a ambas bases RDS y salida controlada vía NAT. |
| **NAT Gateway** | `nat-00b194c54b7550058` (en `subnet-0edab887c56d9c47d`) | `us-east-1b` | Permite que las Lambdas dentro de la VPC alcancen APIs públicas de AWS (SNS, SES, EventBridge, SQS). |
| **VPC Endpoint (Gateway)** | `vpce-0cfca32f81eca7ee2` | Regional | Acceso directo y privado hacia **DynamoDB** sin salir a internet desde la tabla de rutas principal. |
| **Internet Gateway** | `igw-0e69bd748f8579f96` | Regional | Conectividad pública para la subred del NAT Gateway. |
| **RDS `db-catalog` / `db-commerce`** | Endpoints privados en `us-east-1d` | `us-east-1d` | Bases de datos **no públicas** (`PubliclyAccessible: false`), accesibles solo desde la VPC y dirección autorizada. |

### Security Groups

- **`sg-0423c2ca53dba601a` (`default`):** Asignado a las 12 funciones Lambda.
- **`sg-0951bfc0558b532f5` (`rds-db-catalogs`):** Permite TCP `3306` (MySQL) desde la VPC `172.31.0.0/16`.
- **`sg-0e4a367f58343714e` (`rds-db-commerce`):** Permite TCP `5432` (PostgreSQL) desde la VPC `172.31.0.0/16`.
- **`sg-0b6961216d7eaf4b8` (`vpce-aws-services-sg`):** Preparado para tráfico HTTPS (`443`) hacia VPC Interface Endpoints dentro de `172.31.0.0/16`.

---

## 📁 Estructura del Repositorio

```text
.
├── contracts/                  # Contratos de API (OpenAPI 3.1 y colección de Postman)
│   ├── marketplace-openapi.yaml
│   └── marketplace-postman-collection.json
├── databases/                  # Esquemas, migraciones SQL, seeds y diseño NoSQL
│   ├── catalog_docs/docs.jsonc
│   ├── db_catalog/             # Migraciones y seeds para MySQL
│   └── db_commerce/            # Migraciones (V1, V2) y seeds para PostgreSQL
├── dist/                       # Paquetes .zip listos para despliegue en AWS Lambda
├── docs/                       # Diagramas oficiales del proyecto
│   ├── architecture-diagram.png
│   └── erd.png
├── email-templates/            # Plantillas HTML para Amazon SES
│   ├── order_paid.html
│   ├── shipment_delivered.html
│   ├── shipment_shipped.html
│   └── welcome.html
├── services/                   # 8 microservicios Lambda síncronos
│   ├── auth-service/
│   ├── cart-service/
│   ├── catalog-read-service/
│   ├── checkout-orders-service/
│   ├── logistics-shipping-service/
│   ├── payment-methods-service/
│   ├── seller-catalog-service/
│   └── user-profile-service/
├── shared/                     # Código fuente y dependencias de marketplace-shared-layer
│   ├── requirements.txt
│   └── python/shared/          # db_postgres, db_mysql, db_dynamo, jwt_auth, event_bus, etc.
├── tests/                      # Entorno local con Docker Compose y pruebas E2E
│   ├── docker-compose.yml
│   └── test_e2e.py
└── workers/                    # 4 workers Lambda asíncronos disparados por SQS
    ├── catalog-sync-worker/
    ├── inventory-worker/
    ├── logistics-order-worker/
    └── notifications-worker/
```

---

## 🧪 Pruebas Locales y Contratos

1. **Contratos de API:** Puedes importar [contracts/marketplace-postman-collection.json](contracts/marketplace-postman-collection.json) en Postman o revisar la especificación completa en [contracts/marketplace-openapi.yaml](contracts/marketplace-openapi.yaml).
2. **Bases de datos locales:** El archivo [tests/docker-compose.yml](tests/docker-compose.yml) levanta contenedores de **PostgreSQL 16** (`db_commerce`) y **MySQL 8.0** (`db_catalog`) aplicando automáticamente las migraciones iniciales de `databases/`.
3. **Pruebas End-to-End:** Copia `.env.example` a `.env` con tus credenciales locales y ejecuta [tests/test_e2e.py](tests/test_e2e.py) para validar los flujos principales.

```bash
# Levantar bases de datos locales para pruebas
docker compose -f tests/docker-compose.yml up -d

# Ejecutar suite de pruebas E2E
python3 tests/test_e2e.py
```

---

## 🛡️ Decisiones Técnicas y Mejoras para Producción

### Por qué se diseñó así
- **Desacoplamiento con EventBridge + SQS:** El checkout responde rápido al cliente tras registrar la orden y delega inventario, logística y notificaciones en paralelo. Si un servicio externo (SNS/SES) falla temporalmente, SQS reintenta sin afectar la compra.
- **Control de sobreventa:** `inventory-worker` utiliza transacciones SQL con `SELECT ... FOR UPDATE` para serializar el descuento de stock concurrente.
- **Idempotencia en logística:** `logistics-order-worker` valida si ya existen registros en `shipments` para `order_carts_id` antes de crear envíos, evitando duplicados ante reintentos de SQS.
- **Reutilización en *warm starts*:** La capa `shared/` mantiene pools/conexiones globales entre invocaciones y ya contempla soporte para **RDS Proxy** (`RDS_PROXY_PG_HOST` / `RDS_PROXY_MYSQL_HOST`).

### Roadmap de endurecimiento para producción
De la auditoría de la cuenta actual se identifican ajustes puntuales recomendados antes de pasar a un entorno productivo real:

1. **Alta Disponibilidad (Multi-AZ):** Migrar ambos RDS a `MultiAZ: true` y distribuir las Lambdas en al menos 2 subredes privadas en AZs distintas.
2. **Redrive Policy de SQS:** Verificar que las políticas `RedrivePolicy` apunten desde cada cola principal hacia su respectiva DLQ (actualmente quedaron invertidas en consola).
4. **Mínimo privilegio y secretos:** Reemplazar el rol único con políticas `FullAccess` por roles IAM granulares por microservicio y mover credenciales de variables de entorno a **AWS Secrets Manager**.
