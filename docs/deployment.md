# 安装、构建与部署 · Build and deployment

适用于 Ubuntu 24.04、Python 3.12、PostgreSQL、Gunicorn、Nginx。示例域名使用 `inventory.example.com`，应用用户使用 `materials`。本地试用可按 [README](../README.md) 使用 SQLite。

## 1. 准备环境 · Install prerequisites

```bash
sudo apt update
sudo apt install python3.12-venv postgresql nginx fonts-noto-cjk fonts-liberation libreoffice-calc libreoffice-writer git
sudo adduser --system --group --home /opt/materials materials
sudo install -d -o materials -g materials -m 0750 /opt/materials/app
sudo install -d -o materials -g materials -m 0750 /var/lib/materials
sudo install -d -o materials -g materials -m 0755 /var/www/materials-static
```

将仓库源码放入 `/opt/materials/app`，以 `materials` 用户安装依赖。中文标签需要 CJK 字体。采购合同转 PDF 需要 LibreOffice Calc。工程标签支持浏览器打印、PDF 和 Word 格式下载。打印时按单据设置选择实际大小。

## 2. 初始化数据库与环境变量 · Create database and settings

运行 `sudo -u postgres psql` 后执行以下命令。`\password` 命令会交互式请求数据库密码。

```sql
CREATE ROLE materials LOGIN;
\password materials
CREATE DATABASE materials OWNER materials;
\q
```

使用 `sudo install -m 600 /dev/null /etc/materials.env` 创建环境文件。填写随机密钥、数据库密码及实际域名。服务通过 systemd 读取此文件。下一节的管理命令也通过 systemd 读取配置。

```ini
APP_ENV=production
DJANGO_SECRET_KEY=replace-with-a-random-secret
ALLOWED_HOSTS=inventory.example.com
CSRF_TRUSTED_ORIGINS=https://inventory.example.com
TRUST_HTTPS_PROXY=1
APP_DATA_DIR=/var/lib/materials
APP_STATIC_ROOT=/var/www/materials-static
DB_NAME=materials
DB_USER=materials
DB_PASSWORD=replace-with-your-db-password
DB_HOST=127.0.0.1
DB_PORT=5432
ALLOW_SELF_REGISTER=0
```

安装依赖后可用 `python -c 'from django.core.management.utils import get_random_secret_key; print(get_random_secret_key())'` 生成随机密钥。按实例需要设置 `COMPANY_NAME`、`COMPANY_ADDRESS`、`COMPANY_PHONE`，用于单据抬头。默认留空。标签字体可通过 `LABEL_FONT_PATH` 和 `LABEL_FONT_INDEX` 指定。若开放注册，设置 `ALLOW_SELF_REGISTER=1`，新账号须经管理员审核。

## 3. 构建与初始化 · Build and initialize

Django 使用 Python 源码运行。部署构建包含安装依赖、收集静态文件与验证源码，无需 Node 构建。以下命令假定源码已复制到应用目录。

```bash
sudo -u materials python3.12 -m venv /opt/materials/app/.venv
sudo -u materials /opt/materials/app/.venv/bin/pip install -r /opt/materials/app/requirements.txt
sudo -u materials /opt/materials/app/.venv/bin/python -m compileall -q /opt/materials/app/{accounts,config,finance,inventory,projects}

materials_manage() {
  sudo systemd-run --wait --pipe --collect \
    --property=User=materials --property=Group=materials \
    --property=EnvironmentFile=/etc/materials.env \
    --working-directory=/opt/materials/app \
    /opt/materials/app/.venv/bin/python manage.py "$@"
}
materials_manage check --deploy
materials_manage migrate --noinput
materials_manage collectstatic --noinput
materials_manage createsuperuser
```

`check --deploy` 会检查生产环境安全设置。只有在确认该域名的所有子域都强制使用 HTTPS 后，才额外启用 HSTS 子域和预加载选项；不要为消除告警而盲目设置，以免浏览器长期拒绝访问尚未启用 HTTPS 的子域。

## 4. 启动服务与 HTTPS · Run Gunicorn behind HTTPS

将以下内容保存为 `/etc/systemd/system/materials.service`。

```ini
[Unit]
Description=Materials and Product Management
After=network.target postgresql.service

[Service]
User=materials
Group=materials
WorkingDirectory=/opt/materials/app
EnvironmentFile=/etc/materials.env
ExecStart=/opt/materials/app/.venv/bin/gunicorn config.wsgi:application --bind 127.0.0.1:8010 --workers 3 --timeout 120
Restart=on-failure

[Install]
WantedBy=multi-user.target
```

为实际域名签发 TLS 证书，替换下例中的域名和证书路径。保存为 Nginx 站点配置并启用。代理覆盖 `X-Forwarded-Proto`，Gunicorn 仅监听回环地址。Nginx 只公开收集后的静态目录，上传附件由应用鉴权。

```nginx
server {
    listen 80;
    server_name inventory.example.com;
    return 301 https://inventory.example.com$request_uri;
}

server {
    listen 443 ssl;
    server_name inventory.example.com;
    ssl_certificate /path/to/fullchain.pem;
    ssl_certificate_key /path/to/privkey.pem;
    client_max_body_size 120m;

    location /static/ { alias /var/www/materials-static/; }
    location / {
        proxy_set_header Host $host;
        proxy_set_header X-Forwarded-Proto $scheme;
        proxy_read_timeout 130s;
        proxy_pass http://127.0.0.1:8010;
    }
}
```

```bash
sudo systemctl daemon-reload
sudo systemctl enable --now materials
sudo nginx -t
sudo systemctl reload nginx
```

浏览器打开站点并登录，验证工作台、部门权限、附件下载、导出和打印。应用日志可用 `sudo journalctl -u materials` 查询。

## 5. 测试、备份与升级 · Test, back up, and upgrade

```bash
python manage.py check
python manage.py makemigrations --check --dry-run
ALLOW_SELF_REGISTER=1 python manage.py test --noinput
```

在开发环境运行测试。正式环境升级前留存源码版本、PostgreSQL 的 `pg_dump -Fc` 备份、`APP_DATA_DIR` 内的附件及环境文件，备份应存入访问受控的位置，并在独立环境验证恢复。停服务后更新源码及依赖，运行 `materials_manage migrate --noinput` 和 `materials_manage collectstatic --noinput`，再启动服务并验证登录。需要回退数据库结构时，从升级前备份恢复数据库和对应附件。

An upgrade consists of backing up PostgreSQL and private files, updating source and dependencies, applying migrations, collecting static assets, and restarting Gunicorn. Keep the environment file, database, and uploads outside the source tree.
