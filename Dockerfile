# Loader job image (Azure Container Apps Job, built by the pipeline from the repo root): python -m ffs_loader.job, with BLOB_NAME set per run.
FROM python:3.13-slim
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1
WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY ffs_loader/ ffs_loader/
RUN useradd --create-home --uid 10001 loader
USER loader
ENTRYPOINT ["python", "-m", "ffs_loader.job"]
