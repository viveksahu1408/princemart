from decimal import Decimal
from django.conf import settings
from django.db import models
from django.contrib.auth.models import User
import datetime
from django.db.models import Sum
import json

# --- KATNI AREA LIST (Dropdown ke liye) ---
KATNI_AREAS = (
    ('madhavnagar', 'Madhav Nagar'),
)

# open street map adding
class DeliveryZone(models.Model):
    name = models.CharField(max_length=100, help_text="Area Zone Name (e.g. Ameerganj Zone)")
    is_active = models.BooleanField(default=True)
    coordinates = models.TextField(help_text="JSON format me Leaflet.js polygon coordinates", default="[]")

    def get_coordinates_list(self):
        try:
            return json.loads(self.coordinates)
        except Exception:
            return []

    def __str__(self):
        return self.name


# 1. Category (Samaan ki list)
class Category(models.Model):
    name = models.CharField(max_length=50)
    image = models.ImageField(upload_to='uploads/category/', blank=True, null=True)

    def __str__(self):
        return self.name

    class Meta:
        verbose_name_plural = "Categories"


# 2. Product (Asli Maal)
class Product(models.Model):
    category = models.ForeignKey(Category, on_delete=models.CASCADE, default=1)
    name = models.CharField(max_length=100)
    description = models.TextField(default='', blank=True, null=True)

    VARIANT_TYPES = (
        ('weight', 'Weight / Size (Grocery ke liye)'),
        ('color', 'Color / Rang (Crockery/Jug ke liye)'),
    )
    variant_type = models.CharField(
        max_length=20,
        choices=VARIANT_TYPES,
        default='weight',
        help_text="Customer ko kya dikhana hai: Gram/Ltr ya Color?"
    )

    market_price = models.DecimalField(default=0, max_digits=10, decimal_places=2, help_text="MRP (Kata hua rate)")
    total_sold = models.IntegerField(default=0, help_text="Ab tak kitne bike")
    cost_price = models.DecimalField(default=0, max_digits=10, decimal_places=2, help_text="Khareed Rate")
    selling_price = models.DecimalField(default=0, max_digits=10, decimal_places=2, help_text="Bechne ka Rate")
    stock_quantity = models.IntegerField(default=0, help_text="Stock me kitna hai")
    is_active = models.BooleanField(default=True)
    show_on_online = models.BooleanField(
        default=True,
        help_text="Tick hai toh YP-Mart/App par dikhega; untick hai toh sirf dukaan/stock ke liye"
    )
    image = models.ImageField(upload_to='uploads/product/')

    UNIT_CHOICES = (
        ('kg', 'Kilogram'),
        ('ltr', 'Liter'),
        ('pcs', 'Pieces'),
        ('pkt', 'Packet'),
    )
    unit = models.CharField(max_length=10, choices=UNIT_CHOICES, default='pcs')

    def get_discount_percentage(self):
        if self.market_price > self.selling_price:
            discount = ((self.market_price - self.selling_price) / self.market_price) * 100
            return round(discount)
        return 0

    def __str__(self):
        return self.name

    @property
    def total_stock(self):
        try:
            total = self.variants.filter(is_active=True).aggregate(Sum('stock_quantity'))['stock_quantity__sum']
        except AttributeError:
            total = self.productvariant_set.filter(is_active=True).aggregate(Sum('stock_quantity'))['stock_quantity__sum']
        return total if total is not None else 0

    @property
    def is_in_stock(self):
        return self.total_stock > 0


# 3. Product Variant (Dynamic Attributes + POS Fields)
class ProductVariant(models.Model):
    product = models.ForeignKey(Product, on_delete=models.CASCADE, related_name='variants')

    weight_or_size = models.CharField(max_length=50, blank=True, null=True, help_text="e.g. 100g, 200g, 1Ltr (Grocery ke liye)")
    color = models.CharField(max_length=50, blank=True, null=True, help_text="e.g. Red, Black, Green (Crockery ke liye)")

    market_price = models.DecimalField(default=0, max_digits=10, decimal_places=2, help_text="MRP")
    selling_price = models.DecimalField(default=0, max_digits=10, decimal_places=2, help_text="Normal Bechne ka Rate")
    a_level_price = models.DecimalField(
        default=0,
        max_digits=10,
        decimal_places=2,
        help_text="A-Level regular/trust customer rate (0 hone par normal rate lagega)"
    )
    cost_price = models.DecimalField(default=0, max_digits=10, decimal_places=2, help_text="Khareed Rate")

    barcode = models.CharField(max_length=100, blank=True, null=True, db_index=True, help_text="Barcode number (Gun/Camera)")
    quick_code = models.CharField(
        max_length=20,
        blank=True,
        null=True,
        db_index=True,
        help_text="Shortcut number jaise 1, 2, 3 (bina barcode wale item ke liye)"
    )
    low_stock_alert = models.IntegerField(
        default=10,
        help_text="Itna ya isse kam stock bachne par alert aayega (jaise 10 ya 20)"
    )
    show_on_online = models.BooleanField(default=True, help_text="YP-Mart/App par dikhana hai ya nahi")

    stock_quantity = models.IntegerField(default=0, help_text="Stock me kitna hai")
    total_sold = models.IntegerField(default=0, help_text="Kitne bike")
    is_active = models.BooleanField(default=True)
    image = models.ImageField(upload_to='uploads/variants/', blank=True, null=True)

    def get_effective_a_level_price(self):
        if self.a_level_price and self.a_level_price > 0:
            return self.a_level_price
        return self.selling_price

    def get_discount_percentage(self):
        if self.market_price > self.selling_price:
            discount = ((self.market_price - self.selling_price) / self.market_price) * 100
            return round(discount)
        return 0

    def __str__(self):
        attribute = self.color if self.color else self.weight_or_size
        return f"{self.product.name} - {attribute} (₹{self.selling_price})"


# --- (Cart System) ---
class Cart(models.Model):
    cart_id = models.CharField(max_length=250, blank=True)
    date_added = models.DateField(auto_now_add=True)
    latitude = models.FloatField(null=True, blank=True)
    longitude = models.FloatField(null=True, blank=True)

    def __str__(self):
        return self.cart_id


class CartItem(models.Model):
    product = models.ForeignKey(Product, on_delete=models.CASCADE)
    variant = models.ForeignKey(ProductVariant, on_delete=models.CASCADE, null=True, blank=True, related_name='cart_items')
    cart = models.ForeignKey(Cart, on_delete=models.CASCADE)
    quantity = models.IntegerField()
    is_active = models.BooleanField(default=True)

    def __str__(self):
        if self.variant:
            attribute = self.variant.color if self.variant.color else self.variant.weight_or_size
            return f"{self.product.name} ({attribute})"
        return self.product.name

    @property
    def total(self):
        if self.variant:
            return self.variant.selling_price * self.quantity
        return self.product.selling_price * self.quantity


# --- Order System ---
class Order(models.Model):
    user = models.ForeignKey(User, on_delete=models.SET_NULL, null=True, blank=True)
    customer_name = models.CharField(max_length=50)
    customer_phone = models.CharField(max_length=15)
    area = models.CharField(max_length=100, choices=KATNI_AREAS, default='madhavnagar', help_text="Area Select Karein")
    address_details = models.TextField(blank=True, help_text="House No, Gali No, Landmark")
    date = models.DateField(default=datetime.datetime.today)
    latitude = models.FloatField(null=True, blank=True, help_text="Customer Latitude")
    longitude = models.FloatField(null=True, blank=True, help_text="Customer Longitude")
    total_amount = models.DecimalField(default=0, max_digits=10, decimal_places=2)
    status = models.BooleanField(default=False, help_text="Delivery Status")
    is_paid = models.BooleanField(default=False, help_text="Payment Status")
    is_cancelled = models.BooleanField(default=False)

    DELIVERY_CHOICES = [
        ('Delivery', 'Home Delivery'),
        ('Pickup', 'Self Pickup (Dukaan se lenge)'),
    ]
    delivery_mode = models.CharField(max_length=20, choices=DELIVERY_CHOICES, default='Delivery')

    def __str__(self):
        return f"Order: {self.id} - {self.customer_name}"


class OrderItem(models.Model):
    order = models.ForeignKey(Order, on_delete=models.CASCADE)
    product = models.ForeignKey(Product, on_delete=models.CASCADE)
    variant = models.ForeignKey(ProductVariant, on_delete=models.SET_NULL, null=True, blank=True, related_name='order_items')
    quantity = models.IntegerField(default=1)
    price = models.DecimalField(max_digits=10, decimal_places=2)

    def __str__(self):
        if self.variant:
            attribute = self.variant.color if self.variant.color else self.variant.weight_or_size
            return f"{self.quantity} x {self.product.name} ({attribute})"
        return f"{self.quantity} x {self.product.name}"

    def get_cost(self):
        return self.price * self.quantity


# 5. Banner (Offer Slider)
class Banner(models.Model):
    title = models.CharField(max_length=100, blank=True)
    image = models.ImageField(upload_to='uploads/banners/')
    is_active = models.BooleanField(default=True)

    def __str__(self):
        return self.title


# 6. Notification System
class Notification(models.Model):
    title = models.CharField(max_length=100)
    message = models.TextField()
    date = models.DateTimeField(auto_now_add=True)
    for_admin = models.BooleanField(default=False)
    for_user_phone = models.CharField(max_length=15, null=True, blank=True)
    link = models.CharField(max_length=200, blank=True, null=True)
    is_read = models.BooleanField(default=False)

    def __str__(self):
        return self.title


class TelegramSubscriber(models.Model):
    name = models.CharField(max_length=100, help_text="Jaise: Admin Vivek, Delivery Boy Ramesh")
    chat_id = models.CharField(max_length=50, unique=True, help_text="Telegram Chat ID")
    is_active = models.BooleanField(default=True, help_text="Check remove karne par message jana band ho jayega")

    def __str__(self):
        return f"{self.name} ({self.chat_id})"


# --- POS & Counter Billing Models (Owner/Staff + Counter Bills) ---
class ShopRole(models.Model):
    ROLE_CHOICES = (
        ('owner', 'मालिक (स्टॉक, रिपोर्ट और बिलिंग)'),
        ('staff', 'स्टाफ (केवल बिलिंग)'),
    )
    user = models.OneToOneField(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name='shop_role'
    )
    role = models.CharField(max_length=10, choices=ROLE_CHOICES, default='staff')

    def __str__(self):
        return f"{self.user.username} - {self.get_role_display()}"


class POSBill(models.Model):
    PRICE_TIER_CHOICES = (
        ('normal', 'सामान्य (Normal)'),
        ('a_level', 'A-Level ग्राहक'),
    )
    PAYMENT_CHOICES = (
        ('cash', 'नकद (Cash)'),
        ('online', 'ऑनलाइन / UPI'),
    )
    customer_phone = models.CharField(max_length=20, blank=True, default='', db_index=True)
    payment_mode = models.CharField(
    max_length=20,
    choices=[
        ('cash', 'नकद (Cash)'),
        ('online', 'ऑनलाइन / UPI'),
        ('credit', 'पूरी उधारी (Credit)'),
        ('split', 'आधा नकद + आधी उधारी'),
    ],
    default='cash',
)
    paid_amount = models.DecimalField(max_digits=12, decimal_places=2, default=Decimal('0.00'))
    credit_amount = models.DecimalField(max_digits=12, decimal_places=2, default=Decimal('0.00'))

    bill_number = models.CharField(max_length=30, unique=True)
    customer_name = models.CharField(max_length=120, blank=True, default='सामान्य ग्राहक')
    price_tier = models.CharField(max_length=10, choices=PRICE_TIER_CHOICES, default='normal')
    payment_mode = models.CharField(max_length=10, choices=PAYMENT_CHOICES, default='cash')
    total_amount = models.DecimalField(max_digits=10, decimal_places=2, default=Decimal('0.00'))
    total_profit = models.DecimalField(max_digits=10, decimal_places=2, default=Decimal('0.00'))
    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='pos_bills'
    )
    created_at = models.DateTimeField(auto_now_add=True)

    def __str__(self):
        return f"POS Bill #{self.bill_number} - ₹{self.total_amount}"


class POSBillItem(models.Model):
    bill = models.ForeignKey(POSBill, on_delete=models.CASCADE, related_name='items')
    product = models.ForeignKey(Product, on_delete=models.SET_NULL, null=True, blank=True)
    variant = models.ForeignKey(ProductVariant, on_delete=models.SET_NULL, null=True, blank=True)
    item_name = models.CharField(max_length=180)
    quantity = models.DecimalField(max_digits=10, decimal_places=3, default=Decimal('1.000'))
    rate = models.DecimalField(max_digits=10, decimal_places=2, default=Decimal('0.00'))
    cost_rate = models.DecimalField(max_digits=10, decimal_places=2, default=Decimal('0.00'))
    line_total = models.DecimalField(max_digits=10, decimal_places=2, default=Decimal('0.00'))
    is_extra = models.BooleanField(default=False)

    def __str__(self):
        return f"{self.item_name} x {self.quantity}"[cite: 1]

class CustomerAccount(models.Model):
    name = models.CharField(max_length=150)
    phone = models.CharField(max_length=20, unique=True, db_index=True)
    total_credit_balance = models.DecimalField(max_digits=12, decimal_places=2, default=Decimal('0.00'))
    next_reminder_date = models.DateField(null=True, blank=True, db_index=True)
    reminder_note = models.CharField(max_length=255, blank=True, default='')
    updated_at = models.DateTimeField(auto_now=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['-total_credit_balance', 'name']

    def __str__(self):
        return f"{self.name} ({self.phone}) - ₹{self.total_credit_balance}"


class CreditLedger(models.Model):
    ENTRY_CHOICES = [
        ('credit', 'उधारी चढ़ी'),
        ('payment', 'जमा / भुगतान'),
    ]

    customer = models.ForeignKey(CustomerAccount, on_delete=models.CASCADE, related_name='ledger_entries')
    bill = models.ForeignKey('POSBill', on_delete=models.SET_NULL, null=True, blank=True, related_name='ledger_entries')
    entry_type = models.CharField(max_length=16, choices=ENTRY_CHOICES)
    amount = models.DecimalField(max_digits=12, decimal_places=2)
    balance_after = models.DecimalField(max_digits=12, decimal_places=2)
    due_date = models.DateField(null=True, blank=True)
    note = models.CharField(max_length=255, blank=True, default='')
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['-created_at', '-id']

    def __str__(self):
        return f"{self.customer.phone} | {self.entry_type} | ₹{self.amount}"