from django.core.management.base import BaseCommand
from shop.models import PriceTier, Product, StockItem


class Command(BaseCommand):
    help = "Adds example products, price tiers and stock items. Edit the prices in /admin/ before real use."

    def handle(self, *a, **k):
        for name, tiers in {"Business cards (100)": [(1, 900), (5, 800)], "A5 flyers": [(1, 25), (100, 18)],
                            "Stickers": [(1, 40), (50, 30)], "Banner (per sqm)": [(1, 1200)]}.items():
            p, _ = Product.objects.get_or_create(name=name)
            for q, price in tiers:
                PriceTier.objects.get_or_create(product=p, min_quantity=q, defaults={"unit_price": price})
        for n, u, q, r in [("A4 paper 80gsm", "reams", 10, 3), ("350gsm art card", "sheets", 500, 100),
                           ("Black ink", "cartridges", 4, 2)]:
            StockItem.objects.get_or_create(name=n, defaults={"unit": u, "quantity": q, "reorder_level": r})
        self.stdout.write("Demo data added. These prices are placeholders.")
