# 物料和产品管理系统

[简体中文](README.md) · [繁體中文](README.zh-TW.md) · [English](README.en.md)

![物料和产品管理系统工作台](docs/images/workspace.png)

这是一套可自行部署的开源工厂管理网站源码。系统统一管理原料和成品档案，按部门跟踪采购、生产、测试、库存、销售和财务，支持单据审批及操作追溯。新安装从空数据库开始，不包含任何预置业务数据。

- **采购与库存**：管理采购单、供应商到货和退货、原料入库与领用，并独立管理成品库存。
- **产品与订单**：管理产品用料清单、客户订单、生产排单、工程测试、样品领用、发货和对账。
- **部门协作**：支持部门与个人信息、附件、审批、角色权限、操作日志、Excel 导出和打印。

## 快速启动

需要 Python 3.12。开发环境默认使用 SQLite；生产环境建议使用 PostgreSQL。安装、构建、生产部署、备份和升级步骤见[部署文档](docs/deployment.md)。

```bash
python3.12 -m venv .venv
source .venv/bin/activate
python -m pip install -r requirements.txt
python manage.py migrate
python manage.py createsuperuser
python manage.py runserver 127.0.0.1:8000
```

启动后访问 `http://127.0.0.1:8000/`，使用刚创建的管理员账号登录。

## 开源许可与联系

网站源码采用 [MIT 许可证](LICENSE)。第三方图标的许可信息见[第三方许可声明](THIRD_PARTY_NOTICES.md)。

技术联系：**18046991280**

## 支持开源

开源维护不易。如果这个项目对你有帮助，欢迎使用微信或支付宝扫码随心乐捐，支持项目持续维护，以及后续尺寸测量功能的开发与开源。感谢支持！

| 微信支付 | 支付宝 |
| --- | --- |
| <a href="docs/images/wechat-donation.png"><img src="docs/images/wechat-donation.png" alt="微信乐捐收款码" width="300"></a> | <a href="docs/images/alipay-donation.png"><img src="docs/images/alipay-donation.png" alt="支付宝乐捐收款码" width="300"></a> |

**寻找机会：视觉软件开发**
