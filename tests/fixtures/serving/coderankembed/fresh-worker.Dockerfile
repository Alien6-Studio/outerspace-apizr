ARG PYTHON_BASE=python:3.11-slim
FROM ${PYTHON_BASE}

RUN --mount=type=bind,from=wheelhouse,target=/wheelhouse \
    --mount=type=bind,from=serving,target=/serving \
    --mount=type=bind,from=core,target=/core \
    python -m pip install --no-index --no-cache-dir --find-links /wheelhouse -r /serving/requirements.txt && \
    python -m pip install --no-index --no-cache-dir --no-deps /core/*.whl && \
    python -m pip check

COPY --from=evidence corpus.json /model-evidence/corpus.json
COPY --from=evidence model/ /model-evidence/model/
LABEL org.apizr.worker.protocol="apizr.runtime/v1"
USER 65532:65532
