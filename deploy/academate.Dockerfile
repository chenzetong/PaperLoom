ARG ACADEMATE_BASE_IMAGE=academatepaper/server:local
FROM ${ACADEMATE_BASE_IMAGE}
USER root
COPY patches/apply_academate_openai_compat.py /tmp/apply_academate_openai_compat.py
RUN python /tmp/apply_academate_openai_compat.py /app/app \
    && python -m compileall -q /app/app \
    && rm -f /tmp/apply_academate_openai_compat.py
USER appuser
