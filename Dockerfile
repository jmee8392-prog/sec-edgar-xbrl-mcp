FROM apify/actor-python:3.12

COPY --chown=myuser:myuser pyproject.toml README.md ./
COPY --chown=myuser:myuser src ./src
COPY --chown=myuser:myuser .actor ./.actor

RUN pip install --no-cache-dir --upgrade pip \
    && pip install --no-cache-dir .

ENV PYTHONUNBUFFERED=1
CMD ["python", "-m", "src.main"]
