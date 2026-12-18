

"""
app/services/sms.py
--------------------
SMS delivery via Ego SMS (Pahappa Comms).
"""

import re

import httpx

from app.core.config import settings
from app.core.logging import get_logger

logger = get_logger(__name__)

EGOSMS_ENDPOINT = "https://comms.egosms.co/api/v1/json/"


def _normalize_phone(phone: str) -> str:
    value = re.sub(r"[\s\-()]", "", phone.strip())

    if value.startswith("+"):
        value = value[1:]
    elif value.startswith("00"):
        value = value[2:]
    elif value.startswith("0"):
        value = "256" + value[1:]

    if not re.fullmatch(r"256[0-9]{9}", value):
        raise ValueError("Invalid Ugandan phone number")

    return value


class SMSService:

    async def send(self, phone: str, message: str) -> bool:
        username = settings.EGOSMS_USERNAME
        password = settings.EGOSMS_PASSWORD
        sender_id = settings.EGOSMS_SENDER_ID

        if not username or not password:
            logger.error("egosms_credentials_missing")
            return False

        if not sender_id or len(sender_id) > 11:
            logger.error("egosms_sender_id_missing_or_invalid")
            return False

        try:
            recipient = _normalize_phone(phone)

            payload = {
                "method": "SendSms",
                "userdata": {
                    "username": username,
                    "password": password,
                },
                "msgdata": [
                    {
                        "number": recipient,
                        "message": message,
                        "senderid": sender_id,
                        "priority": 1,
                    }
                ],
            }

            async with httpx.AsyncClient(timeout=25.0) as client:
                response = await client.post(
                    EGOSMS_ENDPOINT,
                    json=payload,
                    headers={"Content-Type": "application/json"},
                )

            # Read the response body BEFORE checking HTTP status.
            # Ego SMS may return useful JSON error details with HTTP 400.
            try:
                result = response.json()
            except ValueError:
                logger.error(
                    "egosms_invalid_response",
                    http_status=response.status_code,
                    response_body=response.text[:500],
                )
                return False

            if response.status_code >= 400:
                logger.error(
                    "egosms_http_error",
                    status_code=response.status_code,
                    provider_message=result.get(
                        "Message", "No error message returned"
                    ),
                )
                return False

            if result.get("Status") == "OK":
                logger.info(
                    "egosms_sms_accepted",
                    tracking_code=result.get("MsgFollowUpUniqueCode"),
                )
                return True

            logger.warning(
                "egosms_sms_rejected",
                provider_message=result.get(
                    "Message", "Unknown provider error"
                ),
            )
            return False

        except ValueError as exc:
            logger.warning("sms_invalid_phone", error=str(exc))
            return False

        except httpx.TimeoutException:
            logger.error("egosms_timeout")
            return False

        except httpx.RequestError as exc:
            logger.error("egosms_connection_error", error=str(exc))
            return False

        except Exception as exc:
            logger.error("egosms_unexpected_error", error=str(exc))
            return False


sms_service = SMSService()
