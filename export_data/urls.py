from django.urls import path

from .views import (
    BulkOilOrdersExcelExportView,
    EasternFranchiseOrdersExcelExportView,
    OrderCSVExportView,
    OrderExportWithoutOfficeVisitView,
    OrderSelectedExportView,
    PackagingSentToDashSummaryCSVView,
    RemainingOldOrdersExcelExportView,
    SalesPersonOrderCSVExportView,
    SalesSummaryExportView,
    UniqueOldOrdersExcelExportView,
    YachuFullOrderExportView,
    export_orders_csv_api,
)

urlpatterns = [
    path("export-csv/", OrderCSVExportView.as_view(), name="export-csv"),
    path(
        "salesperson/<str:phone_number>/export-orders/",
        SalesPersonOrderCSVExportView.as_view(),
        name="salesperson-export-orders",
    ),
    path("sales-summary/", SalesSummaryExportView.as_view(), name="sales-summary"),
    path(
        "packaging/summary/",
        PackagingSentToDashSummaryCSVView.as_view(),
        name="packaging-summary",
    ),
    path("export-summary/", export_orders_csv_api, name="export-summary"),
    path(
        "yachu-full-export/",
        YachuFullOrderExportView.as_view(),
        name="yachu-full-export",
    ),
    path(
        "export-unique-old-orders/",
        UniqueOldOrdersExcelExportView.as_view(),
        name="export-unique-old-orders",
    ),
    path(
        "export-remaining-old-orders/",
        RemainingOldOrdersExcelExportView.as_view(),
        name="export-remaining-old-orders",
    ),
    path(
        "export-selected-orders/",
        OrderSelectedExportView.as_view(),
        name="export-selected-orders",
    ),
    path(
        "export-orders-without-officevisit/",
        OrderExportWithoutOfficeVisitView.as_view(),
        name="export-orders-without-office-visit",
    ),
    path(
        "export-bulk-oil-orders/",
        BulkOilOrdersExcelExportView.as_view(),
        name="export-bulk-oil-orders",
    ),
    path(
        "export-eastern-franchise-orders/",
        EasternFranchiseOrdersExcelExportView.as_view(),
        name="export-eastern-franchise-orders",
    ),
]
