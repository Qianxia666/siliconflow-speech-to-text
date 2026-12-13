FROM python:3.12-slim@sha256:5b5fe805d367f8f5a359ded6ab2652b7f9a206453ee6ee789c0045ba6ec15016

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    HOST=0.0.0.0
# 容器内必须监听所有网卡，否则 -p 发布到容器 eth0 的端口无法到达（app.py 默认回环）。
# 宿主机侧的暴露范围由 `docker run -p` 决定，建议本机使用时写成 -p 127.0.0.1:5000:5000。

# 设置工作目录
WORKDIR /app

# 将 requirements.txt 复制到工作目录
COPY requirements.txt .

RUN pip install --no-cache-dir -r requirements.txt

# 将主应用脚本复制到工作目录
COPY app.py .

# 将模板文件复制到容器内的 templates 目录
COPY templates/ /app/templates/

# 将静态文件复制到容器内的 static 目录
COPY static/ /app/static/

# 创建非 root 运行用户，并在切换用户之前把 /app 的所有权交出去。
# 顺序要求：chown 必须在 USER 之前执行——一旦切到 appuser，就没有权限再改
# /app 的属主，容器只能以 root 运行或启动即失败。
RUN useradd --create-home --shell /usr/sbin/nologin appuser \
    && chown -R appuser:appuser /app

# 从这里开始，镜像内的所有后续指令（含 HEALTHCHECK 的运行时探针）都以 appuser 执行。
USER appuser

EXPOSE 5000

# HEALTHCHECK 必须放在 USER 之后：容器运行时的探针是以最终 USER 身份执行的，
# 只有放在这里顺序才与真实运行时一致，才能验证「appuser 真的跑得起来」。
# 探针不写文件（PYTHONDONTWRITEBYTECODE=1 已禁用 pycache），因此不需要 /app 的写权限；
# 同时绕过代理（ProxyHandler({})），避免容器内 HTTP_PROXY 把 localhost 探活转发出去。
HEALTHCHECK --interval=30s --timeout=5s --start-period=10s --retries=3 \
    CMD python -c "import os, urllib.request; port=os.environ.get('PORT', '5000'); opener=urllib.request.build_opener(urllib.request.ProxyHandler({})); opener.open(f'http://127.0.0.1:{port}/healthz', timeout=4)"

CMD ["python", "app.py"]
