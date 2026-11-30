FROM python:3.12-slim

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    FLASK_APP=rtu_lab.app:create_app

WORKDIR /app

# 网页为中文界面：安装中文字体，避免容器内浏览器渲染成方框
RUN apt-get update \
    && apt-get install -y --no-install-recommends fonts-wqy-zenhei \
    && rm -rf /var/lib/apt/lists/*

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY rtu_lab ./rtu_lab

EXPOSE 8000

# 伪终端由应用内 pty.openpty() 创建，无需挂载真实串口设备
CMD ["python", "-m", "flask", "--app", "rtu_lab.app:create_app", "run", "--host=0.0.0.0", "--port=8000"]
