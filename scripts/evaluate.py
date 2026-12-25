"""Benchmark invoice extraction against CORD receipts or the synthetic clean-invoice set.

Examples:
    python -m scripts.evaluate --dataset synthetic --limit 100 --out docs/results/synthetic_eval.json
    python -m scripts.evaluate --dataset cord --limit 100 --out docs/results/cord_eval.json

Uses the same `process_document` pipeline as the Celery worker (OCR -> LLM -> Pydantic -> checks).
With LLM_PROVIDER=mock it runs fully offline with the regex baseline.
"""
from __future__ import annotations

import argparse
import json
import re
import statistics
import time
import unicodedata
from collections import Counter
from datetime import datetime, timezone
from pathlib import Path

from app.config import get_settings
from app.extraction import heuristic_extract
from app.schemas import ExtractedInvoice
from app.service import PipelineFailure, process_document


def parse_number(value) -> float | None:
    if value is None:
        return None
    if isinstance(value, (int, float)):
        return float(value)
    s = re.sub(r"[^0-9.\-]", "", str(value))
    if not s or s in {"-", ".", "-."}:
        return None
    try:
        return float(s)
    except ValueError:
        return None


def normalize_text(value: str | None) -> str:
    if not value:
        return ""
    s = unicodedata.normalize("NFKC", str(value)).casefold()
    return re.sub(r"[^\w]", "", s, flags=re.UNICODE)


def multiset_f1(pred: list, gold: list, key=lambda x: x) -> float:
    if not pred and not gold:
        return 1.0
    if not pred or not gold:
        return 0.0
    p, g = Counter(key(x) for x in pred), Counter(key(x) for x in gold)
    matches = sum((p & g).values())
    precision = matches / len(pred)
    recall = matches / len(gold)
    return round(2 * precision * recall / (precision + recall), 4) if matches else 0.0


def is_close(a: float | None, b: float | None, tol: float = 0.01) -> bool:
    if a is None or b is None:
        return a is None and b is None
    return abs(float(a) - float(b)) <= tol + 1e-9


# ------------------------------------------------------------------ CORD
def cord_ground_truth(gt_json_path: Path) -> dict:
    data = json.loads(gt_json_path.read_text(encoding="utf-8"))
    gt = data.get("gt_parse", data)
    menu = gt.get("menu") or []
    if isinstance(menu, dict):
        menu = [menu]
    items = []
    for entry in menu:
        if not isinstance(entry, dict):
            continue
        items.append(
            {
                "description": str(entry.get("nm") or entry.get("name") or ""),
                "price": parse_number(entry.get("price") or entry.get("unit_price") or entry.get("amount")),
                "quantity": parse_number(entry.get("cnt")) or 1.0,
            }
        )
    total_block = gt.get("total") or {}
    total = None
    if isinstance(total_block, dict):
        total = parse_number(total_block.get("total_price") or total_block.get("cashprice") or total_block.get("creditprice"))
    else:
        total = parse_number(total_block)
    return {
        "items": items,
        "total": total,
        "currency": "KRW",
        "vendor_name": None, "invoice_date": None, "invoice_number": None, "subtotal": None, "tax": None, "discount": None,
    }


def load_cord_samples(root: Path, limit: int) -> list[dict]:
    samples = []
    for line in (root / "manifest.jsonl").read_text(encoding="utf-8").splitlines():
        if not line.strip():
            continue
        entry = json.loads(line)
        gt = cord_ground_truth(root / entry["gt"])
        samples.append(
            {
                "id": f"cord-{entry['index']:04d}",
                "data": (root / entry["image"]).read_bytes(),
                "filename": entry["image"],
                "content_type": "image/jpeg",
                "expected": gt,
                "kind": "cord",
            }
        )
        if len(samples) >= limit:
            break
    return samples


def load_synthetic_samples(root: Path, limit: int) -> list[dict]:
    manifest = json.loads((root / "manifest.json").read_text(encoding="utf-8"))
    samples = []
    for entry in manifest[:limit]:
        samples.append(
            {
                "id": f"synthetic-{entry['index']:04d}",
                "data": (root / entry["file"]).read_bytes(),
                "filename": entry["file"],
                "content_type": "application/pdf",
                "expected": entry["expected"],
                "kind": "synthetic",
            }
        )
    return samples


# ------------------------------------------------------------------ scoring
def score_receipt(ext: ExtractedInvoice, expected: dict, kind: str) -> dict:
    pred_total = ext.total
    total_ok = is_close(pred_total, expected.get("total"), tol=0.01)
    total_present = expected.get("total") is not None
    currency_ok = (ext.currency or "").upper() == (expected.get("currency") or "").upper() if expected.get("currency") else None

    pred_items = ext.line_items
    gold_items = expected.get("items") if expected.get("items") is not None else expected.get("line_items", [])
    item_count_ok = len(pred_items) == len(gold_items)
    pred_prices = [round(float(it.unit_price if it.unit_price is not None else it.amount), 2) for it in pred_items]
    gold_prices = [
        round(float(it["price"] if it.get("price") is not None else it.get("unit_price")), 2)
        for it in gold_items
        if (it.get("price") if it.get("price") is not None else it.get("unit_price")) is not None
    ]
    price_f1 = multiset_f1(pred_prices, gold_prices)
    pred_descs = [normalize_text(it.description) for it in pred_items if normalize_text(it.description)]
    gold_descs = [normalize_text(it["description"]) for it in gold_items if normalize_text(it["description"])]
    desc_f1 = multiset_f1(pred_descs, gold_descs)

    components = [float(item_count_ok), price_f1, desc_f1]
    if total_present:
        components.append(float(total_ok))
    if currency_ok is not None:
        components.append(float(currency_ok))

    extras: dict = {}
    if kind == "synthetic":
        extras["vendor_ok"] = normalize_text(ext.vendor_name) == normalize_text(expected.get("vendor_name"))
        extras["invoice_number_ok"] = normalize_text(ext.invoice_number) == normalize_text(expected.get("invoice_number"))
        extras["invoice_date_ok"] = (ext.invoice_date or "") == (expected.get("invoice_date") or "")
        for fld in ("subtotal", "tax", "discount"):
            extras[f"{fld}_ok"] = is_close(getattr(ext, fld), expected.get(fld), tol=0.01)
        components += [float(v) for v in extras.values()]

    return {
        "total_ok": bool(total_ok) if total_present else None,
        "currency_ok": currency_ok,
        "item_count_ok": item_count_ok,
        "item_price_f1": price_f1,
        "item_description_f1": desc_f1,
        "field_accuracy": round(sum(components) / len(components), 4),
        "extras": extras,
        "n_expected_items": len(gold_items),
        "n_predicted_items": len(pred_items),
    }


def evaluate(samples: list[dict], dataset: str, limit: int, provider: str, model: str) -> dict:
    records = []
    started_all = time.perf_counter()
    for i, sample in enumerate(samples, 1):
        expected = sample["expected"]
        record = {"id": sample["id"]}
        t0 = time.perf_counter()
        try:
            result = process_document(sample["data"], sample["content_type"], sample["filename"])
        except PipelineFailure as exc:
            record.update({"ok": False, "error_code": exc.code, "error": exc.message, "latency_ms": int((time.perf_counter() - t0) * 1000)})
            records.append(record)
            print(f"[{i}/{len(samples)}] {sample['id']}: FAILED {exc.code}")
            continue
        except Exception as exc:  # network retries exhausted etc.
            record.update({"ok": False, "error_code": "exception", "error": str(exc)[:300], "latency_ms": int((time.perf_counter() - t0) * 1000)})
            records.append(record)
            print(f"[{i}/{len(samples)}] {sample['id']}: ERROR {exc}")
            continue
        score = score_receipt(result.extraction, expected, sample["kind"])
        record.update(
            {
                "ok": True,
                "latency_ms": int((time.perf_counter() - t0) * 1000),
                "ocr_confidence": result.ocr.mean_confidence,
                "needs_review": result.report.needs_review,
                "flagged_fields": result.report.flagged_fields,
                "checks_failed": [c.code for c in result.report.checks if not c.passed],
                "arith_total_passed": next((c.passed for c in result.report.checks if c.code == "total_adds_up"), None),
                "predicted": {
                    "total": result.extraction.total, "currency": result.extraction.currency,
                    "vendor_name": result.extraction.vendor_name, "invoice_date": result.extraction.invoice_date,
                    "n_items": len(result.extraction.line_items),
                },
                **score,
            }
        )
        records.append(record)
        print(
            f"[{i}/{len(samples)}] {sample['id']}: acc={score['field_accuracy']:.2f} total_ok={score['total_ok']} "
            f"items={score['n_predicted_items']}/{score['n_expected_items']} ocr={result.ocr.mean_confidence:.1f} "
            f"flags={','.join(result.report.flagged_fields) or '-'}"
        )

    good = [r for r in records if r["ok"]]
    n = len(samples)

    def mean_of(key: str, rows=good) -> float | None:
        vals = [r.get(key) for r in rows if r.get(key) is not None]
        return round(statistics.mean(vals), 4) if vals else None

    latencies = sorted(r["latency_ms"] for r in good)
    summary = {
        "n_receipts": n,
        "n_completed": len(good),
        "schema_valid_rate": round(len(good) / n, 4) if n else 0.0,
        "field_accuracy": mean_of("field_accuracy"),
        "total_accuracy": mean_of("total_ok"),
        "currency_accuracy": mean_of("currency_ok"),
        "item_count_accuracy": mean_of("item_count_ok"),
        "item_price_f1": mean_of("item_price_f1"),
        "item_description_f1": mean_of("item_description_f1"),
        "needs_review_rate": round(statistics.mean([1.0 if r["needs_review"] else 0.0 for r in good]), 4) if good else None,
        "arith_check_pass_rate": mean_of("arith_total_passed"),
        "mean_ocr_confidence": mean_of("ocr_confidence"),
        "latency_ms_mean": round(statistics.mean(latencies), 1) if latencies else None,
        "latency_ms_p50": round(statistics.median(latencies), 1) if latencies else None,
        "latency_ms_p95": round(latencies[max(0, int(0.95 * len(latencies)) - 1)], 1) if latencies else None,
    }
    if dataset == "synthetic":
        extras_keys = sorted({k for r in good for k in r["extras"]})
        summary["extras_accuracy"] = {k: round(statistics.mean([float(r["extras"][k]) for r in good]), 4) for k in extras_keys}
    return {
        "dataset": dataset,
        "limit": limit,
        "provider": provider,
        "model": model,
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "wall_seconds": round(time.perf_counter() - started_all, 1),
        "summary": summary,
        "receipts": records,
    }


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--dataset", choices=["cord", "synthetic"], required=True)
    parser.add_argument("--limit", type=int, default=100)
    parser.add_argument("--out", type=Path, required=True)
    parser.add_argument("--offline", action="store_true", help="Force the mock heuristic extractor (no LLM calls)")
    args = parser.parse_args()

    settings = get_settings()
    if args.offline:
        settings.llm_provider = "mock"
    provider = settings.llm_provider
    model = "mock-heuristic" if provider == "mock" else settings.llm_model

    if args.dataset == "cord":
        samples = load_cord_samples(Path("data/cord"), args.limit)
    else:
        samples = load_synthetic_samples(Path("data/synthetic"), args.limit)
    if not samples:
        raise SystemExit("No samples found. Run scripts.fetch_cord or scripts.make_synthetic first.")

    report = evaluate(samples, args.dataset, args.limit, provider, model)
    args.out.parent.mkdir(parents=True, exist_ok=True)
    args.out.write_text(json.dumps(report, indent=1, ensure_ascii=False), encoding="utf-8")
    print("\nSUMMARY")
    print(json.dumps(report["summary"], indent=2))
    print(f"wrote {args.out}")


if __name__ == "__main__":
    main()
