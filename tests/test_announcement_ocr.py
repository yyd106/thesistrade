import io
import json
import subprocess
import unittest
from pathlib import Path
from unittest.mock import patch

from pypdf import PdfWriter
from pypdf.generic import (DecodedStreamObject, DictionaryObject, NameObject, NumberObject)

from ashare import pdf_ocr
from ashare.sources import pdf_pages


def pdf_fixture(*types):
    writer = PdfWriter()
    font = DictionaryObject({NameObject(k): NameObject(v) for k, v in {
        "/Type": "/Font", "/Subtype": "/Type1", "/BaseFont": "/Helvetica"}.items()})
    raster = DecodedStreamObject()
    raster.set_data(b"\x78")
    for k, v in {"/Type": "/XObject", "/Subtype": "/Image", "/ColorSpace": "/DeviceGray"}.items():
        raster[NameObject(k)] = NameObject(v)
    for k, v in {"/Width": 1, "/Height": 1, "/BitsPerComponent": 8}.items():
        raster[NameObject(k)] = NumberObject(v)
    font_ref = writer._add_object(font)
    raster_ref = writer._add_object(raster)
    for typ in types:
        page = writer.add_blank_page(width=100, height=100)
        if typ == "blank":
            continue
        page[NameObject("/Resources")] = DictionaryObject({
            NameObject("/Font"): DictionaryObject({NameObject("/F"): font_ref}),
            NameObject("/XObject"): DictionaryObject({NameObject("/Im"): raster_ref})})
        body = b""
        if typ in ("native", "native_scan"):
            body = b"BT /F 10 Tf (" + b"Company results quarter report " * 5 + b") Tj ET"
        if typ in ("scan", "header_scan", "native_scan"):
            body += b"q 100 0 0 100 0 0 cm /Im Do Q"
        if typ == "numbered_image":
            body = b"q 5 0 0 5 0 0 cm /Im Do Q BT /F 10 Tf (" + b"123456789" * 12 + b") Tj ET"
        if typ == "header_scan":
            body += b" BT /F 10 Tf (Page 3) Tj ET"
        content = DecodedStreamObject()
        content.set_data(body)
        page[NameObject("/Contents")] = writer._add_object(content)
    out = io.BytesIO()
    writer.write(out)
    return out.getvalue()


class AnnouncementOcr(unittest.TestCase):
    def test_mixed_native_blank_and_header_scan_keep_page_numbers(self):
        raw = pdf_fixture("native", "blank", "header_scan")
        with patch.object(pdf_ocr, "recognize_pages", return_value={3: "已经识别的中文正文记录的财务数字与公司事项"}) as recognize:
            pages = pdf_pages(raw, allow_ocr=True)
        recognize.assert_called_once_with(raw, [3])
        self.assertEqual([n for n, t in pages], [1, 2, 3])
        self.assertIn("Company", pages[0][1])
        self.assertEqual(pages[1:], [(2, ""), (3, "Page 3\n已经识别的中文正文记录的财务数字与公司事项")])
        self.assertEqual(pages.quality, "pdf_local_ocr_layout_unverified")

    def test_long_native_paragraph_does_not_authorize_unread_image(self):
        raw = pdf_fixture("native_scan")
        native = pdf_pages(raw)[0][1]
        with patch.object(pdf_ocr, "recognize_pages", return_value={1: native + "\n123456789012345"}):
            with self.assertRaisesRegex(ValueError, "独立于原文字层"):
                pdf_pages(raw, allow_ocr=True)
        with patch.object(pdf_ocr, "recognize_pages", side_effect=ValueError("需OCR")) as spy:
            with self.assertRaisesRegex(ValueError, "需OCR"):
                pdf_pages(pdf_fixture("numbered_image"), allow_ocr=True)
            self.assertEqual(spy.call_args.args[1], [1])
        disclosure = "扫描区域披露有关重大投资和资金来源的最新情况"
        with patch.object(pdf_ocr, "recognize_pages", return_value={1: native + "\n" + disclosure}):
            result = pdf_pages(raw, allow_ocr=True)
        self.assertEqual(result, [(1, native.rstrip() + "\n" + disclosure)])

    def test_all_native_and_unrelated_callers_do_not_invoke_ocr(self):
        with patch.object(pdf_ocr, "recognize_pages", side_effect=AssertionError):
            pages = pdf_pages(pdf_fixture("native", "blank"), allow_ocr=True)
            self.assertFalse(hasattr(pages, "quality"))
            with self.assertRaisesRegex(ValueError, "需OCR"):
                pdf_pages(pdf_fixture("scan"))

    def test_recognizer_responses_preserve_page_and_remove_private_file(self):
        body = "年度经营情况与资产负债变化应以披露原件核验。" * 6
        temp_pdfs = []
        def reader(args, **kwargs):
            path, page = Path(args[-2]), int(args[-1])
            temp_pdfs.append(path)
            self.assertTrue(path.read_bytes().startswith(b"%PDF"))
            self.assertEqual(path.stat().st_mode & 0o777, 0o600)
            return subprocess.CompletedProcess(args, 0, json.dumps({
                "page": page, "lines": [[body, .97]]}).encode())
        with patch.object(pdf_ocr.sys, "platform", "darwin"), patch.object(subprocess, "run", side_effect=reader):
            pages = pdf_pages(pdf_fixture("scan", "scan"), allow_ocr=True)
        self.assertEqual(pages, [(1, body), (2, body)])
        self.assertTrue(all(not p.exists() for p in temp_pdfs))

    def test_short_corrupt_or_uncertain_scan_is_never_marked_read(self):
        for lines in ([], [["---", 1]], [["测试", .99]], [["1111111111111111", 1]], [["0123456789" * 10, .99]],
                      [["利润变化以及报告正文含有多种不同字符", .8]], [["净利润", .4]],
                      [["报告正文" * 30, 1], ["0.075", .3]], [["报告正文" * 30, float('nan')]]):
            with self.subTest(lines=lines), self.assertRaises(ValueError):
                pdf_ocr.checked_text(lines, 2)
        with patch.object(pdf_ocr, "recognize_pages", return_value={1: "短"}):
            with self.assertRaisesRegex(ValueError, "文字不足"):
                pdf_pages(pdf_fixture("scan"), allow_ocr=True)

    def test_only_explicit_terminal_signature_with_a_readable_body_is_exempt(self):
        signature = "5\n（本页无正文，为《关于本公司最新发行事项的核查意见》之签字盖章页）董事：某某"
        native = "正文披露本公司经营情况以及款项资金变化。" * 8
        def extract(kinds, texts):
            with patch("pypdf._page.PageObject.extract_text", side_effect=texts):
                return pdf_pages(pdf_fixture(*kinds), allow_ocr=True)
        with patch.object(pdf_ocr, "recognize_pages", side_effect=ValueError("须OCR")) as backend:
            pages = extract(("native", "native_scan"), (native, signature))
            self.assertEqual(pages.quality, "pdf_text_layout_and_signature_image_unverified")
            self.assertEqual(pages[1][1], signature)
            backend.assert_not_called()
            for kinds, content in [(("native_scan",), (signature,)),
                                   (("native_scan", "native"), (signature, native)),
                                   (("native", "native_scan"), (native, "签字盖章页"))]:
                with self.assertRaisesRegex(ValueError, "须OCR"):
                    extract(kinds, content)

    def test_os_page_budget_and_time_fail_closed(self):
        with patch.object(pdf_ocr.sys, "platform", "linux"), self.assertRaisesRegex(ValueError, "无本机"):
            pdf_ocr.recognize_pages(b"%PDF", [1])
        with self.assertRaisesRegex(ValueError, "预算"):
            pdf_ocr.recognize_pages(b"%PDF", list(range(1, 26)))
        with patch.object(pdf_ocr.sys, "platform", "darwin"), patch.object(subprocess, "run", side_effect=
                subprocess.TimeoutExpired("osascript", 1)), self.assertRaisesRegex(ValueError, "超时"):
            pdf_ocr.recognize_pages(b"%PDF", [1])

    def test_page_mismatch_invalid_json_and_failure_on_last_page(self):
        good = json.dumps({"page":1,"lines":[["真实扫描页识别出的中文正文包含一些数字和单位",.99]]}).encode()
        bad_responses = [b"not json", good, json.dumps({"page": 2, "lines": []}).encode()]
        for bad in bad_responses:
            with self.subTest(response=bad), patch.object(pdf_ocr.sys, "platform", "darwin"), patch.object(
                    subprocess, "run", side_effect=[subprocess.CompletedProcess([], 0, good),
                    subprocess.CompletedProcess([], 0, bad)]), self.assertRaises(ValueError):
                pdf_ocr.recognize_pages(b"%PDF", [1, 2])
