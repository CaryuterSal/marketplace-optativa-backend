import json
import os
from datetime import datetime, timezone
import boto3
from shared.http_responses import CustomEncoder

_eb_client = None


def get_eventbridge():
    global _eb_client
    if _eb_client is None:
        _eb_client = boto3.client(
            "events",
            region_name=os.environ.get("AWS_REGION", "us-east-1"),
        )
    return _eb_client


def publish_event(source: str, detail_type: str, detail: dict):
    """
    Publica un evento de dominio en Amazon EventBridge.
    source: ej. 'marketplace.checkout' | 'marketplace.seller' | 'marketplace.logistics'
    detail_type: ej. 'OrderPaid' | 'ProductUpserted' | 'ShipmentUpdated'
    """
    bus_name = os.environ.get("EVENT_BUS_NAME", "marketplace-events-bus")
    envelope = {
        "event_version": "1.0",
        "occurred_at": datetime.now(timezone.utc).isoformat(),
        "data": detail,
    }
    resp = get_eventbridge().put_events(
        Entries=[
            {
                "Source": source,
                "DetailType": detail_type,
                "Detail": json.dumps(envelope, cls=CustomEncoder),
                "EventBusName": bus_name,
            }
        ]
    )
    if resp.get("FailedEntryCount", 0) > 0:
        raise RuntimeError(f"Error publicando evento {detail_type} en EventBridge: {resp}")
    return resp["Entries"][0]["EventId"]
