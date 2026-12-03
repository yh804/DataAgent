# 数据分析 Agent 的 Web 服务镜像
# 基础:python:3.11-slim(代码要求 >=3.11,见 web/run.py);本机 .python-version 为 3.13.4,
# 此处按部署规格固定 3.11,升级基础镜像前请先跑 eval 回归。
FROM python:3.11-slim

# 不写 .pyc、不缓冲 stdout,便于 docker logs 实时看到 SSE 输出
ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1

WORKDIR /app

# 先装依赖(层缓存:requirements.txt 不变时不重装)
COPY requirements.txt ./
RUN pip install --no-cache-dir -r requirements.txt

# 复制代码;sandbox/ 目录必须带上——首次运行会用它构建沙箱镜像
COPY . .

EXPOSE 8000

# 沙箱由宿主 Docker 承担:本镜像不安装 docker CLI / daemon,
# 运行时通过 compose 挂载宿主 docker.sock 与 docker 可执行文件(见 compose.yml)。
CMD ["python", "web/run.py"]
