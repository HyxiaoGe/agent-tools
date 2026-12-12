FROM python:3.12-slim

WORKDIR /app

# 依赖按 uv.lock 安装，与 CI 测试环境严格一致；uv 从 PyPI 安装。
ENV UV_COMPILE_BYTECODE=1 \
    UV_LINK_MODE=copy \
    UV_PYTHON_DOWNLOADS=never \
    PATH="/app/.venv/bin:$PATH"
# 构建机可用 --build-arg 换 pip 安装 uv 时的镜像源；业务依赖由 uv sync 按 uv.lock 官方源锁定安装。
ARG PIP_INDEX_URL=https://pypi.org/simple
RUN pip install --no-cache-dir uv==0.11.16

COPY pyproject.toml uv.lock ./
RUN uv sync --frozen --no-install-project --no-dev --no-cache

COPY app/ app/

EXPOSE 8080

CMD ["uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "8080"]
