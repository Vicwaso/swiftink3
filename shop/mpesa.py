import base64
import requests
from django.conf import settings
from django.utils import timezone


def _base():
    return "https://api.safaricom.co.ke" if settings.MPESA_ENV == "production" \
        else "https://sandbox.safaricom.co.ke"


def _token():
    r = requests.get(_base() + "/oauth/v1/generate?grant_type=client_credentials",
                     auth=(settings.MPESA_CONSUMER_KEY, settings.MPESA_CONSUMER_SECRET), timeout=20)
    r.raise_for_status()
    return r.json()["access_token"]


def callback_url():
    return f"{settings.SITE_URL}/mpesa/callback/{settings.MPESA_CALLBACK_SECRET}/"


def stk_push(phone, amount, reference, description):
    """Sends an STK prompt. Returns the CheckoutRequestID."""
    ts = timezone.localtime().strftime("%Y%m%d%H%M%S")
    password = base64.b64encode(
        f"{settings.MPESA_SHORTCODE}{settings.MPESA_PASSKEY}{ts}".encode()).decode()
    payload = {
        "BusinessShortCode": settings.MPESA_SHORTCODE,
        "Password": password,
        "Timestamp": ts,
        "TransactionType": settings.MPESA_TRANSACTION_TYPE,
        "Amount": int(amount),
        "PartyA": phone,
        "PartyB": settings.MPESA_PARTYB or settings.MPESA_SHORTCODE,
        "PhoneNumber": phone,
        "CallBackURL": callback_url(),
        "AccountReference": reference[:12],
        "TransactionDesc": description[:13],
    }
    r = requests.post(_base() + "/mpesa/stkpush/v1/processrequest", json=payload, timeout=30,
                      headers={"Authorization": f"Bearer {_token()}"})
    data = r.json()
    if r.status_code != 200 or str(data.get("ResponseCode")) != "0":
        raise RuntimeError(data.get("errorMessage") or data.get("ResponseDescription") or "STK push failed")
    return data["CheckoutRequestID"]
