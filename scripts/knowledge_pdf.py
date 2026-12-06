"""Convert born-digital PDF pages into citable text and table regions."""

import re

import pdfplumber


def box(values):
    return [round(float(v), 2) for v in values]


def bounds(parts):
    return box(
        (
            min(b[0] for b in parts),
            min(b[1] for b in parts),
            max(b[2] for b in parts),
            max(b[3] for b in parts),
        )
    )


def page_spans(page, *, tables=None):
    if tables is None:
        tables = page.find_tables()
    records = []
    # Split two-column line joins at a physical gutter before treating text as a quotation.
    lines = []
    for line in page.extract_text_lines(return_chars=True):
        chars = line["chars"]
        cuts = [i for i in range(1, len(chars)) if chars[i]["x0"] - chars[i - 1]["x1"] > 30]
        if not cuts:
            lines.append(line)
            continue
        for start, end in zip([0, *cuts], [*cuts, len(chars)], strict=True):
            group = chars[start:end]
            area = bounds([[c[k] for k in ("x0", "top", "x1", "bottom")] for c in group])
            text = pdfplumber.utils.extract_text(group)
            lines.append(dict(zip(("x0", "top", "x1", "bottom"), area, strict=True), text=text))
    for line in lines:
        area = box([line[k] for k in ("x0", "top", "x1", "bottom")])
        if any(
            t.bbox[1] <= (area[1] + area[3]) / 2 <= t.bbox[3]
            and t.bbox[0] <= (area[0] + area[2]) / 2 <= t.bbox[2]
            for t in tables
        ):
            continue
        records.append({"text": line["text"], "bbox": area})
    for table in tables:
        matrix = table.extract()
        if len(matrix) < 2 or not all(cell and cell.strip() for cell in matrix[0]):
            raise ValueError(f"Unresolved table header on PDF page {page.page_number}")
        headers = [cell.replace("\n", " ") for cell in matrix[0]]
        notes = [
            r
            for r in records
            if 0 <= r["bbox"][1] - table.bbox[3] < 24
            and re.match(r"^(?:note\b|\*|†|‡)", r["text"], re.IGNORECASE)
        ]
        for n, cells in enumerate(matrix[1:], 1):
            values = [
                (h, (v or "").replace("\n", " ").strip())
                for h, v in zip(headers, cells, strict=True)
            ]
            if not any(v for _, v in values):
                continue
            records.append(
                {
                    "text": " | ".join(f"{h}: {v}" for h, v in values if v)
                    + "".join("\n" + r["text"] for r in notes),
                    "bbox": box(table.rows[n].bbox),
                    "table": {
                        "row": n,
                        "headers": headers,
                        "cells": [box(c) if c else None for c in table.rows[n].cells],
                        "header_bbox": box(table.rows[0].bbox),
                        "notes": [r["bbox"] for r in notes],
                    },
                }
            )
    ordered = sorted(records, key=lambda r: (r["bbox"][1], r["bbox"][0]))
    paragraphs = []
    for record in ordered:
        prior = paragraphs[-1] if paragraphs else None
        if (
            prior
            and "table" not in prior
            and "table" not in record
            and 0 <= record["bbox"][1] - prior["bbox"][3] <= 5
            and abs(prior["bbox"][0] - record["bbox"][0]) <= 18
            and not re.search(r"[.!?:]$", prior["text"])
            and not re.match(r"^(?:\(?\d+[.)]|[a-z]\.|[●•])\s", record["text"])
            and len(prior["text"]) + len(record["text"]) < 480
        ):
            prior["text"] += " " + record["text"]
            prior["bbox"] = bounds([prior["bbox"], record["bbox"]])
        else:
            paragraphs.append(dict(record))
    return paragraphs


def pdf_chunks(path, title, sha, count_tokens, budget=448):
    with pdfplumber.open(path) as pdf:
        preceding = None
        for page in pdf.pages:
            tables = sorted(page.find_tables(), key=lambda t: t.bbox[1])
            if preceding and tables and tables[0].bbox[1] < page.height * 0.15:
                previous_edges, previous_header = preceding
                first = tables[0]
                edges = [cell[0] for cell in first.rows[0].cells if cell is not None]
                aligned = len(edges) == len(previous_edges) and all(
                    abs(x - y) < 3 for x, y in zip(edges, previous_edges, strict=True)
                )
                if aligned and first.extract()[0] != previous_header:
                    raise ValueError(
                        f"Unverified continuation header on PDF page {page.page_number}"
                    )
            preceding = None
            if tables and tables[-1].bbox[3] > page.height * 0.85:
                last = tables[-1]
                preceding = (
                    [cell[0] for cell in last.rows[0].cells if cell is not None],
                    last.extract()[0],
                )
            spans = page_spans(page, tables=tables)
            if not spans:
                if page.images:
                    raise ValueError(f"No citable text on PDF page {page.page_number}")
                continue
            heading = f"{title} · p. {page.page_number}"

            def chunk(group, page=page, heading=heading):
                body = "\n".join(s["text"] for s in group)
                return {
                    "first": None,
                    "last": None,
                    "heading": heading,
                    "text": body,
                    "retrieval_text": heading + "\n" + body,
                    "locator": {
                        "kind": "pdf",
                        "page": page.page_number,
                        "size": box([page.width, page.height]),
                        "sha256": sha,
                        "spans": group,
                    },
                }

            group = []
            for span in spans:
                if count_tokens(chunk([span])["retrieval_text"]) > budget:
                    raise ValueError(f"Oversized evidence region on PDF page {page.page_number}")
                if group and count_tokens(chunk(group + [span])["retrieval_text"]) > budget:
                    yield chunk(group)
                    group = []
                group.append(span)
            if group:
                yield chunk(group)
            page.close()
