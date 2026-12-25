"""Download a subset of CORD receipts for the benchmark.

CORD (Consolidated Receipt Dataset) by Clova AI Research, NAVER Corp. is licensed
CC BY 4.0 - https://github.com/clovaai/cord . We fetch validation split rows through
the Hugging Face datasets-server so we do not need the full 15 GB dataset.

Usage: python -m scripts.fetch_cord --limit 150 --out data/cord
"""
import argparse
import json
import time
from pathlib import Path

import httpx

ROWS_URL = "https://datasets-server.huggingface.co/rows"
DATASET = "naver-clova-ix/cord-v2"
PAGE = 50


def fetch(limit: int, out_dir: Path, split: str = "validation", offset: int = 0, timeout: float = 60.0) -> int:
    out_dir.mkdir(parents=True, exist_ok=True)
    manifest_path = out_dir / "manifest.jsonl"
    existing: list[dict] = []
    if manifest_path.exists():
        existing = [json.loads(line) for line in manifest_path.read_text(encoding="utf-8").splitlines() if line.strip()]
    have = {m["index"] for m in existing}

    with httpx.Client(timeout=timeout, follow_redirects=True) as client:
        for start in range(offset, offset + limit, PAGE):
            length = min(PAGE, offset + limit - start)
            response = client.get(ROWS_URL, params={"dataset": DATASET, "config": "default", "split": split, "offset": start, "length": length})
            response.raise_for_status()
            rows = response.json()["rows"]
            if not rows:
                break
            for item in rows:
                idx = int(item["row_idx"])
                if idx in have:
                    continue
                row = item["row"]
                image_name = f"{idx:04d}.jpg"
                image_path = out_dir / image_name
                if not image_path.exists():
                    img = client.get(row["image"]["src"])
                    img.raise_for_status()
                    image_path.write_bytes(img.content)
                gt_path = out_dir / f"{idx:04d}.json"
                gt_path.write_text(row["ground_truth"], encoding="utf-8")
                entry = {"index": idx, "image": image_name, "gt": gt_path.name, "width": row["image"].get("width"), "height": row["image"].get("height")}
                existing.append(entry)
                have.add(idx)
            manifest_path.write_text("\n".join(json.dumps(m) for m in existing) + "\n", encoding="utf-8")
            print(f"downloaded {len(existing)} receipts (last row {rows[-1]['row_idx']})")
            if len(rows) < length:
                break
            time.sleep(0.5)
    (out_dir / "README.md").write_text(
        "# CORD sample\n\nSubset of the CORD validation split (receipts, images + `gt_parse` JSON) downloaded from\n"
        "https://huggingface.co/datasets/naver-clova-ix/cord-v2 .\n\n"
        "CORD: A Consolidated Receipt Dataset for Post-OCR Parsing, Park et al. (2019), Clova AI Research, NAVER Corp.\n"
        "License: CC BY 4.0 (https://github.com/clovaai/cord). Images are not committed to this repository.\n",
        encoding="utf-8",
    )
    return len(existing)


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--limit", type=int, default=150)
    parser.add_argument("--offset", type=int, default=0)
    parser.add_argument("--split", default="validation")
    parser.add_argument("--out", type=Path, default=Path("data/cord"))
    args = parser.parse_args()
    total = fetch(args.limit, args.out, args.split, args.offset)
    print(f"done: {total} receipts in {args.out}")


if __name__ == "__main__":
    main()
