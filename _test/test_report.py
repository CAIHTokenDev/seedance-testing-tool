"""报告专项回归（不生成视频、不调用 API）。

python -X utf8 -m unittest _test.test_report -v
真实 Chromium/PDF 检查：设置 SEEDANCE_PDF_INTEGRATION=1 后运行同一命令。
集成检查需要 playwright/Chromium、pypdf，均非核心测试依赖。
"""
import base64
import copy
import hashlib
import io
import os
import sys
import tempfile
import unittest
from html.parser import HTMLParser
from pathlib import Path
from types import ModuleType
from unittest.mock import MagicMock, patch

from PIL import Image

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from seedance_tester import report


class ReportImages(HTMLParser):
    def __init__(self, text):
        super().__init__()
        self.images = []
        self.feed(text)

    def handle_starttag(self, tag, attrs):
        if tag == "img":
            self.images.append(dict(attrs))


def pixel_hash(image):
    rgb = image.convert("RGB")
    return rgb.size, hashlib.sha256(rgb.tobytes()).hexdigest()


def html_image_hashes(text):
    hashes = []
    for img in ReportImages(text).images:
        data = base64.b64decode(img["src"].split(",", 1)[1])
        with Image.open(io.BytesIO(data)) as image:
            hashes.append(pixel_hash(image))
    return hashes


def pdf_image_hashes(reader):
    # pypdf 的 page.images 会遍历 Form 中的图片；内容匹配排除 emoji/掩码影响。
    return {pixel_hash(image.image) for page in reader.pages for image in page.images}


class ReportTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.req = {"resolution": "480p", "width": 854, "height": 480}
        self.result = {
            "channel": "渠道<test>", "model": "test-model", "timestamp": "20260914_120000",
            "total": 95, "verdict": "满血", "requested_resolutions": [self.req],
            "cases": [{"name": "case<1>", "round": 1, "prompt": "测试", "score": 95,
                       "request": self.req, "meta": {"width": 864, "height": 496},
                       "frames": [f"{i}.jpg" for i in range(5)]}],
            "runs": [{"case": "case<1>", "round": 1, "request": self.req, "ok": True}],
        }
        for i in range(5):
            Image.new("RGB", (480, 270), (i * 35, 50, 200)).save(self.root / f"{i}.jpg")

    def render(self, result=None):
        return report.render_report(result if result is not None else self.result, str(self.root))

    def test_header_and_case_separate_request_from_actual(self):
        text = self.render()
        self.assertIn("测试请求分辨率：<b>480p（854×480）", text)
        self.assertIn("请求分辨率：480p（854×480）", text)
        self.assertIn("实测：864×496", text)
        self.assertIn("渠道&lt;test&gt;", text)
        self.assertNotIn("渠道<test>", text)

    def test_resolution_sizes_and_deduplication(self):
        for resolution, size in [("480p", (854, 480)), ("720p", (1280, 720)), ("1080p", (1920, 1080))]:
            with self.subTest(resolution=resolution):
                expected = {"resolution": resolution, "width": size[0], "height": size[1]}
                self.assertEqual(report.collect_resolutions([{"resolution": resolution}] * 2), [expected])
                self.assertEqual(report.collect_resolutions([{"width": size[0], "height": size[1]}]), [expected])

    def test_old_results_infer_request_including_failed_rounds(self):
        self.result.pop("requested_resolutions")
        self.result["cases"][0].pop("request")
        self.result["runs"].append({"ok": False, "request": {"resolution": "720p"}})
        text = self.render()
        self.assertIn("混合：480p（854×480） / 720p（1280×720）", text)
        self.assertIn("请求分辨率：480p（854×480）", text)

    def test_unknown_request_does_not_use_actual_dimensions(self):
        self.result.pop("requested_resolutions")
        self.result["cases"][0].pop("request")
        self.result["runs"] = []
        text = self.render()
        self.assertIn("测试请求分辨率：<b>未知（未记录请求分辨率）", text)
        self.assertIn("实测：864×496", text)

    def test_failed_initialization_is_marked_unexecuted(self):
        self.result.update(error="invalid API", runs=[], cases=[])
        self.assertIn("480p（854×480）（未执行）", self.render())

    def test_four_eager_embedded_thumbnails_with_identifying_alt(self):
        images = ReportImages(self.render()).images
        self.assertEqual(len(images), 4)
        for i, image in enumerate(images, 1):
            self.assertEqual(image["loading"], "eager")
            self.assertIn(f"第{i}帧", image["alt"])
            self.assertTrue(image["src"].startswith("data:image/jpeg;base64,"))
        self.assertEqual(len(html_image_hashes(self.render())), 4)

    def test_missing_corrupt_and_unsaved_frames_are_visible(self):
        (self.root / "0.jpg").unlink()
        (self.root / "1.jpg").write_bytes(b"not an image")
        with self.assertLogs(report.__name__, level="WARNING"):
            text = self.render()
        self.assertEqual(len(ReportImages(text).images), 2)
        self.assertEqual(text.count("图片缺失或无法读取"), 2)
        self.result["cases"][0]["frames"] = []
        self.assertIn("未保存抽帧", self.render())

    def test_print_style_uses_a4_without_paper_margins(self):
        text = self.render()
        self.assertIn("@page{size:A4;margin:0}", text)
        self.assertIn("@media screen and (max-width:820px)", text)
        self.assertIn("grid-template-columns:repeat(2,minmax(0,1fr))", text)
        self.assertIn("print-color-adjust:exact", text)
        self.assertIn("break-inside:avoid", text)

    def test_removed_image_tests_are_not_rendered_from_legacy_results(self):
        removed = [{"test_id": "real_person_image", "name": "真人照片图生视频",
                    "outcome": "success", "transport": "base64"},
                   {"test_id": "image_url_control", "name": "普通图 URL 对照", "outcome": "success"}]
        retained = {"test_id": "image_base64", "name": "STALE_NAME_CANARY",
                    "transport": "STALE_TRANSPORT", "outcome": "success", "reason_code": "generated"}
        for tests in ([], removed, [None, {"test_id": []}] + removed, [retained] + removed):
            with self.subTest(count=len(tests)):
                self.result["capabilities"] = {
                    "enabled": True, "simulated": True, "tests": tests,
                    "summary": {"real_person_image": {"outcome": "success"}},
                    "evidence_scope": "LEGACY_SCOPE_CANARY",
                }
                before = copy.deepcopy(self.result)
                text = self.render()
                self.assertEqual(self.result, before)
                for removed_text in ("真人", "活体", "real_person_image", "普通图 URL 对照",
                                     "STALE_NAME_CANARY", "STALE_TRANSPORT", "LEGACY_SCOPE_CANARY"):
                    self.assertNotIn(removed_text, text)
                self.assertIn("专项结论：Base64 请求参数校验", text)
                self.assertEqual("Base64 参数校验记录（含跳过与失败）" in text, tests == [retained] + removed)
                if tests == [retained] + removed:
                    self.assertIn("历史记录（非本次参数验证）", text)
                    self.assertNotIn("请求参数已接收", text)

    def test_base64_skip_reasons_do_not_request_an_extra_flag(self):
        for reason, text in (("not_full", "仅在 full 全量评估时执行"),
                             ("baseline_run", "固化基线不执行 Base64 请求参数校验")):
            self.result["capabilities"] = {
                "enabled": False, "tests": [], "reason_code": reason,
                "summary": {"image_base64": {"outcome": "not_tested", "reason_code": reason}},
            }
            rendered = self.render()
            self.assertIn(text, rendered)
            self.assertNotIn("--with-capabilities", rendered)
            self.assertNotIn("请求参数已接收", rendered)

    def test_request_acceptance_is_not_generation_success(self):
        self.result["capabilities"] = {"enabled": True, "tests": [{
            "test_id": "image_base64", "verification_mode": "request_acceptance",
            "outcome": "request_accepted", "reason_code": "request_accepted", "stage": "submit",
        }]}
        text = self.render()
        for expected in ("请求参数已接收", "不证明图片被使用或生成成功", "仍可能创建生成任务并计费"):
            self.assertIn(expected, text)
        for absent in ("有效出片", "URL 素材对照", "历史记录"):
            self.assertNotIn(absent, text)

    def test_legacy_generation_failures_are_not_parameter_rejections(self):
        for outcome, stage in (("api_unsupported", "poll"), ("artifact_error", "download")):
            self.result["capabilities"] = {"enabled": True, "tests": [{
                "test_id": "image_base64", "outcome": outcome, "stage": stage,
            }]}
            before = copy.deepcopy(self.result)
            text = self.render()
            self.assertIn("历史记录（非本次参数验证）", text)
            self.assertNotIn("请求参数已接收", text)
            self.assertEqual(before, self.result)

    def test_upscale_new_evidence_and_legacy_fields_remain_readable(self):
        legacy = {"status": "insufficient_evidence", "algorithm_version": "v1",
                  "valid_frames": 8, "valid_patches": 24,
                  "reasons": ["证据不足"], "scales": [{"scale": 0.5, "reconstruction_error": 0.1,
                  "high_frequency_ratio": 0.01, "cutoff_drop": 5}]}
        enhanced = copy.deepcopy(legacy)
        enhanced.update(algorithm_version="v2", nonduplicate_frames=4, nonduplicate_patches=16,
                        duplicate_frames=4, calibration={"status": "uncalibrated",
                        "automatic_decision_enabled": False, "scope": "synthetic <only>"})
        enhanced["scales"][0].update(difference_periodicity=0.6, gradient_periodicity=0.7,
                                      period_frequency=0.5)
        for analysis in (legacy, enhanced):
            self.result["upscale_risk"] = {"status": "insufficient_evidence",
                "limitations": "不证明原生", "items": [{"case": "sample", "round": 1, "analysis": analysis}]}
            before = copy.deepcopy(self.result)
            text = self.render()
            self.assertEqual(self.result, before)
            self.assertIn("证据不足", text)
            self.assertNotIn("未见明显放大迹象", text)
            self.assertIn("误差 0.1", text)
            if analysis is enhanced:
                self.assertIn("非重复证据：4 帧 / 16 图块", text)
                self.assertIn("差分周期 0.6", text)
                self.assertIn("校准：未校准；自动判定：未启用", text)
                self.assertIn("synthetic &lt;only&gt;", text)
            else:
                self.assertIn("未记录（旧结果或诊断异常）", text)

    def test_disabled_upscale_shows_skip_reason_without_evidence_table(self):
        for reason in ("固化基线不执行超分检测。", "超分检测仅在 full 全量评估时执行。"):
            with self.subTest(reason=reason):
                self.result["upscale_risk"] = {
                    "enabled": False, "status": "not_tested", "reason": reason, "items": [],
                }
                before = copy.deepcopy(self.result)
                text = self.render()
                self.assertEqual(self.result, before)
                self.assertNotIn("是否低分放大", text)
                self.assertNotIn("超分", text)
                self.assertNotIn(reason, text)
                for absent in ("差分周期", "非重复证据", "校准：", "未见明显放大迹象"):
                    self.assertNotIn(absent, text)

    def test_upscale_execution_validation_and_scale_ambiguity_are_separate(self):
        for enabled, status, expected in (
                (True, "synthetic_validated", "已启用"),
                (False, "uncalibrated", "未启用"),
                ("true", "unknown", "未记录")):
            with self.subTest(enabled=enabled):
                analysis = {"status": "insufficient_evidence", "algorithm_version": "v3",
                            "valid_frames": 8, "valid_patches": 32,
                            "scale_estimation": {"status": "ambiguous", "candidates": [0.4, 0.6]},
                            "calibration": {"status": status, "automatic_decision_enabled": enabled,
                                            "scope": "synthetic <only>"}}
                self.result["upscale_risk"] = {
                    "enabled": True, "status": "insufficient_evidence",
                    "items": [{"case": "sample", "round": 1, "analysis": analysis}]}
                before = copy.deepcopy(self.result)
                text = self.render()
                self.assertEqual(before, self.result)
                self.assertIn("full 自动执行", text)
                self.assertIn("视频结论：证据不足", text)
                self.assertIn("自动判定：" + expected, text)
                self.assertIn("比例不唯一", text)
                self.assertIn("不反推原生尺寸", text)
                self.assertIn("synthetic &lt;only&gt;", text)
                self.assertNotIn("未见明显放大迹象", text)
                if enabled is True:
                    self.assertIn("仅经合成验证", text)

    def test_unexecuted_upscale_without_reason_has_neutral_label(self):
        self.result["upscale_risk"] = {"enabled": False, "status": "not_tested", "items": []}
        text = self.render()
        self.assertNotIn("是否低分放大", text)
        self.assertNotIn("超分", text)

    def fake_playwright(self):
        module = ModuleType("playwright.sync_api")
        module.sync_playwright = MagicMock()
        browser = module.sync_playwright.return_value.__enter__.return_value.chromium.launch.return_value
        page = browser.new_page.return_value
        page.pdf.return_value = b"%PDF-unit-test"
        return module, browser, page

    def test_pdf_waits_before_print_and_uses_zero_margins(self):
        module, browser, page = self.fake_playwright()
        pdf = self.root / "report.pdf"
        with patch.dict(sys.modules, {"playwright.sync_api": module}):
            self.assertTrue(report.html_to_pdf(self.root / "report.html", pdf))
        self.assertEqual([call[0] for call in page.method_calls], ["emulate_media", "goto", "evaluate", "pdf"])
        script, budget = page.evaluate.call_args.args
        self.assertIn("img.loading = 'eager'", script)
        self.assertIn("img.decode()", script)
        self.assertIn("document.fonts.ready", script)
        self.assertIn("Promise.race", script)
        self.assertGreater(budget, 0)
        self.assertTrue(page.pdf.call_args.kwargs["print_background"])
        self.assertEqual(set(page.pdf.call_args.kwargs["margin"].values()), {"0"})
        self.assertEqual(pdf.read_bytes(), b"%PDF-unit-test")
        browser.close.assert_called_once()

    def test_decode_error_or_timeout_keeps_html_without_new_pdf(self):
        html = self.root / "report.html"
        html.write_text(self.render(), encoding="utf-8")
        pdf = self.root / "report.pdf"
        for error in (RuntimeError("decode failed"), TimeoutError()):
            module, browser, page = self.fake_playwright()
            page.evaluate.side_effect = error
            with patch.dict(sys.modules, {"playwright.sync_api": module}), self.assertLogs(report.__name__):
                self.assertFalse(report.html_to_pdf(html, pdf))
            page.pdf.assert_not_called()
            browser.close.assert_called_once()
            self.assertFalse(pdf.exists())
            self.assertTrue(html.exists())

    def test_missing_dependency_and_browser_failure(self):
        pdf = self.root / "report.pdf"
        with patch.dict(sys.modules, {"playwright.sync_api": None}):
            self.assertFalse(report.html_to_pdf(self.root / "report.html", pdf))
        module, _, _ = self.fake_playwright()
        module.sync_playwright.return_value.__enter__.return_value.chromium.launch.side_effect = RuntimeError("no browser")
        with patch.dict(sys.modules, {"playwright.sync_api": module}), self.assertLogs(report.__name__):
            self.assertFalse(report.html_to_pdf(self.root / "report.html", pdf))
        self.assertFalse(pdf.exists())

    @unittest.skipUnless(os.environ.get("SEEDANCE_PDF_INTEGRATION") == "1", "optional Chromium/PDF integration")
    def test_real_multipage_pdf_contains_every_thumbnail_and_resolution(self):
        from pypdf import PdfReader
        cases = []
        for i in range(10):
            case = copy.deepcopy(self.result["cases"][0])
            case.update(name=f"case-{i}", prompt=("分页内容 " * 25) + f" marker-{i}",
                        frames=[f"case-{i}-{fi}.jpg" for fi in range(4)])
            for fi, frame in enumerate(case["frames"]):
                Image.new("RGB", (480, 270), (i * 20, fi * 50, 200 - i * 10)).save(self.root / frame)
            cases.append(case)
        self.result["cases"] = cases
        html = self.root / "report.html"
        # 旧 HTML 懒加载图也必须能转，包括远在视口之外的最后一组。
        text = self.render().replace('loading="eager"', 'loading="lazy"')
        html.write_text(text, encoding="utf-8")
        pdf = self.root / "report.pdf"
        self.assertTrue(report.html_to_pdf(html, pdf))
        reader = PdfReader(pdf)
        self.assertGreater(len(reader.pages), 1)
        extracted = "".join(page.extract_text() for page in reader.pages)
        self.assertIn("480p", extracted)
        self.assertIn("854×480", extracted)
        self.assertIn("case-9", extracted)
        self.assertIn("处置建议", extracted)
        expected = html_image_hashes(text)
        self.assertEqual(len(set(expected)), 40)
        self.assertTrue(set(expected).issubset(pdf_image_hashes(reader)))
        last_case_pages = [page for page in reader.pages if "case-9" in page.extract_text()]
        last_case_images = {pixel_hash(image.image) for page in last_case_pages for image in page.images}
        self.assertTrue(set(expected[-4:]).issubset(last_case_images))
        for page in reader.pages:
            self.assertAlmostEqual(float(page.mediabox.width), 595.28, delta=1)
            self.assertAlmostEqual(float(page.mediabox.height), 841.89, delta=1)

    @unittest.skipUnless(os.environ.get("SEEDANCE_PDF_INTEGRATION") == "1", "optional Chromium/PDF integration")
    def test_real_broken_inline_image_does_not_create_pdf(self):
        html = self.root / "broken.html"
        html.write_text('<img src="data:image/jpeg;base64,YmFk" loading="lazy">', encoding="utf-8")
        pdf = self.root / "broken.pdf"
        with self.assertLogs(report.__name__):
            self.assertFalse(report.html_to_pdf(html, pdf))
        self.assertFalse(pdf.exists())


if __name__ == "__main__":
    unittest.main()
