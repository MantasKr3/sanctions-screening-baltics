FROM python:3.14-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    SCREENING_DATA_DIR=/data

WORKDIR /app
COPY pyproject.toml README.md config.yaml ./
COPY screening ./screening
COPY evaluation ./evaluation
COPY prompts ./prompts
COPY examples ./examples

# Editable install keeps config.yaml and prompts/ next to the package.
RUN pip install --no-cache-dir -e . \
    && useradd --create-home --uid 10001 screening \
    && mkdir -p /data && chown screening /data

USER screening
VOLUME ["/data"]
ENTRYPOINT ["python", "-m", "screening"]
CMD ["status"]
