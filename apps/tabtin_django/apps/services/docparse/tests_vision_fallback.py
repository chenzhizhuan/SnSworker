"""vision_fallback（父进程扫描件 Vision OCR 兜底）单元测试。

覆盖：
- page_needs_vision_fallback 的占位识别；
- run_vision_fallback_for_batch：OCR 成功替换 / Vision 不可用保留占位 /
  单页异常降级；
- vision_fallback_available：SceneBinding 存在/缺失、探测异常 fail-open。

fitz 通过 sys.modules 注入 MagicMock，不依赖真实 PyMuPDF。
"""

from __future__ import annotations

import sys
import types
from unittest import mock

from django.test import SimpleTestCase

from apps.services.docparse.parsers.base import ChunkResult, PageResult
from apps.services.docparse import vision_fallback


def _placeholder_page(page_number: int = 1) -> PageResult:
    return PageResult(
        page_number=page_number,
        width=595,
        height=842,
        chunks=[
            ChunkResult(
                chunk_type="paragraph",
                content="[扫描件页面，未配置 Vision 模型，无法提取内容]",
                sequence=1,
                metadata={"source": "skipped_scan", "quality": "skipped"},
            )
        ],
        text_content="[扫描件页面，未配置 Vision 模型，无法提取内容]",
    )


def _text_page(page_number: int = 2) -> PageResult:
    return PageResult(
        page_number=page_number,
        width=595,
        height=842,
        chunks=[
            ChunkResult(
                chunk_type="paragraph",
                content="普通文字层内容",
                sequence=1,
                metadata={"source": "text_layer"},
            )
        ],
        text_content="普通文字层内容",
    )


def _vision_chunk() -> ChunkResult:
    return ChunkResult(
        chunk_type="paragraph",
        content="OCR 识别出的扫描页文字",
        sequence=1,
        metadata={"source": "vision", "quality": "medium"},
    )


class _FakeFitz(types.ModuleType):
    """fitz 替身：open() 返回可控的 fake 文档对象。"""

    def __init__(self, fake_doc):
        super().__init__("fitz")
        self._fake_doc = fake_doc

    def open(self, path):
        return self._fake_doc


def _fake_doc_of(pages: list[mock.MagicMock]):
    doc = mock.MagicMock()
    doc.__len__ = mock.MagicMock(return_value=len(pages))
    doc.__getitem__ = mock.MagicMock(side_effect=lambda i: pages[i])
    return doc


def _fake_page(w: float = 595, h: float = 842) -> mock.MagicMock:
    page = mock.MagicMock()
    page.rect.width = w
    page.rect.height = h
    return page


class PageNeedsFallbackTests(SimpleTestCase):
    def test_placeholder_page_detected(self):
        self.assertTrue(vision_fallback.page_needs_vision_fallback(_placeholder_page(1)))

    def test_text_page_not_detected(self):
        self.assertFalse(vision_fallback.page_needs_vision_fallback(_text_page(2)))

    def test_empty_chunks_not_detected(self):
        empty = PageResult(page_number=3, width=1, height=1, chunks=[], text_content="")
        self.assertFalse(vision_fallback.page_needs_vision_fallback(empty))


class RunVisionFallbackTests(SimpleTestCase):
    def _run(self, batch_results, extract_return=None, extract_side_effect=None):
        fake_page = _fake_page()
        fake_doc = _fake_doc_of([fake_page, fake_page])
        fake_fitz = _FakeFitz(fake_doc)

        with mock.patch.object(sys, "modules", {**sys.modules, "fitz": fake_fitz}):
            if extract_side_effect is not None:
                patcher = mock.patch(
                    "apps.services.docparse.parsers.pdf_parser.PDFParser._extract_via_vision",
                    side_effect=extract_side_effect,
                )
            else:
                patcher = mock.patch(
                    "apps.services.docparse.parsers.pdf_parser.PDFParser._extract_via_vision",
                    return_value=extract_return,
                )
            with patcher as extract_mock:
                result = vision_fallback.run_vision_fallback_for_batch(
                    file_path="/tmp/fake.pdf",
                    batch_results=batch_results,
                    user_id="u1",
                    organization_id="o1",
                    selected_model_id=None,
                )
        return result, extract_mock

    def test_scanned_page_replaced_with_ocr(self):
        batch = [_placeholder_page(1), _text_page(2)]

        result, extract_mock = self._run(batch, [_vision_chunk()])

        self.assertEqual(extract_mock.call_count, 1)
        replaced = result[0]
        self.assertEqual(replaced.chunks[0].content, "OCR 识别出的扫描页文字")
        self.assertEqual(replaced.chunks[0].metadata["source"], "vision")
        self.assertEqual(replaced.text_content, "OCR 识别出的扫描页文字")
        # 文字层页不受影响
        self.assertEqual(result[1].chunks[0].content, "普通文字层内容")

    def test_placeholder_kept_when_vision_returns_placeholder(self):
        batch = [_placeholder_page(1)]

        # VisionParser 不可用时同样产出占位 → 不替换
        result, extract_mock = self._run(
            batch,
            [
                ChunkResult(
                    chunk_type="paragraph",
                    content="[扫描件页面，未配置 Vision 模型，无法提取内容]",
                    sequence=1,
                    metadata={"source": "skipped_scan", "quality": "skipped"},
                )
            ],
        )

        extract_mock.assert_called_once()
        self.assertEqual(result[0].chunks[0].metadata["source"], "skipped_scan")

    def test_single_page_failure_keeps_placeholder(self):
        batch = [_placeholder_page(1), _text_page(2)]

        result, _ = self._run(
            batch, extract_side_effect=RuntimeError("vision upstream down")
        )

        self.assertEqual(result[0].chunks[0].metadata["source"], "skipped_scan")
        self.assertEqual(result[1].chunks[0].content, "普通文字层内容")

    def test_empty_ocr_result_keeps_placeholder(self):
        batch = [_placeholder_page(1)]

        result, _ = self._run(batch, [])

        self.assertEqual(result[0].chunks[0].metadata["source"], "skipped_scan")

    def test_no_targets_no_extract_call(self):
        batch = [_text_page(2)]

        result, extract_mock = self._run(batch, [_vision_chunk()])

        extract_mock.assert_not_called()
        self.assertEqual(result[0].chunks[0].content, "普通文字层内容")


class AvailabilityTests(SimpleTestCase):
    def test_scene_binding_missing_returns_false(self):
        from django.core.exceptions import ObjectDoesNotExist

        with mock.patch(
            "apps.services.llm.models.LLMSceneBinding.objects.select_related",
        ) as rel:
            rel.return_value.get.side_effect = ObjectDoesNotExist()
            self.assertFalse(vision_fallback.vision_fallback_available(None))

    def test_invalid_selected_model_id_returns_false(self):
        from django.core.exceptions import ObjectDoesNotExist

        with mock.patch(
            "apps.services.llm.models.LLMModel.objects.select_related",
        ) as rel:
            rel.return_value.get.side_effect = ObjectDoesNotExist()
            self.assertFalse(
                vision_fallback.vision_fallback_available("0b8b6f9e-0000-0000-0000-000000000001")
            )

    def test_probe_exception_returns_false(self):
        with mock.patch(
            "apps.services.llm.models.LLMSceneBinding.objects.select_related",
            side_effect=RuntimeError("db down"),
        ):
            # 探测异常 → fail-open 到不可用，不抛出
            self.assertFalse(vision_fallback.vision_fallback_available(None))
