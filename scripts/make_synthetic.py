"""Generate synthetic invoice PDFs + ground-truth manifest for the clean benchmark.

Usage: python -m scripts.make_synthetic --count 100 --out data/synthetic
"""
import argparse
import json
import random
from pathlib import Path

from reportlab.lib.pagesizes import A4
from reportlab.pdfgen import canvas

VENDORS = [
    "Northwind Traders Pvt Ltd", "Acme Industrial Supplies", "Bluepeak Office Solutions",
    "Sunrise Electricals", "Cobalt Logistics LLP", "Vertex Software Services",
    "Harbor Point Stationery", "Silverline Components", "Kestrel Facility Services",
    "Meridian Paper Co", "Aurora Print House", "Greenfield Hardware",
]
ITEMS = [
    ("A4 Copier Paper 500 sheets", 310.0), ("Printer Toner Cartridge", 2450.0), ("LED Panel Light 24W", 890.0),
    ("Ergonomic Chair", 7450.0), ("USB-C Docking Station", 5200.0), ("Steel Shelving Unit", 4300.0),
    ("CAT6 Network Cable 305m", 6100.0), ("Whiteboard Marker Pack", 240.0), ("Hand Sanitizer 5L", 1150.0),
    ("Thermal Receipt Roll", 95.0), ("Laptop Stand Aluminium", 1650.0), ("Surge Protector 6A", 720.0),
    ("Cleaning Cloth Bundle", 180.0), ("Packing Tape 6-pack", 330.0), ("Label Printer", 8900.0),
]
CURRENCIES = [("INR", 1.0), ("USD", 1.0), ("INR", 1.0), ("INR", 1.0)]


def generate(count: int, out_dir: Path, seed: int = 42) -> list[dict]:
    rng = random.Random(seed)
    out_dir.mkdir(parents=True, exist_ok=True)
    manifest: list[dict] = []
    for i in range(count):
        vendor = rng.choice(VENDORS)
        currency, _ = rng.choice(CURRENCIES)
        year = rng.choice([2024, 2025, 2026])
        month, day = rng.randint(1, 12), rng.randint(1, 28)
        inv_date = f"{year:04d}-{month:02d}-{day:02d}"
        inv_no = f"INV-{year}-{1000 + i}"
        n_items = rng.randint(1, 5)
        chosen = rng.sample(ITEMS, n_items)
        items = []
        for desc, base in chosen:
            qty = rng.randint(1, 6)
            unit = round(base * rng.uniform(0.9, 1.15), 2)
            amount = round(qty * unit, 2)
            items.append({"description": desc, "quantity": qty, "unit_price": unit, "amount": amount})
        subtotal = round(sum(it["amount"] for it in items), 2)
        discount = round(subtotal * rng.choice([0.0, 0.0, 0.05]), 2)
        taxable = round(subtotal - discount, 2)
        tax_rate = rng.choice([0.0, 0.05, 0.12, 0.18])
        tax = round(taxable * tax_rate, 2)
        total = round(taxable + tax, 2)
        expected = {
            "vendor_name": vendor, "invoice_number": inv_no, "invoice_date": inv_date, "currency": currency,
            "line_items": items, "subtotal": subtotal, "tax": tax, "discount": discount, "total": total,
        }

        path = out_dir / f"invoice_{i:04d}.pdf"
        c = canvas.Canvas(str(path), pagesize=A4)
        width, height = A4
        y = height - 70
        c.setFont("Helvetica-Bold", 18)
        c.drawString(60, y, vendor)
        y -= 28
        c.setFont("Helvetica", 11)
        c.drawString(60, y, "TAX INVOICE")
        y -= 22
        c.drawString(60, y, f"Invoice No: {inv_no}")
        c.drawString(330, y, f"Invoice Date: {inv_date}")
        y -= 18
        c.drawString(60, y, f"Currency: {currency}")
        y -= 34
        c.setFont("Helvetica-Bold", 11)
        c.drawString(60, y, "Description")
        c.drawRightString(430, y, "Qty")
        c.drawRightString(510, y, "Unit Price")
        c.drawRightString(570, y, "Amount")
        y -= 8
        c.line(60, y, 570, y)
        y -= 20
        c.setFont("Helvetica", 11)
        for it in items:
            c.drawString(60, y, it["description"])
            c.drawRightString(430, y, str(it["quantity"]))
            c.drawRightString(510, y, f"{it['unit_price']:,.2f}")
            c.drawRightString(570, y, f"{it['amount']:,.2f}")
            y -= 20
        y -= 6
        c.line(330, y, 570, y)
        y -= 20
        for label, value in (("Subtotal", subtotal), ("Discount", discount), ("Tax", tax), ("TOTAL", total)):
            c.setFont("Helvetica-Bold" if label == "TOTAL" else "Helvetica", 11)
            c.drawString(380, y, label)
            c.drawRightString(570, y, f"{value:,.2f}")
            y -= 19
        c.setFont("Helvetica", 9)
        c.drawString(60, 70, "This is a synthetic invoice generated for software evaluation. No real transaction is represented.")
        c.save()
        manifest.append({"index": i, "file": path.name, "expected": expected})

    (out_dir / "manifest.json").write_text(json.dumps(manifest, indent=1), encoding="utf-8")
    return manifest


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--count", type=int, default=100)
    parser.add_argument("--out", type=Path, default=Path("data/synthetic"))
    parser.add_argument("--seed", type=int, default=42)
    args = parser.parse_args()
    manifest = generate(args.count, args.out, args.seed)
    print(f"generated {len(manifest)} synthetic invoices in {args.out}")


if __name__ == "__main__":
    main()
