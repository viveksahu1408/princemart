from django.db.models import Sum
from django.db.models.signals import post_save
from django.dispatch import receiver
from .models import ProductVariant


@receiver(post_save, sender=ProductVariant)
def sync_product_stock_from_variants(sender, instance, **kwargs):
    product = instance.product
    total = (
        ProductVariant.objects.filter(product=product, is_active=True)
        .aggregate(total=Sum('stock_quantity'))['total']
    )
    synced_stock = total if total is not None else 0
    if product.stock_quantity != synced_stock:
        product.stock_quantity = synced_stock
        product.save(update_fields=['stock_quantity'])

@receiver(post_save, sender=ProductVariant)
def sync_product_stock_from_variants(sender, instance, **kwargs):
    product = instance.product
    total = (
        ProductVariant.objects.filter(product=product, is_active=True)
        .aggregate(total=Sum('stock_quantity'))['total']
    )
    synced_stock = total if total is not None else 0
    if product.stock_quantity != synced_stock:
        product.stock_quantity = synced_stock
        product.save(update_fields=['stock_quantity'])