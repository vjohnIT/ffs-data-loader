# Loader job image (Azure Container Apps Job, built by the pipeline from the repo root): python -m ffs_loader.job, with BLOB_NAME set per run.
# Base image pinned by digest so every build starts from the same bytes; Dependabot proposes updates.
FROM python:3.13.18-slim@sha256:168d3a5d10f2152f8e8d77b6843ac82c22a846cfefeef7afdf9aa630404e82a7
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 PIP_DISABLE_PIP_VERSION_CHECK=1 PIP_NO_CACHE_DIR=1
WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
# Code stays owned by root, so the loader user can't change it
COPY ffs_loader/ ffs_loader/
RUN useradd --no-log-init --no-create-home --shell /usr/sbin/nologin --uid 10001 loader
USER 10001:10001
ENTRYPOINT ["python", "-m", "ffs_loader.job"]
