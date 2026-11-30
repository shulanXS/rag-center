"""Compare approved facts in fixed synthetic imports. Optional Docling runs in a separate venv."""

import argparse
import asyncio
import json
import os
import re
from pathlib import Path

from app.policy.imports import parse_source

ROOT = Path(__file__).resolve().parents[1]
DATA = ROOT / "eval/fixtures/policy_sources"
GOLD = {
    "travel.pdf": ["Region EUR/night", "North 65", "South 90", "Exception: prior HR approval"],
    "leave.docx": [
        "Leave allowance (days)",
        "Staff 8",
        "Contractor 3",
        "Exception: unpaid leave requires approval",
    ],
}
DOCLING = """from docling.document_converter import DocumentConverter,NativePdfFormatOption
from docling.datamodel.base_models import InputFormat
import sys
converter=DocumentConverter(allowed_formats=[InputFormat.PDF,InputFormat.DOCX],format_options={InputFormat.PDF:NativePdfFormatOption()})
print(converter.convert(sys.argv[1]).document.export_to_markdown())
"""


def score(text, labels):
    normalized = re.sub(r"[|*#\s]+", " ", text).strip()
    return {label: label in normalized for label in labels}


async def assess(external=None):
    results = {}
    for name, labels in GOLD.items():
        path = DATA / name
        parsed = await parse_source(name, path.read_bytes())
        results[name] = {"current": score("\n".join(s.text for s in parsed), labels)}
        if external:
            proc = await asyncio.create_subprocess_exec(
                external,
                "-c",
                DOCLING,
                str(path),
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
                env={**os.environ, "HF_HUB_OFFLINE": "1"},
            )
            out, err = await proc.communicate()
            if proc.returncode:
                raise RuntimeError(err.decode(errors="replace")[-1000:])
            results[name]["docling_model_free"] = score(out.decode(), labels)
    report = ROOT / "eval/reports/policy-pilot/parsers.json"
    report.parent.mkdir(parents=True, exist_ok=True)
    report.write_text(json.dumps(results, indent=2) + "\n")
    print(json.dumps(results))
    if not all(all(r["current"].values()) for r in results.values()):
        raise SystemExit(1)


if __name__ == "__main__":
    cli = argparse.ArgumentParser()
    cli.add_argument("--docling-python")
    asyncio.run(assess(cli.parse_args().docling_python))
