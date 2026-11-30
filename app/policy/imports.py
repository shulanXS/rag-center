"""Convert approved sources into reviewable chapters; keep bytes for authorized downloads."""

import io
import re
import zipfile
from pathlib import Path

from fastapi import HTTPException

from app.providers.parsers.registry import get_document_parser

from .catalog import Section


async def parse_source(name, data):
    if Path(name).name != name or len(name) > 200:
        raise HTTPException(422, "文件名无效")
    suffix = Path(name).suffix.lower()
    if suffix not in (".md", ".markdown", ".docx", ".pdf"):
        raise HTTPException(415)
    try:
        if suffix == ".docx":
            with zipfile.ZipFile(io.BytesIO(data)) as archive:
                if sum(x.file_size for x in archive.infolist()) > 32 * 1024 * 1024:
                    raise HTTPException(413)
        parsed = await get_document_parser(name).parse(data, filename=name)
        parts = []
        heading = name
        body = []

        def finish():
            content = "\n".join(body).strip()
            if content:
                if len(content) > 8000:
                    raise HTTPException(422, "章节过长，请由负责人拆分原文并复核")
                parts.append(Section(heading=heading, text=content))

        for line in parsed.content.splitlines():
            h = re.match(r"^#{1,6}\s+(.+)$", line)
            if h:
                finish()
                body = []
                heading = h[1]
            else:
                body.append(line)
        finish()
        if not parts or len(parts) > 40:
            raise HTTPException(422, "请人工复核原件、提供可定位的文本章节")
        if suffix == ".pdf" and len(parts) != parsed.metadata.get("page_count"):
            raise HTTPException(422, "存在无法提取正文的页，请人工复核")
        return parts
    except HTTPException:
        raise
    except Exception as exc:
        raise HTTPException(422, "文档无法可靠解析，请人工复核") from exc
