"""Local OCR for public announcement PDFs. Input and recognition results stay on this host."""
import json
import math
import os
import platform
import re
import subprocess
import sys
import tempfile
import time
from pathlib import Path

from .storage import digest, now

MAX_SCAN_PAGES = 24
MAX_PDF_BYTES = 20_000_000
DOCUMENT_TIMEOUT = 90
PAGE_TIMEOUT = 18


def recognition_version():
    """Invalidate local page verdicts on extractor, renderer, PDF parser or OS changes."""
    import pypdf
    module = Path(__file__)
    helper = module.with_name('macos_pdf_ocr.js')
    renderer = digest(helper.read_bytes()) if helper.is_file() else 'unavailable'
    return digest('|'.join((digest(module.read_bytes()), renderer,
                            pypdf.__version__, sys.platform, platform.version())))


class LowConfidence(ValueError):
    def __init__(self, page, reason):
        self.page = page
        super().__init__(f"第{page}页OCR{reason}，需核验原件")


def extract_announcement(store, raw, extractor):
    """Revalidate the download every time. Only a deterministic page failure is reusable."""
    prefix = f'ocr:low:{digest(raw)}:{recognition_version()}:'
    cached = store.db.execute("SELECT value FROM service_state WHERE key GLOB ? LIMIT 1",
                              (prefix + '*',)).fetchone()
    if cached:
        raise ValueError(json.loads(cached[0])['reason'] + '（原件和识别版本未变，保留待人工核验）')
    try:
        return extractor(raw, allow_ocr=True)
    except LowConfidence as exc:
        # No recognized content is saved. Never reuse timeouts or renderer/network errors.
        with store.db:
            store.db.execute("INSERT OR REPLACE INTO service_state(key,value) VALUES(?,?)",
                             (prefix + str(exc.page), json.dumps({'reason': str(exc), 'at': now()}, ensure_ascii=False)))
        raise


class ExtractedPages(list):
    def __init__(self, pages, quality):
        super().__init__(pages)
        self.quality = quality


# Only a terminal page's native, explicit declaration may establish this exception.
_SIGNATURE_PAGE = re.compile(
    r"^[0-9./-]{0,20}[（(]本页无正文[，,]为《[^《》]{4,180}》之"
    r"(?:签章|盖章|签字盖章|签字签章|签字)页[）)]"
)


def meaningful(text):
    return ''.join(ch for ch in text if ch.isalnum())


def checked_text(lines, page):
    if not isinstance(lines, list) or not 0 < len(lines) <= 1000:
        raise ValueError(f"第{page}页OCR未取得可信正文")
    result = []
    weighted = 0.0
    total = 0
    for line in lines:
        if not isinstance(line, list) or len(line) != 2:
            raise ValueError("OCR行结构异常")
        text, confidence = line
        if not isinstance(text, str) or len(text) > 4096 or type(confidence) not in (int, float):
            raise ValueError("OCR文字或置信度异常")
        if not math.isfinite(confidence) or not 0 <= confidence <= 1:
            raise ValueError("OCR置信度异常")
        count = len(meaningful(text))
        if count and confidence < 0.65:
            raise LowConfidence(page, "含低置信文字")
        if text.strip():
            result.append(text.strip())
        total += count
        weighted += confidence * count
    body = '\n'.join(result)
    letters = {ch.casefold() for ch in body if ch.isalpha()}
    if total < 12 or len(letters) < 4 or weighted / total < 0.85:
        raise LowConfidence(page, "内容或置信度不足")
    return body


def recognize_pages(raw, numbers):
    if len(raw) > MAX_PDF_BYTES or not 0 < len(numbers) <= MAX_SCAN_PAGES:
        raise ValueError("扫描件超过单份OCR容量或页数预算，需分批核验")
    if sys.platform != "darwin":
        raise ValueError("PDF文字不足，需OCR；当前系统无本机中文识别后端")
    helper = Path(__file__).with_name("macos_pdf_ocr.js")
    deadline = time.monotonic() + DOCUMENT_TIMEOUT
    texts = {}
    # Each page has a separate short-lived renderer so rendering memory cannot
    # accumulate across a long scan. A single failure rejects the whole document.
    with tempfile.TemporaryDirectory(prefix="ashare-ocr-") as temp:
        path = Path(temp) / "announcement.pdf"
        with path.open("xb") as pdf:
            os.fchmod(pdf.fileno(), 0o600)
            pdf.write(raw)
        for number in numbers:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise ValueError("本机PDF OCR超过单份文档时限")
            try:
                proc = subprocess.run(
                    ["/usr/bin/osascript", "-l", "JavaScript", str(helper), str(path), str(number)],
                    stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                    timeout=min(PAGE_TIMEOUT, remaining), check=True,
                )
                if len(proc.stdout) > 1_000_000:
                    raise ValueError("OCR返回超过容量")
                response = json.loads(proc.stdout)
                if not isinstance(response, dict) or response.get("page") != number:
                    raise ValueError("OCR页码不匹配")
                texts[number] = checked_text(response.get("lines"), number)
            except subprocess.TimeoutExpired as exc:
                raise ValueError(f"第{number}页本机OCR超时，保留待核验") from exc
            except (OSError, subprocess.CalledProcessError) as exc:
                raise ValueError(f"第{number}页本机OCR引擎或渲染失败，保留待核验") from exc
            except (UnicodeError, json.JSONDecodeError) as exc:
                raise ValueError(f"第{number}页本机OCR返回无效，保留待核验") from exc
    return texts


def _visuals(content, resources, pdf, scale=1.0, depth=0):
    """Measure actual image draws, including images inside Form XObjects."""
    from pypdf.generic import ContentStream
    if depth > 12:
        raise ValueError("PDF图像嵌套超限，需核验原件")
    if content is None:
        return 0.0, False
    objects = (resources.get("/XObject") if resources else None)
    objects = objects.get_object() if objects else {}
    stack, largest, ink = [], 0.0, False
    for args, operator in content.operations:
        if operator == b"q":
            stack.append(scale)
        elif operator == b"Q" and stack:
            scale = stack.pop()
        elif operator == b"cm":
            scale *= abs(float(args[0]) * float(args[3]) - float(args[1]) * float(args[2]))
        elif operator == b"INLINE IMAGE":
            largest = max(largest, scale)
        elif operator == b"Do" and args and args[0] in objects:
            obj = objects[args[0]].get_object()
            if obj.get("/Subtype") == "/Image":
                largest = max(largest, scale)
            elif obj.get("/Subtype") == "/Form":
                mat = obj.get("/Matrix", [1, 0, 0, 1, 0, 0])
                factor = abs(float(mat[0]) * float(mat[3]) - float(mat[1]) * float(mat[2]))
                nested = obj.get("/Resources")
                nested_area, nested_ink = _visuals(ContentStream(obj, pdf),
                    nested.get_object() if nested else resources, pdf, scale * factor, depth + 1)
                largest, ink = max(largest, nested_area), ink or nested_ink
        elif operator in (b"f", b"F", b"f*", b"sh", b"B", b"B*", b"b", b"b*"):
            ink = True
    return largest, ink


def _merge_native_and_ocr(number, native, ocr):
    original = meaningful(native).casefold()
    if not original:
        return ocr
    # A readable footer/header cannot attest to a scanned table on the same page.
    extra = [line for line in ocr.splitlines() if meaningful(line).casefold() not in original]
    added = "\n".join(extra)
    if len(meaningful(added)) < 12 or len({ch.casefold() for ch in added if ch.isalpha()}) < 4:
        raise ValueError(f"第{number}页OCR未取得独立于原文字层的可读图文，需核验原件")
    return native.rstrip() + "\n" + added


def announcement_pages(reader, raw):
    pages, scan = [], []
    for number, page in enumerate(reader.pages, 1):
        text = page.extract_text() or ""
        has_words = len({ch.casefold() for ch in text if ch.isalpha()}) >= 4
        area = abs(float(page.cropbox.width) * float(page.cropbox.height))
        resources = page.get("/Resources")
        image, painted = _visuals(page.get_contents(), resources.get_object() if resources else None, reader)
        # A substantial raster alongside even a long readable native paragraph may
        # hold the disclosure itself. Small logos on otherwise readable pages are ignored.
        if (area and image >= area * 0.25) or (not has_words and (image or painted)):
            scan.append(number)
        pages.append((number, text))
    declared = set()
    for n, text in reversed(pages):
        compact = "".join(text.split())
        if len(compact) > 400 or not _SIGNATURE_PAGE.match(compact):
            break
        declared.add(n)
    # Preserve readable body pages with a declared signature appendix. Do not
    # claim that the image of a seal, signature or handwritten date was read.
    signature_images = set(scan).intersection(declared)
    if not any(n not in declared and len({ch for ch in t if ch.isalpha()}) >= 4
               and len(meaningful(t)) >= 80 for n, t in pages):
        signature_images.clear()
    scan = [n for n in scan if n not in signature_images]
    if scan:
        replacements = recognize_pages(raw, scan)
        pages = [(n, _merge_native_and_ocr(n, t, replacements[n]) if n in replacements else t)
                 for n, t in pages]
    if (sum(len(meaningful(t)) for _, t in pages) < 80
            or len({ch.casefold() for _, t in pages for ch in t if ch.isalpha()}) < 4):
        raise ValueError("PDF文字不足，需OCR或人工核验；未视为已读")
    if scan or signature_images:
        quality = "pdf_local_ocr" if scan else "pdf_text"
        suffix = "_layout_and_signature_image_unverified" if signature_images else "_layout_unverified"
        return ExtractedPages(pages, quality + suffix)
    return pages
