import json
from datetime import timedelta
from decimal import Decimal, InvalidOperation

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

from .models import Category, POSBill, POSBillItem, Product, ProductVariant, ShopRole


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
    price_tier = payload.get('price_tier', 'normal')
    if price_tier not in ('normal', 'a_level'):
        price_tier = 'normal'

    payment_mode = payload.get('payment_mode', 'cash')
    if payment_mode not in ('cash', 'online'):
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

            bill.total_amount = total_amount.quantize(Decimal('0.01'))
            bill.total_profit = total_profit.quantize(Decimal('0.01'))
            bill.save(update_fields=['total_amount', 'total_profit'])

        return JsonResponse({
            'status': 'success',
            'bill_id': bill.id,
            'bill_number': bill.bill_number,
            'total_amount': float(bill.total_amount),
            'low_stock_alerts': triggered_alerts,
        })
    except (InvalidOperation, ValueError) as exc:
        return JsonResponse({'status': 'error', 'message': f'गलत संख्या: {exc}'}, status=400)

    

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

                    product.save(update_fields=[
                        'stock_quantity',
                        'cost_price',
                        'selling_price',
                        'show_on_online',
                        'is_active',
                    ])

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
            Q(product__name__icontains=q) |
            Q(barcode__icontains=q) |
            Q(quick_code__icontains=q) |
            Q(weight_or_size__icontains=q)
        )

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


@login_required(login_url='pos_login_view')
def pos_reports_view(request):
    if not is_pos_owner(request.user):
        messages.error(request, 'रिपोर्ट केवल मालिक (Owner) ही देख सकते हैं!')
        return redirect('pos_billing_view')

    period = request.GET.get('period', 'today')
    section = request.GET.get('section', 'report')
    stock_filter = request.GET.get('stock_filter', 'all')
    min_stock_raw = request.GET.get('min_stock', '').strip()
    max_stock_raw = request.GET.get('max_stock', '').strip()

    now = timezone.localtime()
    bills = POSBill.objects.all().order_by('-created_at')

    if period == 'today':
        bills = bills.filter(created_at__date=now.date())
    elif period == 'weekly':
        bills = bills.filter(created_at__date__gte=(now.date() - timedelta(days=7)))
    elif period == 'monthly':
        bills = bills.filter(created_at__year=now.year, created_at__month=now.month)
    elif period == 'yearly':
        bills = bills.filter(created_at__year=now.year)

    agg = bills.aggregate(
        total_sale=Sum('total_amount'),
        total_profit=Sum('total_profit'),
    )
    total_sale = agg['total_sale'] or Decimal('0.00')
    total_profit = agg['total_profit'] or Decimal('0.00')

    stock_variants = ProductVariant.objects.select_related('product').filter(
        is_active=True,
        product__is_active=True
    ).order_by('stock_quantity', 'product__name')

    try:
        if min_stock_raw != '':
            stock_variants = stock_variants.filter(stock_quantity__gte=int(float(min_stock_raw)))
        if max_stock_raw != '':
            stock_variants = stock_variants.filter(stock_quantity__lte=int(float(max_stock_raw)))
        if min_stock_raw == '' and max_stock_raw == '':
            if stock_filter == '3':
                stock_variants = stock_variants.filter(stock_quantity__lte=3)
            elif stock_filter == '5':
                stock_variants = stock_variants.filter(stock_quantity__lte=5)
            elif stock_filter == '10':
                stock_variants = stock_variants.filter(stock_quantity__lte=10)
    except ValueError:
        messages.error(request, 'स्टॉक संख्या में सही अंक डालें!')

    stock_valuation_items = []
    total_stock_cost_value = Decimal('0.00')

    for sv in stock_variants:
        unit_cost = Decimal(str(sv.cost_price or sv.product.cost_price or 0)).quantize(Decimal('0.01'))
        stock_qty = int(sv.stock_quantity or 0)
        line_cost_value = (Decimal(str(stock_qty)) * unit_cost).quantize(Decimal('0.01'))
        total_stock_cost_value += line_cost_value

        sv.unit_cost = unit_cost
        sv.line_cost_value = line_cost_value
        stock_valuation_items.append(sv)

    context = {
        'is_owner': True,
        'bills': bills[:50],
        'period': period,
        'section': section,
        'total_sale': total_sale,
        'total_profit': total_profit,
        'stock_variants': stock_variants,
        'stock_valuation_items': stock_valuation_items,
        'total_stock_cost_value': total_stock_cost_value.quantize(Decimal('0.01')),
        'stock_filter': stock_filter,
        'min_stock': min_stock_raw,
        'max_stock': max_stock_raw,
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

