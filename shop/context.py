from django.conf import settings

def business(request):
    return {"BUSINESS_NAME": settings.BUSINESS_NAME, "BUSINESS_PHONE": settings.BUSINESS_PHONE,
            "SWIFTINK_WHATSAPP": settings.SWIFTINK_WHATSAPP}
