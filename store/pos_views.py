import json
from datetime import timedelta
from decimal import Decimal, InvalidOperation
from datetime import date, datetime
from django.contrib import messages
from django.contrib.auth import authenticate, login, logout
from django.contrib.auth.decorators import login_required
from django.contrib.auth.models import User
from django.db import transaction
from django.db.models import F, Q, Sum
from django.http import JsonResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.utils import timezone
from django.views.decorators.http import require_POST
from decimal import Decimal, InvalidOperation
from django.db import transaction
from django.db.models import Q, F
from django.shortcuts import render, redirect, get_object_or_404
from .models import (
    Category,
    CustomerAccount,
    CreditLedger,
    POSBill,
    POSBillItem,
    Product,
    ProductVariant,
    ShopRole,
)
import csv
from django.http import HttpResponse  
from datetime import datetime
from django.db.models import Case, IntegerField, Q, Value, When, F

def is_pos_owner(user):
    if not user.is_authenticated:
        return False
    if user.is_superuser:
        return True
    role_obj = getattr(user, 'shop_role', None)
    return bool(role_obj and role_obj.role == 'owner')


def pos_login_view(request):
    if request.user.is_authenticated:
        return redirect('pos_billing_view')

    if request.method == 'POST':
        username = request.POST.get('username', '').strip()
        password = request.POST.get('password', '').strip()
        user = authenticate(request, username=username, password=password)
        if user is not None:
            login(request, user)
            return redirect('pos_billing_view')
        messages.error(request, 'गलत यूज़र आईडी या पासवर्ड! दोबारा कोशिश करें।')

    return render(request, 'pos/login.html')


def pos_logout_view(request):
    logout(request)
    return redirect('pos_login_view')


def _get_variant_label(variant, product):
    attr = variant.color or variant.weight_or_size
    if attr:
        return f"{product.name} ({attr})"
    return product.name


@login_required(login_url='pos_login_view')
def pos_billing_view(request):
    catalog_list = []
    low_stock_alerts = []

    variants = ProductVariant.objects.select_related('product', 'product__category').filter(
        is_active=True,
        product__is_active=True
    ).order_by('product__name', 'id')

    variants_by_product = {}
    for v in variants:
        variants_by_product.setdefault(v.product_id, []).append(v)
        normal_rate = float(v.selling_price)
        a_level_rate = float(v.get_effective_a_level_price())
        cost_rate = float(v.cost_price or v.product.cost_price or 0)

        catalog_list.append({
            'key': f"v_{v.id}",
            'product_id': v.product.id,
            'variant_id': v.id,
            'name': _get_variant_label(v, v.product),
            'barcode': v.barcode or '',
            'quick_code': v.quick_code or '',
            'normal_price': normal_rate,
            'a_level_price': a_level_rate,
            'cost_price': cost_rate,
            'stock_qty': float(v.stock_quantity),
            'unit': v.product.unit,
            'show_on_online': v.show_on_online and v.product.show_on_online,
        })

        if v.stock_quantity <= v.low_stock_alert:
            low_stock_alerts.append({
                'name': _get_variant_label(v, v.product),
                'stock_qty': v.stock_quantity,
                'alert_limit': v.low_stock_alert,
                'unit': v.product.unit,
            })

    products = Product.objects.filter(is_active=True).order_by('name')
    for p in products:
        if p.id not in variants_by_product:
            normal_rate = float(p.selling_price)
            a_level_rate = float(p.selling_price)
            catalog_list.append({
                'key': f"p_{p.id}",
                'product_id': p.id,
                'variant_id': None,
                'name': p.name,
                'barcode': '',
                'quick_code': '',
                'normal_price': normal_rate,
                'a_level_price': a_level_rate,
                'cost_price': float(p.cost_price or 0),
                'stock_qty': float(p.stock_quantity),
                'unit': p.unit,
                'show_on_online': p.show_on_online,
            })
            if p.stock_quantity <= 10:
                low_stock_alerts.append({
                    'name': p.name,
                    'stock_qty': p.stock_quantity,
                    'alert_limit': 10,
                    'unit': p.unit,
                })

    context = {
        'is_owner': is_pos_owner(request.user),
        'catalog_json': json.dumps(catalog_list),
        'low_stock_alerts': low_stock_alerts,
    }
    return render(request, 'pos/billing.html', context)


@login_required(login_url='pos_login_view')
@require_POST
def pos_complete_bill_api(request):
    try:
        payload = json.loads(request.body)
    except json.JSONDecodeError:
        return JsonResponse({'status': 'error', 'message': 'अमान्य डेटा!'}, status=400)

    cart_items = payload.get('items', [])
    customer_name = (payload.get('customer_name') or '').strip() or 'सामान्य ग्राहक'
    raw_phone = (payload.get('customer_phone') or '').strip()
    phone_digits = ''.join(ch for ch in raw_phone if ch.isdigit())
    customer_phone = phone_digits[-10:] if len(phone_digits) >= 10 else phone_digits

    price_tier = payload.get('price_tier', 'normal')
    if price_tier not in ('normal', 'a_level'):
        price_tier = 'normal'

    payment_mode = payload.get('payment_mode', 'cash')
    if payment_mode not in ('cash', 'online', 'credit', 'split'):
        payment_mode = 'cash'

    if not cart_items:
        return JsonResponse({'status': 'error', 'message': 'बिल खाली है! पहले आइटम जोड़ें।'}, status=400)

    try:
        with transaction.atomic():
            now = timezone.localtime()
            bill_no = f"POS{now.strftime('%y%m%d%H%M%S')}"
            bill = POSBill.objects.create(
                bill_number=bill_no,
                customer_name=customer_name,
                customer_phone=customer_phone,
                price_tier=price_tier,
                payment_mode=payment_mode,
                created_by=request.user,
            )

            total_amount = Decimal('0.00')
            total_profit = Decimal('0.00')
            triggered_alerts = []

            for row in cart_items:
                is_extra = bool(row.get('is_extra', False))
                product_id = row.get('product_id')
                variant_id = row.get('variant_id')
                qty = Decimal(str(row.get('qty', '0')))
                rate = Decimal(str(row.get('rate', '0')))
                line_total = Decimal(str(row.get('line_total', '0'))).quantize(Decimal('0.01'))
                item_name = (row.get('name') or 'अतिरिक्त आइटम').strip()

                if qty <= 0 or line_total < 0:
                    continue

                product_obj = None
                variant_obj = None
                cost_rate = Decimal('0.00')
                int_qty = max(1, int(round(float(qty)))) if qty > 0 else 0

                if not is_extra and variant_id:
                    variant_obj = (
                        ProductVariant.objects.select_for_update()
                        .select_related('product')
                        .filter(id=variant_id)
                        .first()
                    )
                    if variant_obj:
                        product_obj = variant_obj.product
                        if Decimal(str(variant_obj.stock_quantity)) <= 0 or Decimal(str(variant_obj.stock_quantity)) < qty:
                            raise ValueError(
                                f'"{_get_variant_label(variant_obj, product_obj)}" का स्टॉक पर्याप्त नहीं है (उपलब्ध: {variant_obj.stock_quantity})!'
                            )
                        cost_rate = Decimal(str(variant_obj.cost_price or product_obj.cost_price or 0))
                        variant_obj.stock_quantity = max(0, variant_obj.stock_quantity - int_qty)
                        variant_obj.total_sold = (variant_obj.total_sold or 0) + int_qty
                        variant_obj.save(update_fields=['stock_quantity', 'total_sold'])

                        product_obj.refresh_from_db(fields=['stock_quantity'])
                        product_obj.total_sold = (product_obj.total_sold or 0) + int_qty
                        product_obj.save(update_fields=['total_sold'])

                        if variant_obj.stock_quantity <= variant_obj.low_stock_alert:
                            triggered_alerts.append(
                                f"{_get_variant_label(variant_obj, product_obj)} — केवल {variant_obj.stock_quantity} बचा है (अलर्ट सीमा: {variant_obj.low_stock_alert})"
                            )

                elif not is_extra and product_id:
                    product_obj = Product.objects.select_for_update().filter(id=product_id).first()
                    if product_obj:
                        if Decimal(str(product_obj.stock_quantity)) <= 0 or Decimal(str(product_obj.stock_quantity)) < qty:
                            raise ValueError(
                                f'"{product_obj.name}" का स्टॉक पर्याप्त नहीं है (उपलब्ध: {product_obj.stock_quantity})!'
                            )
                        cost_rate = Decimal(str(product_obj.cost_price or 0))
                        product_obj.stock_quantity = max(0, product_obj.stock_quantity - int_qty)
                        product_obj.total_sold = (product_obj.total_sold or 0) + int_qty
                        product_obj.save(update_fields=['stock_quantity', 'total_sold'])

                item_cost_total = (cost_rate * qty).quantize(Decimal('0.01'))
                item_profit = line_total - item_cost_total

                POSBillItem.objects.create(
                    bill=bill,
                    product=product_obj,
                    variant=variant_obj,
                    item_name=item_name,
                    quantity=qty,
                    rate=rate,
                    cost_rate=cost_rate,
                    line_total=line_total,
                    is_extra=is_extra,
                )

                total_amount += line_total
                total_profit += item_profit

            total_amount = total_amount.quantize(Decimal('0.01'))
            total_profit = total_profit.quantize(Decimal('0.01'))

            if payment_mode in ('cash', 'online'):
                paid_amount = total_amount
                credit_amount = Decimal('0.00')
            elif payment_mode == 'credit':
                paid_amount = Decimal('0.00')
                credit_amount = total_amount
            else:
                paid_amount = Decimal(str(payload.get('paid_amount', '0'))).quantize(Decimal('0.01'))
                credit_amount = Decimal(str(payload.get('credit_amount', '0'))).quantize(Decimal('0.01'))
                if paid_amount < 0 or credit_amount < 0:
                    raise ValueError('भुगतान या उधारी की राशि negative नहीं हो सकती!')
                if (paid_amount + credit_amount) != total_amount:
                    raise ValueError(
                        f'नकद (₹{paid_amount}) + उधारी (₹{credit_amount}) कुल बिल (₹{total_amount}) के बराबर होना चाहिए!'
                    )

            if credit_amount > Decimal('0.00'):
                if not customer_phone:
                    raise ValueError('उधारी चढ़ाने के लिए ग्राहक का मोबाइल नंबर ज़रूरी है!')

                account, created = CustomerAccount.objects.select_for_update().get_or_create(
                    phone=customer_phone,
                    defaults={
                        'name': customer_name,
                        'total_credit_balance': Decimal('0.00'),
                    },
                )
                if not created and customer_name != 'सामान्य ग्राहक' and account.name != customer_name:
                    account.name = customer_name

                account.total_credit_balance = (account.total_credit_balance + credit_amount).quantize(Decimal('0.01'))
                account.save(update_fields=['name', 'total_credit_balance', 'updated_at'])

                CreditLedger.objects.create(
                    customer=account,
                    bill=bill,
                    entry_type='credit',
                    amount=credit_amount,
                    balance_after=account.total_credit_balance,
                    note=f'बिल {bill_no} से उधारी',
                )

            bill.total_amount = total_amount
            bill.total_profit = total_profit
            bill.paid_amount = paid_amount
            bill.credit_amount = credit_amount
            bill.save(update_fields=['total_amount', 'total_profit', 'paid_amount', 'credit_amount'])

        return JsonResponse({
            'status': 'success',
            'bill_id': bill.id,
            'bill_number': bill.bill_number,
            'total_amount': float(bill.total_amount),
            'paid_amount': float(bill.paid_amount),
            'credit_amount': float(bill.credit_amount),
            'low_stock_alerts': triggered_alerts,
        })
    except (InvalidOperation, ValueError) as exc:
        return JsonResponse({'status': 'error', 'message': str(exc)}, status=400)
    

@login_required(login_url='pos_login_view')
def pos_stock_view(request):
    if not is_pos_owner(request.user):
        messages.error(
            request,
            'स्टॉक केवल मालिक (Owner) ही देख या बदल सकते हैं!'
        )
        return redirect('pos_billing_view')

    categories = Category.objects.all().order_by('name')

    if request.method == 'POST':
        action = request.POST.get('action', 'add_item')

        # ==========================================
        # ADD NEW ITEM
        # ==========================================
        if action == 'add_item':
            name = request.POST.get('name', '').strip()
            category_id = request.POST.get('category_id')
            variant_label = request.POST.get(
                'variant_label', ''
            ).strip() or 'Standard'

            barcode = request.POST.get('barcode', '').strip() or None
            quick_code = request.POST.get('quick_code', '').strip() or None
            show_on_online = request.POST.get('show_on_online') == 'on'
            uploaded_image = request.FILES.get('image')

            unit = request.POST.get('unit', 'pcs')
            if unit not in ('kg', 'ltr', 'pcs', 'pkt'):
                unit = 'pcs'

            try:
                cost_price = Decimal(request.POST.get('cost_price') or '0')
                selling_price = Decimal(request.POST.get('selling_price') or '0')
                a_level_price = Decimal(request.POST.get('a_level_price') or '0')
                stock_qty = int(float(request.POST.get('stock_qty') or '0'))
                low_alert = int(float(request.POST.get('low_stock_alert') or '10'))

                if min(cost_price, selling_price, a_level_price) < 0:
                    raise InvalidOperation

                if stock_qty < 0 or low_alert < 0:
                    raise ValueError

            except (InvalidOperation, ValueError, TypeError):
                messages.error(
                    request,
                    'रेट, स्टॉक और अलर्ट सीमा में सही संख्या डालें!'
                )
                return redirect('pos_stock_view')

            if not name:
                messages.error(request, 'प्रोडक्ट का नाम लिखना ज़रूरी है!')
                return redirect('pos_stock_view')

            category = Category.objects.filter(id=category_id).first() or categories.first()

            if not category:
                category = Category.objects.create(
                    name='सामान्य (General)'
                )

            with transaction.atomic():

                product_defaults = {
                    'name': name,
                    'category': category,
                    'unit': unit,
                    'cost_price': cost_price,
                    'selling_price': selling_price,
                    'stock_quantity': stock_qty,
                    'is_active': True,
                    'show_on_online': show_on_online,
                }

                if uploaded_image:
                    product_defaults['image'] = uploaded_image

                product, created = Product.objects.get_or_create(
                    name__iexact=name,
                    defaults=product_defaults,
                )

                if not created:
                    product.unit = unit
                    product.category = category
                    product.show_on_online = show_on_online
                    product.cost_price = cost_price
                    product.selling_price = selling_price
                    product.stock_quantity = stock_qty
                    product.is_active = True

                    update_fields = [
                        'unit',
                        'category',
                        'show_on_online',
                        'cost_price',
                        'selling_price',
                        'stock_quantity',
                        'is_active',
                    ]

                    if uploaded_image:
                        product.image = uploaded_image
                        update_fields.append('image')

                    product.save(update_fields=update_fields)

                existing_variant = ProductVariant.objects.filter(
                    product=product
                ).order_by('id').first()

                variant_data = {
                    'weight_or_size': variant_label,
                    'cost_price': cost_price,
                    'selling_price': selling_price,
                    'a_level_price': a_level_price,
                    'barcode': barcode,
                    'quick_code': quick_code,
                    'low_stock_alert': low_alert,
                    'show_on_online': show_on_online,
                    'stock_quantity': stock_qty,
                    'is_active': True,
                }

                if uploaded_image:
                    variant_data['image'] = uploaded_image

                if existing_variant:
                    for field, val in variant_data.items():
                        setattr(existing_variant, field, val)

                    existing_variant.save()
                    primary_variant = existing_variant

                else:
                    primary_variant = ProductVariant.objects.create(
                        product=product,
                        **variant_data
                    )

                # Extra / duplicate variants deactivate karein
                ProductVariant.objects.filter(
                    product=product
                ).exclude(
                    id=primary_variant.id
                ).update(is_active=False)

            messages.success(
                request,
                f'"{name}" ({variant_label}) स्टॉक में सेव हो गया!'
            )
            return redirect('pos_stock_view')

        # ==========================================
        # UPDATE VARIANT / STOCK
        # ==========================================
        elif action == 'update_variant':
            variant_id = request.POST.get('variant_id')
            new_name = (request.POST.get('product_name') or '').strip()

            variant = get_object_or_404(
                ProductVariant,
                id=variant_id,
                is_active=True
            )

            try:
                add_qty = int(float(request.POST.get('add_qty') or '0'))

                new_cost = Decimal(
                    request.POST.get('cost_price') or variant.cost_price
                )

                new_sell = Decimal(
                    request.POST.get('selling_price') or variant.selling_price
                )

                new_a_level = Decimal(
                    request.POST.get('a_level_price') or variant.a_level_price
                )

                new_alert = int(float(
                    request.POST.get('low_stock_alert') or variant.low_stock_alert
                ))

                new_quick_code = request.POST.get(
                    'quick_code', ''
                ).strip() or None

                new_barcode = request.POST.get(
                    'barcode', ''
                ).strip() or None

                online_flag = request.POST.get('show_on_online') == 'on'

                if min(new_cost, new_sell, new_a_level) < 0:
                    raise InvalidOperation

                if new_alert < 0:
                    raise ValueError

                with transaction.atomic():
                    updated_stock = max(
                        0,
                        variant.stock_quantity + add_qty
                    )

                    variant.stock_quantity = updated_stock
                    variant.cost_price = new_cost
                    variant.selling_price = new_sell
                    variant.a_level_price = new_a_level
                    variant.low_stock_alert = new_alert
                    variant.quick_code = new_quick_code
                    variant.barcode = new_barcode
                    variant.show_on_online = online_flag
                    variant.is_active = True

                    variant.save()

                product = variant.product
                product.stock_quantity = updated_stock
                product.cost_price = new_cost
                product.selling_price = new_sell
                product.show_on_online = online_flag
                product.is_active = True
                
                product_update_fields = [
                    'stock_quantity',
                    'cost_price',
                    'selling_price',
                    'show_on_online',
                    'is_active',
                ]
                if new_name:
                    product.name = new_name
                    product_update_fields.append('name')

                product.save(update_fields=product_update_fields)
                
                messages.success(
                    request,
                    f'"{_get_variant_label(variant, variant.product)}" अपडेट हो गया!'
                )

            except (InvalidOperation, ValueError, TypeError):
                messages.error(request, 'सही संख्या डालें!')

            return redirect('pos_stock_view')

        # ==========================================
        # DELETE VARIANT (SOFT DELETE)
        # ==========================================
        elif action == 'delete_variant':
            variant_id = request.POST.get('variant_id')

            variant = get_object_or_404(
                ProductVariant,
                id=variant_id,
                is_active=True
            )

            product = variant.product
            label = _get_variant_label(variant, product)

            with transaction.atomic():
                variant.is_active = False
                variant.save(update_fields=['is_active'])

                remaining_active = ProductVariant.objects.filter(
                    product=product,
                    is_active=True
                ).exists()

                if not remaining_active:
                    product.is_active = False
                    product.save(update_fields=['is_active'])

            messages.success(
                request,
                f'"{label}" स्टॉक सूची से हटा दिया गया!'
            )

            return redirect('pos_stock_view')

        # ==========================================
        # CREATE STAFF
        # ==========================================
        elif action == 'create_staff':
            staff_username = request.POST.get(
                'staff_username', ''
            ).strip()

            staff_password = request.POST.get(
                'staff_password', ''
            ).strip()

            if not staff_username or not staff_password:
                messages.error(
                    request,
                    'स्टाफ की यूज़र आईडी और पासवर्ड दोनों डालें!'
                )

            elif User.objects.filter(
                username=staff_username
            ).exists():
                messages.error(
                    request,
                    'यह यूज़र आईडी पहले से बनी है!'
                )

            else:
                u = User.objects.create_user(
                    username=staff_username,
                    password=staff_password
                )

                ShopRole.objects.create(
                    user=u,
                    role='staff'
                )

                messages.success(
                    request,
                    f'स्टाफ आईडी "{staff_username}" बन गई (केवल बिलिंग अनुमति)!'
                )

            return redirect('pos_stock_view')

    # ==========================================
    # GET REQUEST / STOCK LIST
    # ==========================================

    q = request.GET.get('q', '').strip()

    variants = ProductVariant.objects.select_related(
        'product',
        'product__category'
    ).filter(
        is_active=True,
        product__is_active=True
    ).order_by(
        'product__name',
        'id'
    )

    if q:
        variants = variants.filter(
            Q(quick_code__icontains=q) |
            Q(product__name__icontains=q) |
            Q(barcode__icontains=q) |
            Q(weight_or_size__icontains=q)
        ).annotate(
            search_rank=Case(
                When(quick_code__iexact=q, then=Value(0)),
                When(quick_code__istartswith=q, then=Value(1)),
                When(barcode__iexact=q, then=Value(2)),
                When(product__name__istartswith=q, then=Value(3)),
                default=Value(4),
                output_field=IntegerField(),
            )
        ).order_by('search_rank', 'quick_code', 'product__name', 'id')
    else:
        variants = variants.order_by('product__name', 'id')

    # Low stock products
    low_stock_variants = ProductVariant.objects.select_related(
        'product'
    ).filter(
        is_active=True,
        product__is_active=True,
        stock_quantity__lte=F('low_stock_alert')
    ).order_by('stock_quantity')

    # Quick code products
    quick_code_items = ProductVariant.objects.select_related(
        'product'
    ).filter(
        is_active=True,
        product__is_active=True
    ).exclude(
        Q(quick_code__isnull=True) |
        Q(quick_code='')
    ).order_by('quick_code')

    # Staff users
    staff_users = User.objects.filter(
        shop_role__role='staff'
    )

    context = {
        'is_owner': True,
        'categories': categories,
        'variants': variants,
        'q': q,
        'low_stock_variants': low_stock_variants,
        'quick_code_items': quick_code_items,
        'staff_users': staff_users,
    }

    return render(
        request,
        'pos/stock.html',
        context
    )


from datetime import datetime


from datetime import datetime
from django.db.models import F


def _parse_optional_date(raw_val):
    raw_val = (raw_val or '').strip()
    if not raw_val:
        return None
    try:
        return datetime.strptime(raw_val, '%Y-%m-%d').date()
    except ValueError:
        return None


@login_required(login_url='pos_login_view')
def pos_reports_view(request):
    if not is_pos_owner(request.user):
        messages.error(request, 'रिपोर्ट केवल मालिक (Owner) ही देख सकते हैं!')
        return redirect('pos_billing_view')

    def _normalize_phone(raw_phone):
        digits = ''.join(ch for ch in (raw_phone or '') if ch.isdigit())
        return digits[-10:] if len(digits) >= 10 else digits

    if request.method == 'POST':
        action = request.POST.get('action')

        if action == 'settle_credit':
            account_id = request.POST.get('account_id')
            note = (request.POST.get('note') or '').strip() or 'नकद/UPI जमा'
            next_reminder_date = _parse_optional_date(request.POST.get('next_reminder_date'))
            next_reminder_note = (request.POST.get('reminder_note') or '').strip()[:255]
            reprompt_id = None
            try:
                pay_amount = Decimal(str(request.POST.get('amount') or '0')).quantize(Decimal('0.01'))
                if pay_amount <= Decimal('0.00'):
                    raise ValueError('जमा राशि 0 से अधिक होनी चाहिए!')

                with transaction.atomic():
                    account = get_object_or_404(CustomerAccount.objects.select_for_update(), id=account_id)
                    if pay_amount > account.total_credit_balance:
                        raise ValueError(
                            f'जमा राशि (₹{pay_amount}) बकाया उधारी (₹{account.total_credit_balance}) से अधिक नहीं हो सकती!'
                        )

                    account.total_credit_balance = (account.total_credit_balance - pay_amount).quantize(Decimal('0.01'))
                    update_fields = ['total_credit_balance', 'updated_at']

                    if account.total_credit_balance == Decimal('0.00'):
                        account.next_reminder_date = None
                        account.reminder_note = ''
                        update_fields.extend(['next_reminder_date', 'reminder_note'])
                    elif next_reminder_date is not None:
                        account.next_reminder_date = next_reminder_date
                        if next_reminder_note:
                            account.reminder_note = next_reminder_note
                        update_fields.extend(['next_reminder_date', 'reminder_note'])
                    else:
                        reprompt_id = account.id

                    account.save(update_fields=update_fields)

                    CreditLedger.objects.create(
                        customer=account,
                        bill=None,
                        entry_type='payment',
                        amount=pay_amount,
                        balance_after=account.total_credit_balance,
                        note=note,
                    )

                messages.success(
                    request,
                    f'{account.name} ({account.phone}) से ₹{pay_amount} जमा हो गया! नया बकाया: ₹{account.total_credit_balance}'
                )
            except (InvalidOperation, ValueError) as exc:
                messages.error(request, str(exc))

            if reprompt_id:
                return redirect(f'/pos/reports/?section=khata&reprompt_account={reprompt_id}')
            return redirect('/pos/reports/?section=khata')

        if action == 'set_khata_reminder':
            account_id = request.POST.get('account_id')
            reminder_date = _parse_optional_date(request.POST.get('next_reminder_date'))
            reminder_note = (request.POST.get('reminder_note') or '').strip()[:255]
            with transaction.atomic():
                account = get_object_or_404(CustomerAccount.objects.select_for_update(), id=account_id)
                account.next_reminder_date = reminder_date
                account.reminder_note = reminder_note
                account.save(update_fields=['next_reminder_date', 'reminder_note', 'updated_at'])
            messages.success(
                request,
                f'{account.name} की रिमाइंडर तारीख अपडेट हो गई!' if reminder_date else f'{account.name} का रिमाइंडर हटा दिया गया।'
            )
            return redirect('/pos/reports/?section=khata')

        if action == 'add_khata_account':
            name = (request.POST.get('name') or '').strip()
            phone = _normalize_phone(request.POST.get('phone'))
            opening_raw = (request.POST.get('opening_balance') or '0').strip()
            note = (request.POST.get('note') or '').strip() or 'शुरुआती उधारी खाता'
            promise_date = _parse_optional_date(request.POST.get('promise_date'))
            try:
                if not name:
                    raise ValueError('ग्राहक का नाम ज़रूरी है!')
                if len(phone) < 10:
                    raise ValueError('सही 10 अंकों का मोबाइल नंबर डालें!')
                opening = Decimal(opening_raw or '0').quantize(Decimal('0.01'))
                if opening < Decimal('0.00'):
                    raise ValueError('शुरुआती बकाया माइनस में नहीं हो सकता!')

                with transaction.atomic():
                    account, created = CustomerAccount.objects.select_for_update().get_or_create(
                        phone=phone,
                        defaults={
                            'name': name,
                            'total_credit_balance': opening,
                            'next_reminder_date': promise_date if opening > Decimal('0.00') else None,
                        },
                    )
                    if not created:
                        account.name = name
                        update_fields = ['name', 'updated_at']
                        if opening > Decimal('0.00'):
                            account.total_credit_balance = (account.total_credit_balance + opening).quantize(Decimal('0.01'))
                            update_fields.append('total_credit_balance')
                            if promise_date is not None:
                                account.next_reminder_date = promise_date
                                update_fields.append('next_reminder_date')
                            account.save(update_fields=update_fields)
                            CreditLedger.objects.create(
                                customer=account,
                                bill=None,
                                entry_type='credit',
                                amount=opening,
                                balance_after=account.total_credit_balance,
                                due_date=promise_date,
                                note=note,
                            )
                        else:
                            account.save(update_fields=update_fields)
                    elif opening > Decimal('0.00'):
                        CreditLedger.objects.create(
                            customer=account,
                            bill=None,
                            entry_type='credit',
                            amount=opening,
                            balance_after=account.total_credit_balance,
                            due_date=promise_date,
                            note=note,
                        )

                messages.success(request, f'{account.name} ({account.phone}) का खाता सेव हो गया!')
            except (InvalidOperation, ValueError) as exc:
                messages.error(request, str(exc))

            return redirect('/pos/reports/?section=khata')

        if action == 'add_khata_credit':
            account_id = request.POST.get('account_id')
            note = (request.POST.get('note') or '').strip() or 'मैन्युअल उधारी जोड़ी गई'
            promise_date = _parse_optional_date(request.POST.get('promise_date'))
            try:
                add_amount = Decimal(str(request.POST.get('amount') or '0')).quantize(Decimal('0.01'))
                if add_amount <= Decimal('0.00'):
                    raise ValueError('उधारी राशि 0 से अधिक होनी चाहिए!')

                with transaction.atomic():
                    account = get_object_or_404(CustomerAccount.objects.select_for_update(), id=account_id)
                    account.total_credit_balance = (account.total_credit_balance + add_amount).quantize(Decimal('0.01'))
                    update_fields = ['total_credit_balance', 'updated_at']
                    if promise_date is not None:
                        account.next_reminder_date = promise_date
                        update_fields.append('next_reminder_date')
                    account.save(update_fields=update_fields)

                    CreditLedger.objects.create(
                        customer=account,
                        bill=None,
                        entry_type='credit',
                        amount=add_amount,
                        balance_after=account.total_credit_balance,
                        due_date=promise_date,
                        note=note,
                    )

                messages.success(
                    request,
                    f'{account.name} के खाते में ₹{add_amount} उधारी जुड़ गई! नया बकाया: ₹{account.total_credit_balance}'
                )
            except (InvalidOperation, ValueError) as exc:
                messages.error(request, str(exc))

            return redirect('/pos/reports/?section=khata')

        if action == 'edit_khata_account':
            account_id = request.POST.get('account_id')
            name = (request.POST.get('name') or '').strip()
            phone = _normalize_phone(request.POST.get('phone'))
            note = (request.POST.get('note') or '').strip() or 'बकाया एडिट किया गया'
            try:
                if not name:
                    raise ValueError('ग्राहक का नाम ज़रूरी है!')
                if len(phone) < 10:
                    raise ValueError('सही 10 अंकों का मोबाइल नंबर डालें!')
                new_balance = Decimal(str(request.POST.get('balance') or '0')).quantize(Decimal('0.01'))
                if new_balance < Decimal('0.00'):
                    raise ValueError('बकाया राशि माइनस में नहीं हो सकती!')

                with transaction.atomic():
                    account = get_object_or_404(CustomerAccount.objects.select_for_update(), id=account_id)
                    old_balance = account.total_credit_balance
                    conflict = CustomerAccount.objects.filter(phone=phone).exclude(id=account.id).exists()
                    if conflict:
                        raise ValueError(f'मोबाइल नंबर {phone} पहले से दूसरे खाते में दर्ज है!')

                    account.name = name
                    account.phone = phone
                    account.total_credit_balance = new_balance
                    update_fields = ['name', 'phone', 'total_credit_balance', 'updated_at']
                    if new_balance == Decimal('0.00'):
                        account.next_reminder_date = None
                        account.reminder_note = ''
                        update_fields.extend(['next_reminder_date', 'reminder_note'])
                    account.save(update_fields=update_fields)

                    diff = (new_balance - old_balance).quantize(Decimal('0.01'))
                    if diff != Decimal('0.00'):
                        CreditLedger.objects.create(
                            customer=account,
                            bill=None,
                            entry_type='credit' if diff > 0 else 'payment',
                            amount=abs(diff),
                            balance_after=new_balance,
                            note=f'{note} (₹{old_balance} → ₹{new_balance})',
                        )

                messages.success(request, f'{account.name} का खाता अपडेट हो गया!')
            except (InvalidOperation, ValueError) as exc:
                messages.error(request, str(exc))

            return redirect('/pos/reports/?section=khata')

        if action == 'delete_khata_account':
            account_id = request.POST.get('account_id')
            with transaction.atomic():
                account = get_object_or_404(CustomerAccount.objects.select_for_update(), id=account_id)
                label = f'{account.name} ({account.phone})'
                account.delete()
            messages.success(request, f'{label} का खाता डिलीट कर दिया गया।')
            return redirect('/pos/reports/?section=khata')

        if action == 'import_khata_csv':
            upload = request.FILES.get('khata_file')
            if not upload:
                messages.error(request, 'कृपया CSV या Excel (.xlsx) फ़ाइल चुनें!')
                return redirect('/pos/reports/?section=khata')

            rows = []
            filename = (upload.name or '').lower()
            try:
                if filename.endswith('.xlsx'):
                    import openpyxl
                    wb = openpyxl.load_workbook(upload, data_only=True)
                    ws = wb.active
                    for r in ws.iter_rows(values_only=True):
                        if r and any(cell is not None and str(cell).strip() != '' for cell in r):
                            rows.append([str(c).strip() if c is not None else '' for c in r])
                else:
                    content = upload.read().decode('utf-8-sig', errors='ignore')
                    reader = csv.reader(io.StringIO(content))
                    for r in reader:
                        if r and any(cell.strip() for cell in r):
                            rows.append([cell.strip() for cell in r])

                if not rows:
                    raise ValueError('फ़ाइल खाली है!')

                first_lower = [c.lower() for c in rows[0]]
                if any(k in first_lower[0] for k in ['name', 'नाम', 'customer']):
                    rows = rows[1:]

                imported_count = 0
                with transaction.atomic():
                    for r in rows:
                        if len(r) < 2:
                            continue
                        name = r[0].strip()
                        phone = _normalize_phone(r[1])
                        bal_raw = r[2] if len(r) > 2 and r[2] != '' else '0'
                        note = r[3] if len(r) > 3 and r[3] != '' else 'Bulk Import'
                        if not name or len(phone) < 10:
                            continue

                        bal = Decimal(bal_raw).quantize(Decimal('0.01'))
                        if bal < Decimal('0.00'):
                            bal = Decimal('0.00')

                        account, created = CustomerAccount.objects.select_for_update().get_or_create(
                            phone=phone,
                            defaults={'name': name, 'total_credit_balance': bal},
                        )
                        if not created:
                            account.name = name
                            if bal > Decimal('0.00'):
                                account.total_credit_balance = (account.total_credit_balance + bal).quantize(Decimal('0.01'))
                                account.save(update_fields=['name', 'total_credit_balance', 'updated_at'])
                                CreditLedger.objects.create(
                                    customer=account,
                                    bill=None,
                                    entry_type='credit',
                                    amount=bal,
                                    balance_after=account.total_credit_balance,
                                    note=note,
                                )
                            else:
                                account.save(update_fields=['name', 'updated_at'])
                        elif bal > Decimal('0.00'):
                            CreditLedger.objects.create(
                                customer=account,
                                bill=None,
                                entry_type='credit',
                                amount=bal,
                                balance_after=account.total_credit_balance,
                                note=note,
                            )
                        imported_count += 1

                messages.success(request, f'{imported_count} ग्राहक खाते सफलतापूर्वक इम्पोर्ट हो गए!')
            except Exception as exc:
                messages.error(request, f'इम्पोर्ट में समस्या: {exc}')

            return redirect('/pos/reports/?section=khata')

    section = request.GET.get('section', 'report')
    stock_filter = request.GET.get('stock_filter', 'all')
    min_stock_raw = request.GET.get('min_stock', '').strip()
    max_stock_raw = request.GET.get('max_stock', '').strip()
    khata_query = (request.GET.get('khata_q') or '').strip()
    reprompt_account_raw = (request.GET.get('reprompt_account') or '').strip()

    bills, period, from_date_raw, to_date_raw, bill_q = _get_filtered_bills(request)

    agg = bills.aggregate(
        total_sale=Sum('total_amount'),
        total_profit=Sum('total_profit'),
    )
    total_sale = agg['total_sale'] or Decimal('0.00')
    total_profit = agg['total_profit'] or Decimal('0.00')

    base_variants = ProductVariant.objects.select_related('product').filter(
        is_active=True,
        product__is_active=True
    ).order_by('stock_quantity', 'product__name')

    # Alert list: sirf woh items jo apni alert सीमा (low_stock_alert) par ya usse kam hain
    stock_variants = base_variants.filter(stock_quantity__lte=F('low_stock_alert'))

    try:
        if min_stock_raw != '':
            stock_variants = stock_variants.filter(stock_quantity__gte=int(float(min_stock_raw)))
        if max_stock_raw != '':
            stock_variants = stock_variants.filter(stock_quantity__lte=int(float(max_stock_raw)))
        if min_stock_raw == '' and max_stock_raw == '':
            if stock_filter == '5':
                stock_variants = stock_variants.filter(stock_quantity__lte=5)
            elif stock_filter == '10':
                stock_variants = stock_variants.filter(stock_quantity__lte=10)
    except ValueError:
        messages.error(request, 'स्टॉक संख्या में सही अंक डालें!')

    # Stock valuation: poore active stock ki cost value
    stock_valuation_items = []
    total_stock_cost_value = Decimal('0.00')
    for sv in base_variants:
        unit_cost = Decimal(str(sv.cost_price or sv.product.cost_price or 0)).quantize(Decimal('0.01'))
        stock_qty = int(sv.stock_quantity or 0)
        line_cost_value = (Decimal(str(stock_qty)) * unit_cost).quantize(Decimal('0.01'))
        total_stock_cost_value += line_cost_value
        sv.unit_cost = unit_cost
        sv.line_cost_value = line_cost_value
        stock_valuation_items.append(sv)

    accounts_qs = CustomerAccount.objects.prefetch_related('ledger_entries').order_by('-total_credit_balance', 'name')
    if khata_query:
        digits = ''.join(ch for ch in khata_query if ch.isdigit())
        q_filter = Q(name__icontains=khata_query) | Q(phone__icontains=khata_query)
        if digits:
            q_filter = q_filter | Q(phone__endswith=digits[-10:])
        accounts_qs = accounts_qs.filter(q_filter)

    khata_accounts = list(accounts_qs)
    for acc in khata_accounts:
        credit_bills = (
            POSBill.objects.filter(customer_phone=acc.phone, credit_amount__gt=Decimal('0.00'))
            .order_by('-created_at')[:10]
        )
        paid_total = sum(
            (Decimal(str(e.amount or 0)) for e in acc.ledger_entries.all() if e.entry_type == 'payment'),
            Decimal('0.00'),
        ).quantize(Decimal('0.01'))
        credit_total = sum(
            (Decimal(str(e.amount or 0)) for e in acc.ledger_entries.all() if e.entry_type == 'credit'),
            Decimal('0.00'),
        ).quantize(Decimal('0.01'))

        remaining_paid_pool = paid_total
        summaries = []
        for b in reversed(list(credit_bills)):
            b_credit = Decimal(str(b.credit_amount or 0)).quantize(Decimal('0.01'))
            settled_for_bill = min(b_credit, remaining_paid_pool).quantize(Decimal('0.01'))
            remaining_paid_pool = max(Decimal('0.00'), remaining_paid_pool - settled_for_bill).quantize(Decimal('0.01'))
            due_for_bill = max(Decimal('0.00'), b_credit - settled_for_bill).quantize(Decimal('0.01'))
            summaries.append({
                'bill_number': b.bill_number,
                'credit': b_credit,
                'settled': settled_for_bill,
                'due': due_for_bill,
            })

        acc.bill_summaries = list(reversed(summaries))
        acc.total_credit_given = credit_total
        acc.total_payment_received = paid_total

    today = timezone.localdate()
    due_today_accounts = list(
        CustomerAccount.objects.filter(
            total_credit_balance__gt=Decimal('0.00'),
            next_reminder_date__isnull=False,
            next_reminder_date__lte=today,
        ).order_by('next_reminder_date', '-total_credit_balance')
    )

    total_khata_due = sum(
        (Decimal(str(a.total_credit_balance or 0)) for a in CustomerAccount.objects.all()),
        Decimal('0.00')
    ).quantize(Decimal('0.01'))

    reprompt_account_id = int(reprompt_account_raw) if reprompt_account_raw.isdigit() else None

    context = {
        'is_owner': True,
        'bills': bills[:50],
        'period': period,
        'from_date': from_date_raw,
        'to_date': to_date_raw,
        'bill_q': bill_q,
        'section': section,
        'total_sale': total_sale,
        'total_profit': total_profit,
        'stock_variants': stock_variants,
        'stock_valuation_items': stock_valuation_items,
        'total_stock_cost_value': total_stock_cost_value.quantize(Decimal('0.01')),
        'stock_filter': stock_filter,
        'min_stock': min_stock_raw,
        'max_stock': max_stock_raw,
        'khata_accounts': khata_accounts,
        'khata_query': khata_query,
        'total_khata_due': total_khata_due,
        'due_today_accounts': due_today_accounts,
        'reprompt_account_id': reprompt_account_id,
        'today_date': today,
    }
    return render(request, 'pos/reports.html', context)



@login_required(login_url='pos_login_view')
def pos_receipt_view(request, bill_id):
    bill = get_object_or_404(POSBill, id=bill_id)
    context = {
        'bill': bill,
        'items': bill.items.all(),
        'is_owner': is_pos_owner(request.user),
    }
    return render(request, 'pos/receipt.html', context)

@login_required(login_url='pos_login_view')
def pos_customer_credit_api(request):
    raw_q = (request.GET.get('q') or request.GET.get('phone') or '').strip()
    digits = ''.join(ch for ch in raw_q if ch.isdigit())

    if len(raw_q) < 2 and len(digits) < 3:
        return JsonResponse({'status': 'ok', 'balance': 0, 'name': '', 'open_bills': 0, 'matches': []})

    q_filter = Q()
    if raw_q:
        q_filter |= Q(name__icontains=raw_q) | Q(phone__icontains=raw_q)
    if len(digits) >= 3:
        q_filter |= Q(phone__endswith=digits[-10:]) if len(digits) >= 10 else Q(phone__icontains=digits)

    accounts = list(
        CustomerAccount.objects.filter(q_filter)
        .order_by('-total_credit_balance', 'name')[:6]
    )

    if not accounts:
        return JsonResponse({'status': 'ok', 'balance': 0, 'name': '', 'open_bills': 0, 'matches': []})

    matches = []
    for acc in accounts:
        phone_tail = ''.join(ch for ch in (acc.phone or '') if ch.isdigit())[-10:]
        open_bills = (
            POSBill.objects.filter(
                customer_phone__endswith=phone_tail,
                credit_amount__gt=Decimal('0.00'),
            ).count()
            if phone_tail
            else 0
        )
        matches.append({
            'id': acc.id,
            'name': acc.name,
            'phone': acc.phone,
            'balance': float(acc.total_credit_balance or Decimal('0.00')),
            'open_bills': open_bills,
        })

    primary = matches[0]
    return JsonResponse({
        'status': 'ok',
        'balance': primary['balance'],
        'name': primary['name'],
        'phone': primary['phone'],
        'open_bills': primary['open_bills'],
        'matches': matches,
    })

def _get_filtered_bills(request):
    period = request.GET.get('period', 'today')
    from_date_raw = (request.GET.get('from_date') or '').strip()
    to_date_raw = (request.GET.get('to_date') or '').strip()
    bill_q = (request.GET.get('bill_q') or '').strip()

    now = timezone.localtime()
    bills = POSBill.objects.all().order_by('-created_at')

    from_date = None
    to_date = None
    try:
        if from_date_raw:
            from_date = datetime.strptime(from_date_raw, '%Y-%m-%d').date()
        if to_date_raw:
            to_date = datetime.strptime(to_date_raw, '%Y-%m-%d').date()
    except ValueError:
        from_date = None
        to_date = None

    if from_date or to_date:
        if from_date:
            bills = bills.filter(created_at__date__gte=from_date)
        if to_date:
            bills = bills.filter(created_at__date__lte=to_date)
        period = 'custom'
    else:
        if period == 'today':
            bills = bills.filter(created_at__date=now.date())
        elif period == 'weekly':
            bills = bills.filter(created_at__date__gte=(now.date() - timedelta(days=7)))
        elif period == 'monthly':
            bills = bills.filter(created_at__year=now.year, created_at__month=now.month)
        elif period == 'yearly':
            bills = bills.filter(created_at__year=now.year)

    if bill_q:
        digits = ''.join(ch for ch in bill_q if ch.isdigit())
        q_filter = (
            Q(customer_name__icontains=bill_q)
            | Q(customer_phone__icontains=bill_q)
            | Q(bill_number__icontains=bill_q)
        )
        if digits:
            q_filter = q_filter | Q(customer_phone__endswith=digits[-10:])
        bills = bills.filter(q_filter)

    return bills, period, from_date_raw, to_date_raw, bill_q


@login_required(login_url='pos_login_view')
def pos_reports_export_view(request):
    if not is_pos_owner(request.user):
        messages.error(request, 'रिपोर्ट केवल मालिक (Owner) ही डाउनलोड कर सकते हैं!')
        return redirect('pos_billing_view')

    bills, period, from_date_raw, to_date_raw, bill_q = _get_filtered_bills(request)

    filename = f"ypmart_sales_report_{period}"
    if from_date_raw or to_date_raw:
        filename = f"ypmart_sales_{from_date_raw or 'start'}_to_{to_date_raw or 'end'}"

    response = HttpResponse(content_type='text/csv; charset=utf-8-sig')
    response['Content-Disposition'] = f'attachment; filename="{filename}.csv"'

    writer = csv.writer(response)
    writer.writerow([
        'Bill Number', 'Date & Time', 'Customer Name', 'Phone',
        'Tier', 'Payment Mode', 'Total Amount', 'Paid Amount',
        'Credit Amount', 'Profit'
    ])

    for b in bills:
        writer.writerow([
            b.bill_number,
            timezone.localtime(b.created_at).strftime('%d-%m-%Y %H:%M'),
            b.customer_name or '',
            b.customer_phone or '',
            b.get_price_tier_display(),
            b.get_payment_mode_display(),
            b.total_amount,
            b.paid_amount,
            b.credit_amount,
            b.total_profit,
        ])

    return response