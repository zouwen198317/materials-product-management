# 物料和产品管理系统

[简体中文](#简体中文) · [繁體中文](#繁體中文) · [English](#english) · [安装、构建与部署](docs/deployment.md)

![物料和产品管理系统工作台](docs/images/workspace.png)

## 简体中文

这是一套可自行部署的开源工厂管理网站源码。统一管理原料和成品档案，按部门跟踪采购、生产、测试、库存、销售和财务，支持单据审批及操作追溯。新安装从空库开始。

- **采购与库存** — 采购单、供应商到货和退货，原料入库与领用，成品库存独立管理。
- **产品与订单** — 产品物料清单、客户订单、生产排单、工程测试、样品领用与发货对账。
- **部门协作** — 部门与个人消息、附件、审批、角色授权、操作日志、Excel 导出及打印。

## 繁體中文

這是一套可自行部署的開源工廠管理網站原始碼。統一管理原料和成品資料，依部門追蹤採購、生產、測試、庫存、銷售與財務，並支援單據簽核及操作追蹤。新安裝從空資料庫開始。

- **採購與庫存** — 管理採購單、供應商到貨與退貨、原料入庫和領用，以及獨立的成品庫存。
- **產品與訂單** — 管理產品用料清單、客戶訂單、生產排程、工程測試、樣品領用與出貨對帳。
- **部門協作** — 支援部門及個人訊息、附件、簽核、角色權限、操作日誌、Excel 匯出與列印。

## English

Materials and Product Management is an open-source, self-hosted web application for factory operations. It connects purchasing, production, engineering, warehousing, sales, and finance with department-level workflows. A fresh installation starts with an empty database.

- **Purchasing and inventory** — Purchase orders, supplier receipts and returns, material issues, and separate finished goods stock.
- **Products and orders** — Bills of materials, customer orders, production schedules, engineering tests, sample issues, shipping, and reconciliation.
- **Workflow and reporting** — Department and personal messages, attachments, approvals, role-based access, audit logs, Excel exports, and printing.

## 快速启动 · 快速啟動 · Quick start

Python 3.12, Django 5.2 LTS. Use SQLite for local development and PostgreSQL for production.

```bash
python3.12 -m venv .venv
source .venv/bin/activate
python -m pip install -r requirements.txt
python manage.py migrate
python manage.py createsuperuser
python manage.py runserver 127.0.0.1:8000
```

打开 `http://127.0.0.1:8000/`，使用刚创建的管理员账号登录。生产环境的构建、HTTPS 部署、备份与升级见 [部署文档](docs/deployment.md)。

Open `http://127.0.0.1:8000/` and sign in with the administrator account you just created. See the [deployment guide](docs/deployment.md) for build steps, HTTPS setup, backups, and upgrades.

## 许可证与联系 · 授權與聯絡 · License and contact

网站源码采用 [MIT 许可证](LICENSE)。第三方图标的授权见 [第三方许可声明](THIRD_PARTY_NOTICES.md)。

Website source code is licensed under [MIT](LICENSE). Third-party icon notices are listed [here](THIRD_PARTY_NOTICES.md).

技术联系 · 技術聯絡 · Technical contact **18046991280**

## 支持开源 · 支持開源 · Support the project

开源不易，感谢自愿乐捐。維護開源不易，感謝自願樂捐。If you find this project useful, voluntary donations are welcome.

<img src="docs/images/wechat-donation.png" alt="微信支付乐捐收款码 · WeChat Pay donation QR code" width="300">
