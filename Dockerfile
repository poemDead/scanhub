FROM python:3.12-slim-trixie

ENV DEBIAN_FRONTEND=noninteractive PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1
# sane-airscan：eSCL 扫描；rclone：同步 Drive；
# tesseract：备用 OCR（SCANHUB_OCR=tesseract）；ghostscript：ocrmypdf 处理部分 PDF 时要用。
# 故意不装 fonts-noto-cjk：ocrmypdf 17 的 fpdf2 渲染器配 Noto CJK（CFF 字体）写出的文字层，
# Preview/Spotlight/pdfminer 抽出来是乱码；没有 CJK 字体时它退回无字形的 Occulta 字体，中日文可搜可复制。
RUN apt-get update && apt-get install -y --no-install-recommends \
      sane-utils sane-airscan rclone ca-certificates tzdata \
      ghostscript tesseract-ocr tesseract-ocr-jpn tesseract-ocr-chi-sim \
    && rm -rf /var/lib/apt/lists/*

# Python 依赖用 uv 按 uv.lock 装，间接依赖也锁死，每次构建装出来的版本一样
COPY --from=ghcr.io/astral-sh/uv:0.13.14 /uv /usr/local/bin/uv
ENV UV_PROJECT_ENVIRONMENT=/opt/venv UV_COMPILE_BYTECODE=1 UV_LINK_MODE=copy UV_PYTHON_DOWNLOADS=0 \
    PATH=/opt/venv/bin:$PATH
COPY pyproject.toml uv.lock /tmp/uvproj/
RUN --mount=type=cache,target=/root/.cache/uv \
    cd /tmp/uvproj && uv sync --locked --no-install-project --no-dev

# 构建时就把 PP-OCRv6 small 模型下载进镜像，运行时不联网下载
RUN python -c "from rapidocr import RapidOCR, OCRVersion, ModelType; \
p={'Det.ocr_version': OCRVersion.PPOCRV6, 'Det.model_type': ModelType.SMALL, 'Rec.ocr_version': OCRVersion.PPOCRV6, 'Rec.model_type': ModelType.SMALL}; RapidOCR(params=p)"

WORKDIR /app
COPY scanhub.py scanhub_ocr.py /app/
COPY static /app/static
COPY docker/entrypoint.sh /app/entrypoint.sh

EXPOSE 8110/tcp
HEALTHCHECK --interval=60s --timeout=10s --start-period=30s \
  CMD python -c "import urllib.request,os;urllib.request.urlopen('http://127.0.0.1:%s/api/health' % os.environ.get('SCANHUB_PORT','8110'), timeout=5)"
ENTRYPOINT ["/app/entrypoint.sh"]
