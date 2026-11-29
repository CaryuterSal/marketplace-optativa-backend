import html
import os
from pathlib import Path
import boto3

_sns_client = None
_ses_client = None

COUNTRY_DIAL_CODES = {
    "MX": "+52",
    "US": "+1",
    "CA": "+1",
    "CO": "+57",
    "AR": "+54",
    "CL": "+56",
    "PE": "+51",
    "ES": "+34",
    "BR": "+55",
}


def _get_sns():
    global _sns_client
    if _sns_client is None:
        _sns_client = boto3.client("sns", region_name=os.environ.get("AWS_REGION", "us-east-1"))
    return _sns_client


def _get_ses():
    global _ses_client
    if _ses_client is None:
        _ses_client = boto3.client("ses", region_name=os.environ.get("AWS_REGION", "us-east-1"))
    return _ses_client


def format_e164(country_code: str, phone_number: str) -> str:
    cleaned = "".join(ch for ch in phone_number.strip() if ch.isdigit() or ch == "+")
    if cleaned.startswith("+"):
        return cleaned
    dial = COUNTRY_DIAL_CODES.get((country_code or "").upper().strip())
    if not dial:
        raise ValueError(f"Código de país no soportado para SMS E.164: {country_code}")
    return f"{dial}{cleaned}"


def send_sms(country_code: str, phone_number: str, message: str) -> str | None:
    """Envía un SMS vía Amazon SNS en formato E.164."""
    if os.environ.get("SMS_ENABLED", "true").lower() == "false":
        print(f"[SMS_DISABLED] Para {country_code} {phone_number}: {message}")
        return None

    e164 = format_e164(country_code, phone_number)
    resp = _get_sns().publish(
        PhoneNumber=e164,
        Message=message,
        MessageAttributes={
            "AWS.SNS.SMS.SMSType": {
                "DataType": "String",
                "StringValue": os.environ.get("SNS_SMS_TYPE", "Transactional"),
            }
        },
    )
    return resp.get("MessageId")


def _find_templates_dir() -> Path:
    custom = os.environ.get("EMAIL_TEMPLATES_DIR")
    if custom:
        return Path(custom)
    # En Lambda o local: buscar email-templates/ relativo al cwd o padres de este archivo
    candidates = [
        Path.cwd() / "email-templates",
        Path(__file__).resolve().parents[3] / "email-templates",
        Path("/opt/email-templates"),
    ]
    for path in candidates:
        if path.is_dir():
            return path
    raise FileNotFoundError("No se encontró la carpeta email-templates.")


def render_email_template(template_name: str, context: dict) -> str:
    tpl_path = _find_templates_dir() / template_name
    content = tpl_path.read_text(encoding="utf-8")
    for key, value in context.items():
        content = content.replace(f"{{{{{key}}}}}", html.escape(str(value)))
    return content


def send_email(to_email: str, subject: str, template_name: str, context: dict) -> str | None:
    """Renderiza una plantilla HTML de email-templates/ y la envía vía Amazon SES."""
    if os.environ.get("EMAIL_ENABLED", "true").lower() == "false":
        print(f"[EMAIL_DISABLED] Para {to_email} | {subject} ({template_name})")
        return None

    source = os.environ.get("SES_FROM_EMAIL")
    if not source:
        raise KeyError("Missing required environment variable: SES_FROM_EMAIL")

    html_body = render_email_template(template_name, context)
    resp = _get_ses().send_email(
        Source=source,
        Destination={"ToAddresses": [to_email]},
        Message={
            "Subject": {"Data": subject, "Charset": "UTF-8"},
            "Body": {"Html": {"Data": html_body, "Charset": "UTF-8"}},
        },
    )
    return resp.get("MessageId")
