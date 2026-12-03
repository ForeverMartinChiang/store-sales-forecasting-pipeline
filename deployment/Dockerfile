# T7 serving image: one image, two commands (D-075).
#   batch (default): python -m src.serve.batch_job ...
#   API:             uvicorn src.serve.api:app --host 0.0.0.0 --port 80
# Python 3.12.10 as pinned in README_T7.md (the course template ml-fastapi-main uses python:3.11).
# Build for Fargate ARM64:  docker build --platform linux/arm64 -t pal-t7-serve:local .
FROM python:3.12.10-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1

# xgboost's Linux wheel needs the GNU OpenMP runtime
RUN apt-get update \
 && apt-get install -y --no-install-recommends libgomp1 \
 && rm -rf /var/lib/apt/lists/*

WORKDIR /app

COPY requirements-serve.txt .
# --no-deps: install exactly the pinned closure. Without it the Linux xgboost wheel pulls the unpinned GPU
# library nvidia-nccl-cu13 (347 MB), which CPU inference never loads; `pip check` lists it as the only gap.
RUN pip install --no-deps -r requirements-serve.txt \
 && (pip check || true)

COPY src/ src/
COPY config/ config/
COPY data/folds.json data/folds.json
COPY data/interim/modelling.parquet data/interim/modelling.parquet
COPY models/xgb_20261016_214216/manifest.json models/xgb_20261016_214216/manifest.json
COPY models/xgb_20261016_214216/fold_4/ models/xgb_20261016_214216/fold_4/
COPY models/seasonal_naive_20261016_214156/manifest.json models/seasonal_naive_20261016_214156/manifest.json
COPY models/seasonal_naive_20261016_214156/fold_4/ models/seasonal_naive_20261016_214156/fold_4/

# non-root user; it may write only the batch logs
RUN useradd --uid 10001 --no-create-home --shell /usr/sbin/nologin app \
 && mkdir -p reports/serve \
 && chown -R app:app reports
USER app

CMD ["python", "-m", "src.serve.batch_job", "--source", "mysql", "--target", "local"]
