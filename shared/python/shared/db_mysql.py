import os
import pymysql
from pymysql.cursors import DictCursor

_pools = {}


def _get_env(*keys: str, default: str | None = None) -> str:
    for key in keys:
        val = os.environ.get(key)
        if val:
            return val
    if default is not None:
        return default
    raise KeyError(f"Missing required environment variable; tried: {', '.join(keys)}")


def get_connection(db_name: str = "db_catalog"):
    """
    Reutiliza la conexión TCP a MySQL en warm starts de AWS Lambda.
    """
    global _pools
    conn = _pools.get(db_name)
    if conn is not None:
        try:
            conn.ping(reconnect=True)
            return conn
        except Exception:
            _pools.pop(db_name, None)

    host = _get_env(
        "RDS_PROXY_MYSQL_HOST",
        "MYSQL_HOST",
        "DB_CATALOG_USER_HOST",
        "RDS_PROXY_HOST",
        "DB_HOST",
    )
    port = int(_get_env("MYSQL_PORT", "DB_CATALOG_USER_PORT", "DB_PORT", default="3306"))
    user = _get_env("MYSQL_USER", "DB_CATALOG_USER_NAME", "DB_USER")
    password = _get_env(
        "MYSQL_PASSWORD",
        "DB_CATALOG_USER_PASSWORD",
        "DB_CATALOG_USER_PASSWOD",
        "DB_PASSWORD",
    )

    conn = pymysql.connect(
        host=host,
        port=port,
        user=user,
        password=password,
        database=db_name,
        charset="utf8mb4",
        cursorclass=DictCursor,
        autocommit=False,
        connect_timeout=5,
    )
    _pools[db_name] = conn
    return conn
