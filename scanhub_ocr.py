"""OCRmyPDF 插件：用 RapidOCR 的 PP-OCRv6 跑 OCR（一个模型覆盖中、日、英）。

复用 ocrmypdf-rapidocr 的 hOCR 生成代码；它自带的引擎会按 -l 选择语言模型，和 PP-OCRv6 的
多语种单模型冲突，所以这里自己建引擎。-l 只是为了通过 ocrmypdf 的参数检查，随便给一个支持的语言就行。

用法：python -m ocrmypdf --plugin scanhub_ocr -l jpn --pdf-renderer fpdf2 in.pdf out.pdf
模型大小用环境变量 SCANHUB_OCR_MODEL 指定（small / medium / tiny，默认 small）。
"""
from __future__ import annotations

import os
from functools import lru_cache
from pathlib import Path

from ocrmypdf import hookimpl
from ocrmypdf.pluginspec import OcrEngine, OrientationConfidence
from ocrmypdf_rapidocr.hocr import build_hocr_document, extract_hocr_lines
from PIL import Image


@lru_cache(maxsize=1)
def engine():
    from rapidocr import EngineType, ModelType, OCRVersion, RapidOCR

    mt = {"tiny": ModelType.TINY, "small": ModelType.SMALL, "medium": ModelType.MEDIUM}[os.environ.get("SCANHUB_OCR_MODEL", "small")]
    return RapidOCR(params={
        "Global.log_level": "warning",
        "Det.engine_type": EngineType.ONNXRUNTIME, "Det.ocr_version": OCRVersion.PPOCRV6, "Det.model_type": mt,
        "Rec.engine_type": EngineType.ONNXRUNTIME, "Rec.ocr_version": OCRVersion.PPOCRV6, "Rec.model_type": mt,
        "Cls.engine_type": EngineType.ONNXRUNTIME,
    })


class Engine(OcrEngine):
    @staticmethod
    def version() -> str:
        import importlib.metadata
        return importlib.metadata.version("rapidocr")

    @staticmethod
    def creator_tag(options) -> str:
        return f"scanhub PP-OCRv6 via RapidOCR {Engine.version()}"

    def __str__(self) -> str:
        return "scanhub PP-OCRv6"

    @staticmethod
    def languages(options) -> set[str]:
        return {"jpn", "chi_sim", "chi_tra", "eng"}

    @staticmethod
    def get_orientation(input_file, options) -> OrientationConfidence:
        return OrientationConfidence(angle=0, confidence=0.0)

    @staticmethod
    def get_deskew(input_file, options) -> float:
        return 0.0

    @staticmethod
    def generate_hocr(input_file, output_hocr, output_text, options) -> None:
        with Image.open(input_file) as im:
            w, h = im.size
        result = engine()(str(input_file))
        lines = extract_hocr_lines(result, page_width=w, page_height=h)
        Path(output_hocr).write_text(build_hocr_document(page_width=w, page_height=h, language="jpn", lines=lines), encoding="utf-8")
        Path(output_text).write_text("\n".join(t for t, _b, _c in lines), encoding="utf-8")

    @staticmethod
    def generate_pdf(input_file, output_pdf, output_text, options) -> None:
        raise NotImplementedError("用 --pdf-renderer fpdf2")


@hookimpl
def get_ocr_engine(options=None):
    return Engine()
