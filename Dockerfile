# CruX in a container: the same Python and the same pinned dependencies on any machine.
#
#   docker build -t crux .
#   docker run --rm -v "$PWD/data:/app/data" crux run --seed 7          # generate, ingest, evaluate, score
#   docker run --rm -v "$PWD/data:/app/data" crux ask data/bramblecote/seed7 "Who is overloaded?"
#   docker run --rm -p 8765:8765 -v "$PWD/data:/app/data" crux serve data/bramblecote/seed7 --host 0.0.0.0 --no-browser
FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 PIP_NO_CACHE_DIR=1 PIP_DISABLE_PIP_VERSION_CHECK=1
WORKDIR /app

COPY requirements-lock.txt ./
RUN pip install -r requirements-lock.txt

COPY pyproject.toml README.md ./
COPY crux ./crux
COPY configs ./configs
COPY questions ./questions
COPY tests ./tests
RUN pip install --no-deps -e .

RUN useradd --create-home crux && mkdir -p /app/data && chown -R crux /app
USER crux

EXPOSE 8765
ENTRYPOINT ["crux"]
CMD ["run", "--seed", "7"]
