# 物料與產品管理系統

[简体中文](README.md) · [繁體中文](README.zh-TW.md) · [English](README.en.md)

![物料與產品管理系統工作台](docs/images/workspace.png)

這是一套可自行部署的開源工廠管理網站原始碼。系統統一管理原料與成品資料，依部門追蹤採購、生產、測試、庫存、銷售與財務，支援單據簽核及操作追溯。全新安裝從空白資料庫開始，不包含任何預置業務資料。

- **採購與庫存**：管理採購單、供應商到貨與退貨、原料入庫及領用，並獨立管理成品庫存。
- **產品與訂單**：管理產品用料清單、客戶訂單、生產排程、工程測試、樣品領用、出貨及對帳。
- **部門協作**：支援部門與個人訊息、附件、簽核、角色權限、操作日誌、Excel 匯出及列印。

## 快速啟動

需要 Python 3.12。開發環境預設使用 SQLite；正式環境建議使用 PostgreSQL。安裝、建置、正式部署、備份與升級步驟請參閱[部署文件](docs/deployment.md)。

```bash
python3.12 -m venv .venv
source .venv/bin/activate
python -m pip install -r requirements.txt
python manage.py migrate
python manage.py createsuperuser
python manage.py runserver 127.0.0.1:8000
```

啟動後前往 `http://127.0.0.1:8000/`，使用剛建立的管理員帳號登入。

## 開源授權與聯絡

網站原始碼採用 [MIT 授權](LICENSE)。第三方圖示的授權資訊請參閱[第三方授權聲明](THIRD_PARTY_NOTICES.md)。

技術聯絡：**18046991280**

## 支持開源

開源維護不易。如果這個專案對你有幫助，歡迎使用微信或支付寶掃碼隨喜樂捐，支持專案持續維護，以及後續尺寸測量功能的開發與開源。感謝支持！

| 微信支付 | 支付寶 |
| --- | --- |
| <a href="docs/images/wechat-donation.png"><img src="docs/images/wechat-donation.png" alt="微信樂捐收款碼" width="300"></a> | <a href="docs/images/alipay-donation.png"><img src="docs/images/alipay-donation.png" alt="支付寶樂捐收款碼" width="300"></a> |

**尋找機會：視覺軟體開發**
