FROM python:3.12-slim

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PIP_NO_CACHE_DIR=1

WORKDIR /app

# Dependencies first so a code change does not re-run pip.
COPY requirements.txt requirements-bot.txt ./
RUN pip install -r requirements-bot.txt

COPY core/ ./core/
COPY access/ ./access/
COPY payments/ ./payments/
COPY admin/ ./admin/
COPY bot/ ./bot/
COPY demo/ ./demo/
COPY server.py pyproject.toml ./

# The database is the record of who paid. It does not belong in the image.
VOLUME ["/app/data"]

CMD ["python", "-m", "demo.flow"]
