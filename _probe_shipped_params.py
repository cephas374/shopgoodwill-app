import json
import re
import sys

sys.path.insert(0, "shopgoodwill-scripts-main")
import shopgoodwill
from config import auth_info_from_env_or_config

c = shopgoodwill.Shopgoodwill(auth_info_from_env_or_config())
s = c.shopgoodwill_session
base = shopgoodwill.Shopgoodwill.API_ROOT

# Pull main.js and find ShippedOrders-related code
html = s.get("https://shopgoodwill.com/shopgoodwill/shipped-orders", timeout=30).text
srcs = re.findall(r'src="([^"]+\.js[^"]*)"', html)
main = None
for u in srcs:
    if "main." in u:
        main = u if u.startswith("http") else "https://shopgoodwill.com/" + u.lstrip("/")
        break
print("main", main)
js = s.get(main, timeout=60).text if main else ""

# Find snippets around ShippedOrders
for m in re.finditer(r".{0,120}ShippedOrders.{0,200}", js):
    snip = m.group(0).replace("\n", " ")
    print("SNIP", snip[:300])
    print("---")

# Also search for export csv
for m in re.finditer(r".{0,80}(export|Export|CSV|csv|purchaseHistory|PurchaseHistory).{0,120}", js):
    snip = m.group(0)
    if any(x in snip for x in ("Order", "Ship", "Invoice", "Purchase", "CSV", "csv")):
        print("EXP", snip[:250].replace("\n", " "))

# Try endpoints that might accept orderId
candidates = [
    ("GET", "/ShippedOrders/GetOrderDetails", {"orderId": 60697849}),
    ("GET", "/ShippedOrders/GetOrderDetail", {"orderId": 60697849}),
    ("GET", "/ShippedOrders/GetDetails", {"orderId": 60697849}),
    ("GET", "/ShippedOrders/GetById", {"id": 60697849}),
    ("GET", "/ShippedOrders/GetByOrderId", {"orderId": 60697849}),
    ("POST", "/ShippedOrders/GetOrderDetails", {"orderId": 60697849}),
    ("POST", "/ShippedOrders/GetDetails", {"orderId": 60697849}),
    ("GET", "/OpenOrders/GetOrderDetails", {"orderId": 60697849}),
    ("GET", "/OrderDetail/GetOrderDetail", {"orderId": 60697849}),
    ("GET", "/OrderDetails/GetOrderDetails", {"orderId": 60697849}),
    ("GET", "/BuyerOrder/GetOrder", {"orderId": 60697849}),
    ("GET", "/SalesOrder/GetOrder", {"orderId": 60697849}),
    ("GET", "/Invoice/GetInvoice", {"orderId": 60697849}),
    ("GET", "/Invoices/GetInvoice", {"orderId": 60697849}),
    ("GET", "/Invoices/GetByOrderId", {"orderId": 60697849}),
    ("GET", "/PayInvoice/GetInvoiceByOrderId", {"orderId": 60697849}),
    ("GET", "/ShippedOrders/Export", {}),
    ("GET", "/ShippedOrders/ExportCsv", {}),
    ("GET", "/ShippedOrders/ExportAll", {}),
    ("GET", "/ShippedOrders/GetAllOrders", {}),
    ("GET", "/ShippedOrders/GetPurchaseHistory", {}),
    ("GET", "/ShippedOrders/GetHistory", {"months": 60}),
    ("GET", "/ShippedOrders/GetAll", {"monthsBack": 60}),
    ("GET", "/ShippedOrders/GetAll", {"daysBack": 1825}),
    ("GET", "/ShippedOrders/GetAll", {"startDate": "01/01/2020", "endDate": "12/31/2026"}),
    ("GET", "/ShippedOrders/GetAll", {"fromDate": "2020-01-01", "toDate": "2026-12-31"}),
    ("POST", "/ShippedOrders/GetAll", {"startDate": "01/01/2020", "endDate": "12/31/2026"}),
    ("GET", "/ShippedOrders/GetFiltered", {"orderId": 60697849}),
    ("GET", "/ShippedOrders/Search", {"orderId": 60697849}),
    ("GET", "/ShippedOrders/GetAll", {"orderNumber": 60697849}),
    ("GET", "/ShippedOrders/GetAll", {"orderNo": 60697849}),
    ("GET", "/ShippedOrders/GetAll", {"filter": "60697849"}),
    ("GET", "/ShippedOrders/GetAll", {"search": "60697849"}),
]

for method, path, params in candidates:
    try:
        if method == "GET":
            r = s.get(base + path, params=params or None, timeout=25)
        else:
            r = s.post(base + path, json=params or {}, timeout=25)
        if r.status_code == 404:
            continue
        has = "60697849" in r.text
        print(method, path, params, r.status_code, "HAS" if has else "no", r.text[:160].replace("\n", " "))
    except Exception as e:
        msg = str(e)
        if "404" not in msg:
            print(method, path, "ERR", msg[:120])

# Check if JS has other shipped methods
methods = sorted(set(re.findall(r"ShippedOrders/[A-Za-z0-9_]+", js)))
print("ShippedOrders methods:", methods)
methods2 = sorted(set(re.findall(r"OpenOrders/[A-Za-z0-9_]+", js)))
print("OpenOrders methods:", methods2)
methods3 = sorted(set(re.findall(r"(?:Invoice|Purchase|Order)[A-Za-z]*/[A-Za-z0-9_]+", js)))
print("Other order methods sample:", [m for m in methods3 if any(x in m.lower() for x in ("order", "ship", "invoice", "purchase", "pay"))][:50])
