FROM python:3.12-slim
WORKDIR /app
COPY pyproject.toml README.md ./
COPY aurora ./aurora
RUN pip install --no-cache-dir .
# The service writes nothing to disk: run it without root.
RUN useradd --system --no-create-home --shell /usr/sbin/nologin app
USER app
EXPOSE 8000
CMD ["uvicorn","aurora.api:app","--host","0.0.0.0","--port","8000"]
