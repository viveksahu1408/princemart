from django.urls import path
from . import pos_views

urlpatterns = [
    path('pos/', pos_views.pos_billing_view, name='pos_billing_view'),
    path('pos/login/', pos_views.pos_login_view, name='pos_login_view'),
    path('pos/logout/', pos_views.pos_logout_view, name='pos_logout_view'),
    path('pos/api/complete-bill/', pos_views.pos_complete_bill_api, name='pos_complete_bill_api'),
    path('pos/stock/', pos_views.pos_stock_view, name='pos_stock_view'),
    path('pos/reports/', pos_views.pos_reports_view, name='pos_reports_view'),
    path('pos/receipt/<int:bill_id>/', pos_views.pos_receipt_view, name='pos_receipt_view'),
    path('customer-credit/', pos_views.pos_customer_credit_api, name='pos_customer_credit_api'),
    path('pos/reports/export/', pos_views.pos_reports_export_view, name='pos_reports_export_view'),


]