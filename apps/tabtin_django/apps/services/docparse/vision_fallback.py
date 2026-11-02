"""父进程 Vision OCR 兜底阶段（扫描件 PDF）。

架构背景
========
PDF 子进程契约：只做 native extraction，不访问 DB / 计费 / LLM。
扫描页（无文字层）在子进程以 ``metadata.source="skipped_scan"`` 占位返回，
注释中预留的"父 Worker 后续 Vision 阶段"此前从未落地——本模块就是该阶段。

模型来源（与 vision service 的解析顺序一致）
==========================================
1. ``selected_model_id`` 提供且 capability_domain='vision' → BYOK 精确模型；
2. 否则 ``vision_parse_document`` 的 ``LLMSceneBinding``（global provider 模型，
   管理端 seed / 手工绑定）。
两者皆不可用时静默保留占位（与历史行为一致），不阻断解析。

调用点
======
``service._stream_parse_pdf`` 的 batch 循环：子进程返回 batch_results 后、
逐页持久化前，对 skipped_scan 页做父进程 OCR 替换。
"""

from __future__ import annotations

import logging

from .parsers.base import PageResult

logger = logging.getLogger(__name__)

#: 传给 ``PDFParser._extract_via_vision`` 的 vision_model 标记。
#: VisionParser 已不使用该字符串反查模型（legacy label），仅为日志可读；
#: 真实模型由 vision service 场景解析（selected_model_id / SceneBinding）决定。
_VISION_SCENE_KEY = "vision_parse_document"

#: 占位 chunk 的 metadata.source 标记（与 pdf_parser 产出一致）。
_SKIPPED_SCAN_SOURCE = "skipped_scan"


def vision_fallback_available(selected_model_id: str | None) -> bool:
    """探测 Vision 兜底是否可用（每文档一次，父进程 DB 可达）。

    - selected_model_id 提供 → 校验模型存在、domain='vision' 且能力满足场景要求；
    - 否则 → 校验 vision_parse_document 的 LLMSceneBinding 存在且 primary 就绪。
    任何异常都按"不可用"处理（fail-open 到历史占位行为，不阻断解析）。
    """
    try:
        if selected_model_id:
            return _byok_vision_model_ready(selected_model_id)
        return _scene_binding_ready()
    except Exception as exc:  # noqa: BLE001 — 探测失败=不可用
        logger.warning("[docparse][vision_fallback] 可用性探测失败: %s", exc)
        return False


def _byok_vision_model_ready(selected_model_id: str) -> bool:
    from apps.services.llm.models import LLMModel
    from apps.services.llm.scenes.capability_check import (
        check_model_capability_match,
    )
    from apps.services.llm.scenes.registry import SCENES

    try:
        model = LLMModel.objects.select_related("provider").get(
            id=selected_model_id
        )
    except (LLMModel.DoesNotExist, ValueError, TypeError):
        logger.info(
            "[docparse][vision_fallback] selected_model_id 无效或不存在: %s",
            selected_model_id,
        )
        return False

    spec = SCENES.get(_VISION_SCENE_KEY)
    requirements = spec.capability_requirements if spec else {}
    mismatch = check_model_capability_match(
        model=model,
        capability_domain="vision",
        requirements=requirements,
    )
    if mismatch:
        logger.info(
            "[docparse][vision_fallback] 所选模型不满足 vision 场景要求: %s",
            mismatch,
        )
        return False
    return True


def _scene_binding_ready() -> bool:
    from apps.services.llm.models import LLMSceneBinding

    try:
        binding = LLMSceneBinding.objects.select_related(
            "primary_model", "primary_model__provider",
        ).get(scene_key=_VISION_SCENE_KEY)
    except LLMSceneBinding.DoesNotExist:
        logger.info(
            "[docparse][vision_fallback] scene_key=%s 未配置 LLMSceneBinding，"
            "扫描页保留占位", _VISION_SCENE_KEY,
        )
        return False

    model = binding.primary_model
    if model is None:
        return False
    provider = model.provider
    if getattr(provider, "scope", "") != "global":
        return False
    if not getattr(provider, "routing_enabled", False):
        return False
    if getattr(provider, "runtime_status", "unknown") == "unhealthy":
        return False
    if getattr(model, "wave_status", "ready") != "ready":
        return False
    return True


def page_needs_vision_fallback(page_result: PageResult) -> bool:
    """该页是否为扫描件占位（需要父进程 Vision OCR 补扫）。"""
    return any(
        (chunk.metadata or {}).get("source") == _SKIPPED_SCAN_SOURCE
        for chunk in page_result.chunks
    )


def run_vision_fallback_for_batch(
    *,
    file_path: str,
    batch_results: list[PageResult],
    user_id: str,
    organization_id: str,
    selected_model_id: str | None,
) -> list[PageResult]:
    """对一个 batch 的 skipped_scan 页做父进程 Vision OCR，原地替换。

    单页失败保留原占位（追加错误信息到 metadata），不抛出——
    解析主流程不能因为 Vision 阶段故障而整体失败。
    """
    targets = [
        (idx, page)
        for idx, page in enumerate(batch_results)
        if page_needs_vision_fallback(page)
    ]
    if not targets:
        return batch_results

    import fitz  # noqa: PLC0415 — 父进程按需加载

    from .parsers.pdf_parser import PDFParser

    parser = PDFParser()
    parser._billing_user_id = user_id
    parser._billing_organization_id = organization_id
    parser._selected_model_id = selected_model_id

    replaced = 0
    doc = fitz.open(file_path)
    try:
        for idx, page in targets:
            page_idx = page.page_number - 1
            if page_idx < 0 or page_idx >= len(doc):
                continue
            fitz_page = doc[page_idx]
            try:
                chunks = parser._extract_via_vision(
                    fitz_page, page_idx, _VISION_SCENE_KEY,
                )
            except Exception as exc:  # noqa: BLE001 — 单页失败降级占位
                logger.warning(
                    "[docparse][vision_fallback] 第 %d 页 OCR 失败: %s",
                    page.page_number, exc,
                )
                continue
            if not chunks:
                continue
            if all(
                (c.metadata or {}).get("source") == _SKIPPED_SCAN_SOURCE
                for c in chunks
            ):
                # VisionParser 不可用时同样返回占位——无需替换
                continue

            batch_results[idx] = PageResult(
                page_number=page.page_number,
                width=fitz_page.rect.width,
                height=fitz_page.rect.height,
                chunks=chunks,
                text_content="\n".join(c.content for c in chunks if c.content),
            )
            replaced += 1
            logger.info(
                "[docparse][vision_fallback] 第 %d 页扫描件 OCR 完成 chunks=%d",
                page.page_number, len(chunks),
            )
    finally:
        doc.close()

    if replaced:
        logger.info(
            "[docparse][vision_fallback] batch 扫描页补扫完成: %d/%d 页",
            replaced, len(targets),
        )
    return batch_results
