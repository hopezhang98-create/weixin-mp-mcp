FROM python:3.12-slim

WORKDIR /app

COPY pyproject.toml README.md ./
COPY src ./src

RUN pip install --no-cache-dir .

ENV PYTHONUNBUFFERED=1 \
    WEIXIN_MCP_TRANSPORT=http \
    PORT=8809

EXPOSE 8809

CMD ["weixin-mp-mcp", "--transport", "http", "--host", "0.0.0.0"]
