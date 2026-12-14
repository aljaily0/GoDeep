FROM python:3.12-slim
WORKDIR /app
COPY pyproject.toml README.md ./
COPY aurora ./aurora
RUN pip install --no-cache-dir .
EXPOSE 8000
CMD ["uvicorn","aurora.api:app","--host","0.0.0.0","--port","8000"]
