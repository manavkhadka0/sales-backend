from collections import defaultdict
from datetime import date
from typing import Dict, List, Optional, Set

import openpyxl
from django.http import HttpResponse
from django.utils import timezone
from openpyxl.styles import Alignment, Border, Font, PatternFill, Side
from openpyxl.utils import get_column_letter

from export_data.utils import sanitize_sheet_title
from sales.models import Order


class EasternFranchiseExportService:
    """
    Multi-sheet Excel export for Bhaktapur / Sankhamul / Jhamsikhel orders
    destined for Dharan, Itahari, and nearby locations.
    """

    HEADERS: List[str] = [
        "S.N.",
        "Customer Name",
        "Date of Purchase",
        "Phone Number",
        "Alternate Phone",
        "Location",
        "Delivery Address",
        "City",
        "Landmark",
        "Franchise",
        "Products Ordered",
        "Total Amount",
        "Prepaid Amount",
        "Payment Method",
        "Order Status",
        "Order Code",
        "Remarks",
    ]

    HEADER_FONT = Font(name="Segoe UI", size=11, bold=True, color="FFFFFF")
    HEADER_FILL = PatternFill(
        start_color="1F497D", end_color="1F497D", fill_type="solid"
    )
    HEADER_ALIGNMENT = Alignment(horizontal="center", vertical="center", wrap_text=True)

    DATA_FONT = Font(name="Segoe UI", size=10)
    DATA_ALIGNMENT_LEFT = Alignment(horizontal="left", vertical="center")
    DATA_ALIGNMENT_CENTER = Alignment(horizontal="center", vertical="center")

    TOTAL_FONT = Font(name="Segoe UI", size=10, bold=True)
    TOTAL_FILL = PatternFill(
        start_color="E9EDF4", end_color="E9EDF4", fill_type="solid"
    )

    THIN_BORDER_SIDE = Side(style="thin", color="D9D9D9")
    DATA_BORDER = Border(
        left=THIN_BORDER_SIDE,
        right=THIN_BORDER_SIDE,
        top=THIN_BORDER_SIDE,
        bottom=THIN_BORDER_SIDE,
    )

    TOTAL_TOP_BORDER = Side(style="thin", color="1F497D")
    TOTAL_BOTTOM_BORDER = Side(style="double", color="1F497D")
    TOTAL_BORDER = Border(
        left=THIN_BORDER_SIDE,
        right=THIN_BORDER_SIDE,
        top=TOTAL_TOP_BORDER,
        bottom=TOTAL_BOTTOM_BORDER,
    )

    # Preferred sheet order for the three target franchises
    FRANCHISE_SHEET_ORDER = ("bhaktapur", "sankhamul", "jhamsikhel")

    @classmethod
    def build_excel_workbook(
        cls,
        orders: List[Order],
        start_date: Optional[date] = None,
        end_date: Optional[date] = None,
    ) -> openpyxl.Workbook:
        wb = openpyxl.Workbook()
        used_sheet_titles: Set[str] = set()

        franchise_orders_map: Dict[str, List[Order]] = defaultdict(list)
        for order in orders:
            franchise_name = getattr(
                order, "annotated_franchise_name", "Direct / Unassigned"
            )
            franchise_orders_map[franchise_name].append(order)

        overview_sheet = wb.active
        overview_sheet.title = sanitize_sheet_title(
            "Overview Summary", used_sheet_titles
        )
        cls._populate_overview_sheet(
            overview_sheet,
            franchise_orders_map,
            start_date=start_date,
            end_date=end_date,
            total_orders_count=len(orders),
        )

        all_orders_sheet = wb.create_sheet(
            title=sanitize_sheet_title("All Orders", used_sheet_titles)
        )
        cls._populate_orders_sheet(all_orders_sheet, orders, sheet_label="All Franchises")

        # Prefer Bhaktapur / Sankhamul / Jhamsikhel order, then any remaining names
        ordered_names = cls._ordered_franchise_names(franchise_orders_map)
        for franchise_name in ordered_names:
            f_orders = franchise_orders_map[franchise_name]
            sheet_title = sanitize_sheet_title(franchise_name, used_sheet_titles)
            ws = wb.create_sheet(title=sheet_title)
            cls._populate_orders_sheet(ws, f_orders, sheet_label=franchise_name)

        return wb

    @classmethod
    def _ordered_franchise_names(
        cls, franchise_orders_map: Dict[str, List[Order]]
    ) -> List[str]:
        remaining = list(franchise_orders_map.keys())
        ordered: List[str] = []

        for keyword in cls.FRANCHISE_SHEET_ORDER:
            matches = [
                name
                for name in remaining
                if keyword in name.lower()
            ]
            for name in matches:
                ordered.append(name)
                remaining.remove(name)

        ordered.extend(sorted(remaining))
        return ordered

    @classmethod
    def _populate_overview_sheet(
        cls,
        ws,
        franchise_orders_map: Dict[str, List[Order]],
        start_date: Optional[date],
        end_date: Optional[date],
        total_orders_count: int,
    ) -> None:
        ws.views.sheetView[0].showGridLines = True

        title_font = Font(name="Segoe UI", size=14, bold=True, color="1F497D")
        sub_font = Font(name="Segoe UI", size=10, italic=True, color="595959")

        ws["A1"] = "Eastern Region Orders — Bhaktapur / Sankhamul / Jhamsikhel"
        ws["A1"].font = title_font

        date_label = "All dates"
        if start_date and end_date:
            date_label = (
                f"{start_date.strftime('%b %d, %Y')} to {end_date.strftime('%b %d, %Y')}"
            )
        elif start_date:
            date_label = f"From {start_date.strftime('%b %d, %Y')}"
        elif end_date:
            date_label = f"Until {end_date.strftime('%b %d, %Y')}"

        ws["A2"] = (
            f"Locations: Dharan, Itahari & nearby | Period: {date_label} "
            f"| Total Orders: {total_orders_count}"
        )
        ws["A2"].font = sub_font

        ws.row_dimensions[1].height = 24
        ws.row_dimensions[2].height = 18
        ws.row_dimensions[3].height = 10

        headers = ["S.N.", "Franchise Name", "Total Orders", "Total Amount"]
        header_row = 4
        ws.row_dimensions[header_row].height = 26
        for col_idx, h in enumerate(headers, 1):
            cell = ws.cell(row=header_row, column=col_idx, value=h)
            cell.font = cls.HEADER_FONT
            cell.fill = cls.HEADER_FILL
            cell.alignment = cls.HEADER_ALIGNMENT

        grand_total_orders = 0
        grand_total_amount = 0.0
        current_row = 5

        for idx, franchise_name in enumerate(
            cls._ordered_franchise_names(franchise_orders_map), 1
        ):
            f_orders = franchise_orders_map[franchise_name]
            orders_cnt = len(f_orders)
            amount = sum(float(o.total_amount or 0) for o in f_orders)

            grand_total_orders += orders_cnt
            grand_total_amount += amount

            row_data = [idx, franchise_name, orders_cnt, round(amount, 2)]
            ws.row_dimensions[current_row].height = 20
            for col_idx, val in enumerate(row_data, 1):
                cell = ws.cell(row=current_row, column=col_idx, value=val)
                cell.font = cls.DATA_FONT
                cell.border = cls.DATA_BORDER
                if col_idx in [1, 3, 4]:
                    cell.alignment = cls.DATA_ALIGNMENT_CENTER
                else:
                    cell.alignment = cls.DATA_ALIGNMENT_LEFT
            current_row += 1

        ws.row_dimensions[current_row].height = 24
        total_data = [
            "Total",
            f"{len(franchise_orders_map)} Franchises",
            grand_total_orders,
            round(grand_total_amount, 2),
        ]
        for col_idx, val in enumerate(total_data, 1):
            cell = ws.cell(row=current_row, column=col_idx, value=val)
            cell.font = cls.TOTAL_FONT
            cell.fill = cls.TOTAL_FILL
            cell.border = cls.TOTAL_BORDER
            if col_idx in [1, 3, 4]:
                cell.alignment = cls.DATA_ALIGNMENT_CENTER
            else:
                cell.alignment = cls.DATA_ALIGNMENT_LEFT

        cls._autofit_columns(ws, min_width=12, max_width=50)

    @classmethod
    def _populate_orders_sheet(
        cls,
        ws,
        orders: List[Order],
        sheet_label: str,
    ) -> None:
        ws.views.sheetView[0].showGridLines = True

        include_bill_no = any(
            (getattr(order, "bill_no", None) or "").strip() for order in orders
        )
        headers = list(cls.HEADERS)
        if include_bill_no:
            headers.append("Bill No")

        ws.row_dimensions[1].height = 28
        for col_idx, header in enumerate(headers, 1):
            cell = ws.cell(row=1, column=col_idx, value=header)
            cell.font = cls.HEADER_FONT
            cell.fill = cls.HEADER_FILL
            cell.alignment = cls.HEADER_ALIGNMENT

        total_amount = 0.0

        for row_idx, order in enumerate(orders, 2):
            amount = float(order.total_amount or 0)
            total_amount += amount

            row_data = [
                row_idx - 1,
                order.full_name or "",
                getattr(order, "annotated_purchase_date", ""),
                order.phone_number or "",
                order.alternate_phone_number or "",
                getattr(order, "annotated_location_name", ""),
                order.delivery_address or "",
                order.city or "",
                order.landmark or "",
                getattr(order, "annotated_franchise_name", ""),
                getattr(order, "annotated_all_items", ""),
                amount,
                float(order.prepaid_amount or 0),
                order.payment_method or "",
                order.order_status or "",
                order.order_code or "",
                order.remarks or "",
            ]
            if include_bill_no:
                row_data.append((order.bill_no or "").strip())

            ws.row_dimensions[row_idx].height = 20
            for col_idx, val in enumerate(row_data, 1):
                cell = ws.cell(row=row_idx, column=col_idx, value=val)
                cell.font = cls.DATA_FONT
                cell.border = cls.DATA_BORDER
                if col_idx in [1, 3, 4, 5, 12, 13, 14, 15, 16]:
                    cell.alignment = cls.DATA_ALIGNMENT_CENTER
                else:
                    cell.alignment = cls.DATA_ALIGNMENT_LEFT

        summary_row_idx = len(orders) + 2
        ws.row_dimensions[summary_row_idx].height = 24
        summary_values = {
            1: "Total",
            2: f"{len(orders)} Orders ({sheet_label})",
            12: round(total_amount, 2),
        }
        for col_idx in range(1, len(headers) + 1):
            val = summary_values.get(col_idx, "")
            cell = ws.cell(row=summary_row_idx, column=col_idx, value=val)
            cell.font = cls.TOTAL_FONT
            cell.fill = cls.TOTAL_FILL
            cell.border = cls.TOTAL_BORDER
            if col_idx in [1, 12]:
                cell.alignment = cls.DATA_ALIGNMENT_CENTER
            else:
                cell.alignment = cls.DATA_ALIGNMENT_LEFT

        cls._autofit_columns(ws, min_width=10, max_width=50)

    @classmethod
    def _autofit_columns(cls, ws, min_width: int = 10, max_width: int = 50) -> None:
        for col in ws.columns:
            max_len = 0
            first_cell = col[0]
            col_letter = get_column_letter(first_cell.column)
            for cell in col:
                if cell.value is not None:
                    if cell.row in [1, 2] and ws.title.startswith("Overview"):
                        continue
                    cell_len = len(str(cell.value))
                    if cell_len > max_len:
                        max_len = cell_len
            adjusted_width = max(max_len + 4, min_width)
            ws.column_dimensions[col_letter].width = min(adjusted_width, max_width)

    @classmethod
    def export_to_excel_response(
        cls,
        orders: List[Order],
        start_date: Optional[date] = None,
        end_date: Optional[date] = None,
    ) -> HttpResponse:
        wb = cls.build_excel_workbook(
            orders, start_date=start_date, end_date=end_date
        )

        response = HttpResponse(
            content_type=(
                "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
            )
        )
        timestamp = timezone.now().strftime("%Y%m%d_%H%M%S")
        filename = f"eastern_franchise_orders_{timestamp}.xlsx"
        if start_date and end_date:
            filename = (
                f"eastern_franchise_orders_{start_date.strftime('%Y%m%d')}_to_"
                f"{end_date.strftime('%Y%m%d')}_{timestamp}.xlsx"
            )
        response["Content-Disposition"] = f'attachment; filename="{filename}"'
        wb.save(response)
        return response
