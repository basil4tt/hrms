"""
Management command to import Leapcodes IT inventory from Asset Management (1).xlsx.
"""

from datetime import date
from decimal import Decimal
import re
from pathlib import Path

from django.conf import settings
from django.core.management.base import BaseCommand, CommandError
from django.db import transaction
from django.db.models import Q
from django.utils import timezone
import openpyxl

from asset.models import Asset, AssetAssignment, AssetCategory, AssetLot
from base.models import Company, Department
from employee.models import Employee

DEFAULT_PURCHASE_DATE = date(2026, 4, 1)
DEFAULT_PURCHASE_COST = Decimal("0.00")

CATEGORIES = [
    ("Laptop", "Company and employee laptops"),
    ("Desktop & Mac", "Workstation desktops, custom PCs, and Apple Macs"),
    ("Monitor", "External display monitors"),
    ("Mouse", "Wired and wireless mice"),
    ("Keyboard", "Keyboards"),
    ("External Storage", "External hard disks and SSDs"),
    ("Power & UPS", "UPS units and backup batteries"),
    ("Printer & Scanner", "Printers and scanners"),
    ("Network Security & Switching", "Firewalls and network switches"),
    ("Routers & Wi-Fi", "Internet routers and Wi-Fi access points"),
    ("CCTV & Surveillance", "DVR units and CCTV cameras"),
]

BRAND_MAP = {
    "accer": "Acer",
    "acer": "Acer",
    "apc": "APC",
    "apple": "Apple",
    "benq": "BenQ",
    "cp plus": "CP Plus",
    "dell": "Dell",
    "fingers": "Fingers",
    "hcl": "HCL",
    "hp": "HP",
    "ioe": "IOE",
    "jio": "Jio",
    "lenovo": "Lenovo",
    "lg": "LG",
    "live tech": "Live Tech",
    "microtek": "Microtek",
    "seagate": "Seagate",
    "sophos": "Sophos",
    "toshiba": "Toshiba",
    "tp link": "TP Link",
    "tp-link": "TP Link",
    "v-guard": "V-Guard",
    "wd": "WD",
}

NAME_ALIASES = {
    "jithu jiji": ["jithu jijil"],
    "jithu jijil": ["jithu jiji"],
    "aswathy kb": ["aswathy k b"],
    "aswathy k b": ["aswathy kb"],
    "agopalkrishna": ["a gopal krishna", "gopal krishna"],
    "a gopal krishna": ["agopalkrishna", "gopal krishna"],
    "accounts ann": ["ann", "accounts"],
    "noble mb": ["noble m b", "noble"],
    "arun francis": ["arun francis"],
    "sourag suresh": ["sourag"],
    "harikrishnan n r": ["harikrishnan nr", "harikrishnan"],
    "fayas saneem k": ["fayas saneem"],
    "amjad p muhammad": ["amjad muhammad", "amjad"],
    "srirag tm": ["srirag t m", "srirag"],
}

SHARED_EMAILS = {"mail@arrivago.com", "design@leapcodes.com"}


def clean_str(value):
    """Strip standard and Unicode whitespace and collapse internal spaces."""
    if value is None:
        return ""
    text = str(value).replace("\u2003", " ").replace("\xa0", " ")
    return re.sub(r"\s+", " ", text).strip()


def normalize_brand(value):
    """Normalize known brand spelling/case variants."""
    cleaned = clean_str(value)
    if not cleaned:
        return None
    return BRAND_MAP.get(cleaned.lower(), cleaned)


def normalize_serial(value):
    """Normalize hardware serial number; return None for blank/NA placeholders."""
    cleaned = clean_str(value)
    if not cleaned or cleaned.upper() in {"NA", "N/A", "-", "NONE"}:
        return None
    return cleaned


def normalize_os_activation(value):
    """Normalize OS activation string into Asset.OS_ACTIVATION_CHOICES."""
    cleaned = clean_str(value).lower()
    if "not" in cleaned and "activ" in cleaned:
        return "Not Activated"
    if "activ" in cleaned:
        return "Activated"
    return "N/A"


def normalize_name_key(value):
    """Produce a comparable lowercase alphanumeric name key."""
    cleaned = clean_str(value).lower()
    cleaned = re.sub(r"[^a-z0-9\s]", " ", cleaned)
    return re.sub(r"\s+", " ", cleaned).strip()


def sheet_rows(ws):
    """Yield trimmed header-mapped dictionaries for non-empty rows of a worksheet."""
    rows = list(ws.iter_rows(values_only=True))
    if not rows:
        return []
    headers = [clean_str(cell) for cell in rows[0]]
    result = []
    for row in rows[1:]:
        if not any(cell is not None and clean_str(cell) != "" for cell in row):
            continue
        item = {}
        for idx, header in enumerate(headers):
            if header:
                item[header] = clean_str(row[idx] if idx < len(row) else None)
        result.append(item)
    return result


def _canonical_user_tokens(raw_user):
    """Return all canonicalized forms (including known aliases) for comparing user names."""
    key = normalize_name_key(raw_user)
    if not key:
        return set()
    tokens = {key, key.replace(" ", "")}
    for alias in NAME_ALIASES.get(key, []):
        tokens.add(alias)
        tokens.add(alias.replace(" ", ""))
    return tokens


def same_user_identity(user_a, user_b):
    """Return True when two spreadsheet user names represent the same person."""
    return bool(_canonical_user_tokens(user_a) & _canonical_user_tokens(user_b))


class Command(BaseCommand):
    help = "Import Leapcodes IT asset inventory from Asset Management (1).xlsx"

    def add_arguments(self, parser):
        parser.add_argument(
            "--file",
            default="Asset Management (1).xlsx",
            help="Path to the Excel inventory workbook (default: Asset Management (1).xlsx)",
        )
        parser.add_argument(
            "--dry-run",
            action="store_true",
            help="Run the full import inside a rolled-back transaction and print a summary.",
        )

    def handle(self, *args, **options):
        file_arg = Path(options["file"])
        workbook_path = (
            file_arg if file_arg.is_absolute() else Path(settings.BASE_DIR) / file_arg
        )
        if not workbook_path.exists():
            raise CommandError(f"Inventory file not found: {workbook_path}")

        wb = openpyxl.load_workbook(workbook_path, data_only=True)
        required_sheets = [
            "USER",
            "LAPTOP",
            "Asset Register",
            "DESKTOP",
            "MONITOR",
            "KEYBOARD",
            "MOUSE",
            "External Hard Disk",
            "UPS",
            "Printer",
            "Network Firewall",
            "NETWORK SWITCH",
            "NETWORK ROUTER",
            "Wifi Access Point",
            "CCTV",
        ]
        missing = [name for name in required_sheets if name not in wb.sheetnames]
        if missing:
            raise CommandError(f"Workbook is missing required sheets: {missing}")

        summary = {
            "categories_created": 0,
            "departments_created": 0,
            "assets_created": 0,
            "assets_updated": 0,
            "assigned": 0,
            "unassigned_stock": 0,
            "unmatched_users": set(),
            "conflicts": [],
            "bulk_units": 0,
            "category_owners_synced": 0,
        }

        with transaction.atomic():
            self._run_import(wb, summary)
            if options["dry_run"]:
                transaction.set_rollback(True)

        self._print_summary(summary, dry_run=options["dry_run"], path=workbook_path)

    def _run_import(self, wb, summary):
        self.company = Company.objects.filter(hq=True).first() or Company.objects.first()
        self.assigner = (
            Employee.objects.filter(employee_user_id__is_superuser=True).first()
            or Employee.objects.order_by("id").first()
        )
        self.categories = self._ensure_categories(summary)
        self.lot = self._ensure_lot()
        self.departments = {}
        self.employee_cache = self._build_employee_index()

        user_info_by_name, user_rows = self._parse_user_sheet(wb["USER"])
        laptop_specs_by_sn = self._parse_laptop_sheet(wb["LAPTOP"], summary)

        laptop_by_sn = self._import_asset_register(
            wb["Asset Register"],
            laptop_specs_by_sn,
            user_info_by_name,
            summary,
        )
        self._import_unregistered_laptops(
            wb["LAPTOP"],
            wb["USER"],
            laptop_by_sn,
            user_info_by_name,
            summary,
        )
        self._import_desktops(
            wb["DESKTOP"],
            user_rows,
            user_info_by_name,
            summary,
        )
        self._import_facility_sheets(wb, summary)
        self._sync_category_owners(summary)

    def _ensure_categories(self, summary):
        categories = {}
        for name, desc in CATEGORIES:
            cat, created = AssetCategory.objects.get_or_create(
                asset_category_name=name,
                defaults={"asset_category_description": desc},
            )
            if self.company and not cat.company_id.filter(pk=self.company.pk).exists():
                cat.company_id.add(self.company)
            if created:
                summary["categories_created"] += 1
            categories[name] = cat
        return categories

    def _ensure_lot(self):
        lot, _ = AssetLot.objects.get_or_create(
            lot_number="LOT-2026-27",
            defaults={"lot_description": "Leapcodes IT Inventory 2026-27"},
        )
        if self.company and not lot.company_id.filter(pk=self.company.pk).exists():
            lot.company_id.add(self.company)
        return lot

    def _get_department(self, raw_name, summary):
        cleaned = clean_str(raw_name)
        if not cleaned or cleaned.lower() in {"leapcodes", "na", "n/a", "-"}:
            return None
        key = cleaned.lower()
        if key in self.departments:
            return self.departments[key]
        dept = Department.objects.filter(department__iexact=cleaned).first()
        if dept is None:
            dept = Department.objects.create(department=cleaned)
            summary["departments_created"] += 1
        if self.company and not dept.company_id.filter(pk=self.company.pk).exists():
            dept.company_id.add(self.company)
        self.departments[key] = dept
        return dept

    def _build_employee_index(self):
        by_email = {}
        by_name = {}
        employees = Employee.objects.select_related("employee_work_info").all()
        for emp in employees:
            for raw_mail in (emp.email, emp.get_mail()):
                mail = clean_str(raw_mail).lower()
                if mail:
                    by_email.setdefault(mail, []).append(emp)
            full_key = normalize_name_key(emp.get_full_name())
            if full_key:
                by_name[full_key] = emp
                # Also index collapsed key without spaces (matches AswathyKB / AGOPALKRISHNA)
                by_name[full_key.replace(" ", "")] = emp
        return {"by_email": by_email, "by_name": by_name}

    def _match_employee(self, raw_user, email_hint=None):
        cleaned_user = clean_str(raw_user)
        if not cleaned_user or cleaned_user.lower() in {"leapcodes", "na", "n/a", "-"}:
            return None

        email = clean_str(email_hint).lower()
        if (
            email
            and email not in {"leapcodes", "na", "n/a", "-"}
            and email not in SHARED_EMAILS
        ):
            matches = self.employee_cache["by_email"].get(email, [])
            if len(matches) == 1:
                return matches[0]

        name_key = normalize_name_key(cleaned_user)
        candidates = [name_key, name_key.replace(" ", "")]
        for alias in NAME_ALIASES.get(name_key, []):
            candidates.append(alias)
            candidates.append(alias.replace(" ", ""))

        for candidate in candidates:
            emp = self.employee_cache["by_name"].get(candidate)
            if emp:
                return emp
        return None

    def _parse_user_sheet(self, ws):
        rows = sheet_rows(ws)
        by_user = {}
        for row in rows:
            user = clean_str(row.get("User"))
            if not user:
                continue
            key = normalize_name_key(user)
            email = clean_str(row.get("Email ID"))
            dept = clean_str(row.get("Department"))
            existing = by_user.setdefault(key, {"email": "", "department": ""})
            if email and email.lower() not in {"leapcodes", "na", "n/a"} and not existing["email"]:
                existing["email"] = email
            if dept and dept.lower() not in {"leapcodes", "na", "n/a"} and not existing["department"]:
                existing["department"] = dept
        return by_user, rows

    def _parse_laptop_sheet(self, ws, summary):
        by_sn = {}
        for row in sheet_rows(ws):
            sn = normalize_serial(row.get("Serial Number"))
            if not sn:
                continue
            if sn in by_sn:
                prev_user = by_sn[sn].get("Current User") or "Unknown"
                curr_user = row.get("Current User") or "Unknown"
                msg = (
                    f"Duplicate serial '{sn}' in LAPTOP sheet "
                    f"({prev_user} vs {curr_user}); using later/Asset Register record."
                )
                summary["conflicts"].append(msg)
                self.stdout.write(self.style.WARNING(f"WARNING: {msg}"))
            by_sn[sn] = row
        return by_sn

    def _upsert_asset(self, tracking_id, defaults, summary):
        sn = defaults.get("serial_number")
        existing = Asset.objects.entire().filter(asset_tracking_id=tracking_id).first()
        if existing is None and sn:
            existing = Asset.objects.entire().filter(serial_number=sn).first()

        if existing is None:
            create_defaults = {
                "asset_purchase_date": DEFAULT_PURCHASE_DATE,
                "asset_purchase_cost": DEFAULT_PURCHASE_COST,
                "asset_lot_number_id": self.lot,
                **defaults,
            }
            asset = Asset.objects.create(
                asset_tracking_id=tracking_id,
                **create_defaults,
            )
            summary["assets_created"] += 1
            return asset

        for field, value in defaults.items():
            setattr(existing, field, value)
        existing.asset_tracking_id = tracking_id
        if existing.asset_lot_number_id is None:
            existing.asset_lot_number_id = self.lot
        existing.save()
        summary["assets_updated"] += 1
        return existing

    def _sync_assignment(self, asset, employee, raw_user, summary):
        if (
            employee is None
            and not clean_str(raw_user)
            and asset.asset_category_id
            and asset.asset_category_id.assigned_to_employee_id
        ):
            employee = asset.asset_category_id.assigned_to_employee

        item = asset.asset_items.order_by("id").first()
        if employee is not None:
            asset.owner = employee
            Asset.objects.entire().filter(pk=asset.pk).update(owner=employee)

            # Close any stale open assignment to another employee
            AssetAssignment.objects.filter(
                asset_id=asset, return_date__isnull=True
            ).exclude(assigned_to_employee_id=employee).update(
                return_date=timezone.now().date(),
                return_status="Healthy",
                return_condition="Reassigned during inventory import",
            )

            if item and item.status != "In use":
                item.status = "In use"
                item.save()

            assigner = self.assigner or employee
            if not AssetAssignment.objects.filter(
                asset_id=asset,
                assigned_to_employee_id=employee,
                return_date__isnull=True,
            ).exists():
                AssetAssignment.objects.create(
                    asset_id=asset,
                    asset_item_id=item,
                    assigned_to_employee_id=employee,
                    assigned_by_employee_id=assigner,
                )
            summary["assigned"] += 1
            return

        # Unassigned stock or unmatched employee -> keep Available
        if (
            raw_user
            and clean_str(raw_user).lower() not in {"leapcodes", "na", "n/a", "-"}
        ):
            summary["unmatched_users"].add(clean_str(raw_user))

        if asset.owner_id is not None:
            Asset.objects.entire().filter(pk=asset.pk).update(owner=None)
        AssetAssignment.objects.filter(
            asset_id=asset, return_date__isnull=True
        ).update(
            return_date=timezone.now().date(),
            return_status="Healthy",
            return_condition="Moved to available stock during inventory import",
        )
        if item and item.status != "Available" and asset.quantity == 1:
            item.status = "Available"
            item.save()
        summary["unassigned_stock"] += 1

    def _lookup_user_meta(self, user_info_by_name, raw_user):
        key = normalize_name_key(raw_user)
        if key in user_info_by_name:
            return user_info_by_name[key]
        for alias in NAME_ALIASES.get(key, []):
            if alias in user_info_by_name:
                return user_info_by_name[alias]
        return {}

    def _import_asset_register(self, ws, laptop_specs_by_sn, user_info_by_name, summary):
        laptop_by_sn = {}
        laptop_cat = self.categories["Laptop"]
        mouse_cat = self.categories["Mouse"]

        for row in sheet_rows(ws):
            sn = normalize_serial(row.get("Serial Number"))
            spec_row = laptop_specs_by_sn.get(sn, {}) if sn else {}
            brand = normalize_brand(row.get("Company") or spec_row.get("Company"))
            model_name = clean_str(row.get("Model") or spec_row.get("Model")) or None
            tracking_id = clean_str(row.get("Laptop Asset ID (Type 1)")) or sn
            secondary_id = clean_str(row.get("Laptop Asset ID (Type 2)")) or None
            current_user = clean_str(row.get("Current User") or spec_row.get("Current User"))
            user_meta = self._lookup_user_meta(user_info_by_name, current_user)
            dept_name = clean_str(row.get("Department")) or user_meta.get("department", "")
            dept = self._get_department(dept_name, summary)
            emp = self._match_employee(current_user, user_meta.get("email"))

            asset_name = " ".join(part for part in (brand, model_name) if part) or "Laptop"
            desc_parts = [f"Register User: {current_user}"] if current_user and not emp else []
            if user_meta.get("email"):
                desc_parts.append(f"Email: {user_meta['email']}")

            laptop = self._upsert_asset(
                tracking_id,
                {
                    "asset_name": asset_name[:255],
                    "asset_category_id": laptop_cat,
                    "brand": brand,
                    "model_name": model_name,
                    "serial_number": sn,
                    "processor": clean_str(row.get("Processor") or spec_row.get("Processor")) or None,
                    "ram": clean_str(row.get("RAM") or spec_row.get("RAM")) or None,
                    "graphics_card": clean_str(row.get("Graphics Card") or spec_row.get("Graphics Card")) or None,
                    "storage": clean_str(row.get("Hard Disc") or spec_row.get("Hard Disc")) or None,
                    "operating_system": clean_str(row.get("OS") or spec_row.get("OS")) or None,
                    "os_activation": normalize_os_activation(row.get("OS Activation") or spec_row.get("OS Activation")),
                    "department": dept,
                    "location": "Leapcodes Office",
                    "is_bulk": False,
                    "quantity": 1,
                    "secondary_asset_id": secondary_id,
                    "parent_asset": None,
                    "asset_description": "; ".join(desc_parts)[:255] or None,
                },
                summary,
            )
            self._sync_assignment(laptop, emp, current_user, summary)
            if sn:
                laptop_by_sn[sn] = (laptop, current_user)

            mouse_id = clean_str(row.get("Mouse Asset ID"))
            if mouse_id:
                mouse_desc = (
                    f"Bundled mouse for {asset_name} (User: {current_user})"
                    if current_user
                    else f"Bundled mouse for {asset_name}"
                )
                mouse = self._upsert_asset(
                    mouse_id,
                    {
                        "asset_name": f"Mouse ({current_user or mouse_id})"[:255],
                        "asset_category_id": mouse_cat,
                        "brand": None,
                        "model_name": "Bundled Optical Mouse",
                        "serial_number": None,
                        "department": dept,
                        "location": "Leapcodes Office",
                        "is_bulk": False,
                        "quantity": 1,
                        "parent_asset": laptop,
                        "asset_description": mouse_desc[:255],
                    },
                    summary,
                )
                self._sync_assignment(mouse, emp, current_user, summary)

        return laptop_by_sn

    def _import_unregistered_laptops(
        self, laptop_ws, user_ws, laptop_by_sn, user_info_by_name, summary
    ):
        laptop_cat = self.categories["Laptop"]

        # 1. Laptops listed in LAPTOP sheet but absent from Asset Register (e.g. UN34YSI00K5330AB6E0700)
        for row in sheet_rows(laptop_ws):
            sn = normalize_serial(row.get("Serial Number"))
            if not sn or sn in laptop_by_sn:
                continue
            brand = normalize_brand(row.get("Company"))
            model_name = clean_str(row.get("Model")) or None
            current_user = clean_str(row.get("Current User"))
            user_meta = self._lookup_user_meta(user_info_by_name, current_user)
            dept = self._get_department(user_meta.get("department", ""), summary)
            emp = self._match_employee(current_user, user_meta.get("email"))
            asset_name = " ".join(part for part in (brand, model_name) if part) or "Laptop"

            laptop = self._upsert_asset(
                sn,
                {
                    "asset_name": asset_name[:255],
                    "asset_category_id": laptop_cat,
                    "brand": brand,
                    "model_name": model_name,
                    "serial_number": sn,
                    "processor": clean_str(row.get("Processor")) or None,
                    "ram": clean_str(row.get("RAM")) or None,
                    "graphics_card": clean_str(row.get("Graphics Card")) or None,
                    "storage": clean_str(row.get("Hard Disc")) or None,
                    "operating_system": clean_str(row.get("OS")) or None,
                    "os_activation": normalize_os_activation(row.get("OS Activation")),
                    "department": dept,
                    "location": "Leapcodes Office",
                    "is_bulk": False,
                    "quantity": 1,
                    "asset_description": (
                        f"Imported from LAPTOP sheet; User: {current_user}"
                        if current_user
                        else None
                    ),
                },
                summary,
            )
            self._sync_assignment(laptop, emp, current_user, summary)
            laptop_by_sn[sn] = (laptop, current_user)

        # 2. Laptops listed only in USER sheet (e.g. Leapcodes spare laptops + Srirag TM)
        for row in sheet_rows(user_ws):
            device = clean_str(row.get("Device")).lower()
            sn = normalize_serial(row.get("Serial Number"))
            if device != "laptop" or not sn:
                continue
            user_name = clean_str(row.get("User"))
            if sn in laptop_by_sn:
                existing_asset, existing_user = laptop_by_sn[sn]
                if not same_user_identity(existing_user, user_name):
                    msg = (
                        f"Duplicate serial '{sn}' between Asset Register/LAPTOP "
                        f"({existing_user}) and USER sheet ({user_name}); keeping '{existing_user}'."
                    )
                    summary["conflicts"].append(msg)
                    self.stdout.write(self.style.WARNING(f"WARNING: {msg}"))
                continue

            dept = self._get_department(row.get("Department", ""), summary)
            email = clean_str(row.get("Email ID"))
            emp = self._match_employee(user_name, email)
            laptop = self._upsert_asset(
                sn,
                {
                    "asset_name": f"Laptop ({sn})" if not user_name else f"Laptop - {user_name}"[:255],
                    "asset_category_id": laptop_cat,
                    "serial_number": sn,
                    "department": dept,
                    "location": "Leapcodes Office",
                    "is_bulk": False,
                    "quantity": 1,
                    "asset_description": f"Imported from USER sheet; User: {user_name}",
                },
                summary,
            )
            self._sync_assignment(laptop, emp, user_name, summary)
            laptop_by_sn[sn] = (laptop, user_name)

    def _import_desktops(self, desktop_ws, user_rows, user_info_by_name, summary):
        desk_cat = self.categories["Desktop & Mac"]
        desktop_by_sn = {}

        for idx, row in enumerate(sheet_rows(desktop_ws), start=1):
            model_name = clean_str(row.get("Model"))
            if not model_name and not clean_str(row.get("Processor")):
                continue
            sn = normalize_serial(row.get("Serial Number"))
            current_user = clean_str(row.get("Current User"))
            user_meta = self._lookup_user_meta(user_info_by_name, current_user)
            dept = self._get_department(user_meta.get("department", ""), summary)
            emp = self._match_employee(current_user, user_meta.get("email"))

            brand = None
            lower_model = model_name.lower()
            if "apple" in lower_model or "imac" in lower_model:
                brand = "Apple"
            elif "hcl" in lower_model:
                brand = "HCL"
            elif "fingers" in lower_model:
                brand = "Fingers"

            tracking_id = sn or f"LC/DESK/{idx:03d}/2026-27"
            asset_name = model_name
            if brand and brand.lower() not in lower_model:
                asset_name = f"{brand} {model_name}"
            if current_user and current_user.lower() != "leapcodes":
                asset_name = f"{asset_name} - {current_user}"

            desktop = self._upsert_asset(
                tracking_id,
                {
                    "asset_name": asset_name[:255],
                    "asset_category_id": desk_cat,
                    "brand": brand,
                    "model_name": model_name or None,
                    "serial_number": sn,
                    "processor": clean_str(row.get("Processor")) or None,
                    "ram": clean_str(row.get("RAM")) or None,
                    "graphics_card": clean_str(row.get("Graphics Card")) or None,
                    "storage": clean_str(row.get("Hard Disc")) or None,
                    "operating_system": clean_str(row.get("OS")) or None,
                    "os_activation": normalize_os_activation(row.get("OS Activation")),
                    "department": dept,
                    "location": "Leapcodes Office",
                    "is_bulk": False,
                    "quantity": 1,
                    "asset_description": (
                        f"Desktop/Mac User: {current_user}" if current_user else None
                    ),
                },
                summary,
            )
            self._sync_assignment(desktop, emp, current_user, summary)
            if sn:
                desktop_by_sn[sn] = current_user

        # Check USER sheet Apple / Desktop serial conflicts (e.g. GL74502K3H)
        for row in user_rows:
            device = clean_str(row.get("Device")).lower()
            sn = normalize_serial(row.get("Serial Number"))
            if device not in {"desktop", "apple", "mac desktop"} or not sn:
                continue
            user_name = clean_str(row.get("User"))
            if sn in desktop_by_sn:
                desk_user = desktop_by_sn[sn]
                if not same_user_identity(desk_user, user_name):
                    msg = (
                        f"Duplicate serial '{sn}' between DESKTOP ({desk_user}) "
                        f"and USER sheet ({user_name}); prioritizing DESKTOP assignment '{desk_user}'."
                    )
                    summary["conflicts"].append(msg)
                    self.stdout.write(self.style.WARNING(f"WARNING: {msg}"))

    def _upsert_bulk_asset(
        self,
        tracking_id,
        name,
        category_name,
        quantity,
        brand=None,
        model_name=None,
        serial_number=None,
        department=None,
        location="Leapcodes Office",
        description=None,
        summary=None,
    ):
        qty = max(int(quantity or 1), 1)
        is_bulk = qty > 1
        asset = self._upsert_asset(
            tracking_id,
            {
                "asset_name": name[:255],
                "asset_category_id": self.categories[category_name],
                "brand": brand,
                "model_name": model_name,
                "serial_number": serial_number,
                "department": department,
                "location": location,
                "is_bulk": is_bulk,
                "quantity": qty,
                "asset_description": description[:255] if description else None,
            },
            summary,
        )
        self._sync_assignment(asset, None, "Leapcodes", summary)
        summary["bulk_units"] += qty
        return asset

    def _import_facility_sheets(self, wb, summary):
        # MONITOR
        for idx, row in enumerate(sheet_rows(wb["MONITOR"]), start=1):
            brand = normalize_brand(row.get("Model"))
            qty = int(row.get("Total Number") or 1)
            self._upsert_bulk_asset(
                tracking_id=f"LC/MON/{idx:03d}/2026-27",
                name=f"{brand or 'Office'} Monitor",
                category_name="Monitor",
                quantity=qty,
                brand=brand,
                model_name=brand,
                location="Leapcodes Office",
                summary=summary,
            )

        # KEYBOARD
        for idx, row in enumerate(sheet_rows(wb["KEYBOARD"]), start=1):
            qty = int(row.get("Total Number") or 1)
            self._upsert_bulk_asset(
                tracking_id=f"LC/KEY/{idx:03d}/2026-27",
                name=clean_str(row.get("Device")) or "Keyboard",
                category_name="Keyboard",
                quantity=qty,
                location="Leapcodes Office",
                summary=summary,
            )

        # MOUSE (Unallocated stock)
        for idx, row in enumerate(sheet_rows(wb["MOUSE"]), start=1):
            qty = int(row.get("Total Number") or 1)
            self._upsert_bulk_asset(
                tracking_id=f"LC/MOU/STK/{idx:03d}/2026-27",
                name=clean_str(row.get("Device")) or "Mouse (Stock)",
                category_name="Mouse",
                quantity=qty,
                location="Leapcodes Office",
                description="Unallocated mouse stock",
                summary=summary,
            )

        # External Hard Disk (Left table cols 0..2, Right table cols 7..9)
        self._import_external_storage(wb["External Hard Disk"], summary)

        # UPS
        for idx, row in enumerate(sheet_rows(wb["UPS"]), start=1):
            device = clean_str(row.get("Device")) or "UPS"
            brand = normalize_brand(row.get("Company"))
            qty = int(row.get("Number") or 1)
            location = "Server Rack" if "main" in device.lower() else "Leapcodes Office"
            name = f"{brand} {device}".strip() if brand else device
            self._upsert_bulk_asset(
                tracking_id=f"LC/UPS/{idx:03d}/2026-27",
                name=name,
                category_name="Power & UPS",
                quantity=qty,
                brand=brand,
                model_name=device,
                location=location,
                summary=summary,
            )

        # Printer
        for idx, row in enumerate(sheet_rows(wb["Printer"]), start=1):
            device = clean_str(row.get("Device")) or "Printer"
            brand = normalize_brand(row.get("Company"))
            sn = normalize_serial(row.get("Serial Number"))
            qty = int(row.get("Total Number") or 1)
            self._upsert_bulk_asset(
                tracking_id=f"LC/PRT/{idx:03d}/2026-27",
                name=f"{brand} {device}".strip() if brand else device,
                category_name="Printer & Scanner",
                quantity=qty,
                brand=brand,
                model_name=device,
                serial_number=sn,
                location="Leapcodes Office",
                summary=summary,
            )

        # Network Firewall
        for idx, row in enumerate(sheet_rows(wb["Network Firewall"]), start=1):
            device = clean_str(row.get("Device")) or "Network Firewall"
            brand = normalize_brand(row.get("Company"))
            qty = int(row.get("Total Number") or 1)
            self._upsert_bulk_asset(
                tracking_id=f"LC/NET/FW/{idx:03d}/2026-27",
                name=f"{brand} {device}".strip() if brand else device,
                category_name="Network Security & Switching",
                quantity=qty,
                brand=brand,
                model_name=device,
                location="Server Rack",
                summary=summary,
            )

        # NETWORK SWITCH
        for idx, row in enumerate(sheet_rows(wb["NETWORK SWITCH"]), start=1):
            device = clean_str(row.get("Device")) or "Network Switch"
            brand = normalize_brand(row.get("Company"))
            qty = int(row.get("Total Number") or 1)
            self._upsert_bulk_asset(
                tracking_id=f"LC/NET/SW/{idx:03d}/2026-27",
                name=f"{brand} {device}".strip() if brand else device,
                category_name="Network Security & Switching",
                quantity=qty,
                brand=brand,
                model_name=device,
                location="Server Rack",
                summary=summary,
            )

        # NETWORK ROUTER
        for idx, row in enumerate(sheet_rows(wb["NETWORK ROUTER"]), start=1):
            device = clean_str(row.get("Device")) or "Router"
            brand = normalize_brand(row.get("Company"))
            qty = int(row.get("Total Number") or 1)
            self._upsert_bulk_asset(
                tracking_id=f"LC/NET/RTR/{idx:03d}/2026-27",
                name=device,
                category_name="Routers & Wi-Fi",
                quantity=qty,
                brand=brand,
                model_name=device,
                location="Server Rack",
                summary=summary,
            )

        # Wifi Access Point
        for idx, row in enumerate(sheet_rows(wb["Wifi Access Point"]), start=1):
            device = clean_str(row.get("Device")) or "Wifi Access Point"
            brand = normalize_brand(row.get("Company"))
            qty = int(row.get("Total Number") or 1)
            self._upsert_bulk_asset(
                tracking_id=f"LC/NET/AP/{idx:03d}/2026-27",
                name=f"{brand} {device}".strip() if brand else device,
                category_name="Routers & Wi-Fi",
                quantity=qty,
                brand=brand,
                model_name=device,
                location="Leapcodes Office",
                summary=summary,
            )

        # CCTV
        for idx, row in enumerate(sheet_rows(wb["CCTV"]), start=1):
            device = clean_str(row.get("Device")) or "CCTV"
            brand = normalize_brand(row.get("Company"))
            qty = int(row.get("Total Number") or 1)
            location = "Server Rack" if "dvr" in device.lower() else "Leapcodes Office"
            self._upsert_bulk_asset(
                tracking_id=f"LC/CCTV/{idx:03d}/2026-27",
                name=f"{brand} {device}".strip() if brand else device,
                category_name="CCTV & Surveillance",
                quantity=qty,
                brand=brand,
                model_name=device,
                location=location,
                summary=summary,
            )

    def _import_external_storage(self, ws, summary):
        rows = list(ws.iter_rows(values_only=True))
        if not rows:
            return

        left_seq = 0
        right_seq = 0
        right_header_seen = False

        for row in rows[1:]:
            # Left table: cols 0 (Device), 1 (Company), 2 (Number)
            l_dev = clean_str(row[0] if len(row) > 0 else None)
            l_comp = clean_str(row[1] if len(row) > 1 else None)
            l_num = clean_str(row[2] if len(row) > 2 else None)
            if l_dev and l_dev.lower() != "device":
                left_seq += 1
                qty = int(float(l_num)) if l_num else 1
                brand = normalize_brand(l_comp)
                dept = None
                if "arrivago" in l_dev.lower():
                    dept = self._get_department("Arrivago", summary)
                elif "infra" in l_dev.lower():
                    dept = self._get_department("Infra", summary)
                name = f"{brand} {l_dev}".strip() if brand else l_dev
                self._upsert_bulk_asset(
                    tracking_id=f"LC/EXT/L{left_seq:02d}/2026-27",
                    name=name,
                    category_name="External Storage",
                    quantity=qty,
                    brand=brand,
                    model_name=l_dev,
                    department=dept,
                    location="Leapcodes Office",
                    summary=summary,
                )

            # Right table: cols 7 (Device), 8 (Company), 9 (Number)
            r_dev = clean_str(row[7] if len(row) > 7 else None)
            r_comp = clean_str(row[8] if len(row) > 8 else None)
            r_num = clean_str(row[9] if len(row) > 9 else None)
            if r_dev.lower() == "device":
                right_header_seen = True
                continue
            if right_header_seen and r_dev:
                right_seq += 1
                qty = int(float(r_num)) if r_num else 1
                brand = normalize_brand(r_dev)
                if "toshiba" in r_dev.lower():
                    brand = "Toshiba"
                model = r_comp or r_dev
                name = f"{r_dev} {r_comp}".strip() if r_comp else r_dev
                self._upsert_bulk_asset(
                    tracking_id=f"LC/EXT/R{right_seq:02d}/2026-27",
                    name=name,
                    category_name="External Storage",
                    quantity=qty,
                    brand=brand,
                    model_name=model,
                    location="Leapcodes Office",
                    summary=summary,
                )

    def _sync_category_owners(self, summary):
        """Sync AssetCategory.assigned_to_employee when a category has one exclusive owner."""
        for cat in self.categories.values():
            if cat.assigned_to_employee_id:
                continue
            category_assets = Asset.objects.entire().filter(asset_category_id=cat)
            if not category_assets.exists() or category_assets.filter(owner__isnull=True).exists():
                continue
            owner_ids = list(
                category_assets.values_list("owner_id", flat=True).distinct()
            )
            if len(owner_ids) == 1:
                cat.assigned_to_employee_id = owner_ids[0]
                cat.save(update_fields=["assigned_to_employee"])
                summary["category_owners_synced"] += 1

    def _print_summary(self, summary, dry_run, path):
        mode = "DRY RUN (ROLLED BACK)" if dry_run else "LIVE IMPORT"
        self.stdout.write("")
        self.stdout.write("=" * 64)
        self.stdout.write(f"Leapcodes Asset Import Summary [{mode}]")
        self.stdout.write(f"Source File            : {path}")
        self.stdout.write("-" * 64)
        self.stdout.write(f"Categories created     : {summary['categories_created']}")
        self.stdout.write(f"Category owners synced : {summary['category_owners_synced']}")
        self.stdout.write(f"Departments created    : {summary['departments_created']}")
        self.stdout.write(f"Assets created         : {summary['assets_created']}")
        self.stdout.write(f"Assets updated         : {summary['assets_updated']}")
        self.stdout.write(f"Assigned to employees  : {summary['assigned']}")
        self.stdout.write(f"Unassigned / stock     : {summary['unassigned_stock']}")
        self.stdout.write(f"Facility/stock units   : {summary['bulk_units']}")
        self.stdout.write(f"Serial conflicts       : {len(summary['conflicts'])}")
        self.stdout.write(f"Unmatched user names   : {len(summary['unmatched_users'])}")
        if summary["conflicts"]:
            self.stdout.write("-" * 64)
            self.stdout.write("Conflicts Requiring Manual Verification:")
            for conflict in summary["conflicts"]:
                self.stdout.write(f"  - {conflict}")
        if summary["unmatched_users"]:
            self.stdout.write("-" * 64)
            self.stdout.write("Unmatched Users (imported as Available stock):")
            self.stdout.write("  " + ", ".join(sorted(summary["unmatched_users"])))
        self.stdout.write("=" * 64)
