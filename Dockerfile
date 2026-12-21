FROM apify/actor-python:3.12

COPY pyproject.toml README.md ./
COPY src ./src
COPY .actor ./.actor

RUN pip install --no-cache-dir --upgrade pip \
    && pip install --no-cache-dir .

ENV PYTHONUNBUFFERED=1
CMD ["python", "-m", "src.main"]
