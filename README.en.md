# Materials and Product Management System

[简体中文](README.md) · [繁體中文](README.zh-TW.md) · [English](README.en.md)

![Materials and Product Management System workspace](docs/images/workspace.png)

An open-source, self-hosted factory management website. It manages raw material and finished product records, connecting purchasing, production, engineering, inventory, sales, and finance through department workflows, approvals, and audit trails. A fresh installation starts with an empty database and contains no preloaded business data.

- **Purchasing and inventory:** Manage purchase orders, supplier deliveries and returns, raw material receipts and issues, and finished goods inventory separately.
- **Products and orders:** Manage product bills of materials, customer orders, production schedules, engineering tests, sample issues, shipments, and reconciliation.
- **Department collaboration:** Support department and personal messages, attachments, approvals, role permissions, audit logs, Excel exports, and printing.

## Quick start

Python 3.12 is required. SQLite is used by default for development; PostgreSQL is recommended for production. See the [deployment guide](docs/deployment.md) for installation, build, production deployment, backups, and upgrades.

```bash
python3.12 -m venv .venv
source .venv/bin/activate
python -m pip install -r requirements.txt
python manage.py migrate
python manage.py createsuperuser
python manage.py runserver 127.0.0.1:8000
```

Open `http://127.0.0.1:8000/` and sign in with the administrator account you created.

## License and contact

The website source code is licensed under the [MIT License](LICENSE). Third-party icon licensing information is available in the [third-party notices](THIRD_PARTY_NOTICES.md).

Technical contact: **18046991280**

## Support the project

Open-source maintenance takes time. If this project is useful to you, scan the WeChat or Alipay QR code to make a voluntary donation and support ongoing maintenance and the development and open-source release of the upcoming measurement feature. Thank you for your support!

| WeChat Pay | Alipay |
| --- | --- |
| <a href="docs/images/wechat-donation.png"><img src="docs/images/wechat-donation.png" alt="WeChat donation QR code" width="300"></a> | <a href="docs/images/alipay-donation.png"><img src="docs/images/alipay-donation.png" alt="Alipay donation QR code" width="300"></a> |

**Open to opportunities: Machine vision software development**
