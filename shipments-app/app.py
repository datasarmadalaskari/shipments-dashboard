"""China & F-550 Shipments dashboard.

Reads the MASTER(NEW) workbook from Google Drive, and refreshes the data
every Saturday and Wednesday (the first visit after each refresh time pulls
the latest file).

Tabs:
  * China Shipments  (contract filter shows cars per contract; documents per contract)
  * F-550 Shipments  (unchanged)
  * China VINs       (new: cars by China contract and booking number, VIN search)

Documents: for a picked China contract, the app finds its Google Drive folder by the
contract code and lists the files in each car's "Bill of lading" folder, or its invoices
(files named CI&PL). Needs gcp_service_account, and the Drive folder must be shared with that
service account.
"""

import io
import os
import re
import datetime as dt
from email.utils import parsedate_to_datetime
from zoneinfo import ZoneInfo

import pandas as pd
import plotly.graph_objects as go
import requests
import streamlit as st

TZ = ZoneInfo("Asia/Amman")
REFRESH_DAYS = (2, 5)  # Wednesday=2, Saturday=5 (Monday=0)
REFRESH_HOUR = 8       # 08:00 Amman time
VINS_DEFAULT_YEAR = "2026"   # the VINs tab opens on the new cars of this year
DOC_KINDS = ["Bill of lading", "Invoice"]
BL_FOLDER_NAMES = {"bill of lading", "البوليصة"}   # one such folder per car
INVOICE_RE = re.compile(r"CI\s*&\s*PL", re.I)   # the invoice files are named CI&PL
PI_RE = re.compile(r"^\s*PI\b", re.I)   # proforma files: never shown
FOLDER_MIME = "application/vnd.google-apps.folder"

STATUS_ORDER = ["Loaded", "Delivered", "Other"]
STATUS_COLORS = {"Loaded": "#3b82f6", "Delivered": "#16a34a", "Other": "#dc2626"}

st.set_page_config(page_title="China & F-550 Shipments", page_icon=":material/local_shipping:", layout="wide")


# ---------------------------------------------------------------- settings
def setting(name, default=None):
    """Read a value from Streamlit secrets, then environment variables."""
    try:
        if name in st.secrets:
            return st.secrets[name]
    except Exception:
        pass
    return os.environ.get(name, default)


# ---------------------------------------------------------------- refresh schedule
def last_refresh_slot(now=None):
    """Most recent Wednesday/Saturday at REFRESH_HOUR, in Amman time."""
    now = now or dt.datetime.now(TZ)
    for back in range(0, 8):
        day = now - dt.timedelta(days=back)
        slot = day.replace(hour=REFRESH_HOUR, minute=0, second=0, microsecond=0)
        if day.weekday() in REFRESH_DAYS and slot <= now:
            return slot
    return now


# ---------------------------------------------------------------- google drive
def drive_service():
    """Drive client using the service account (needed for documents)."""
    from google.oauth2 import service_account
    from googleapiclient.discovery import build

    creds = service_account.Credentials.from_service_account_info(
        dict(setting("gcp_service_account")),
        scopes=["https://www.googleapis.com/auth/drive.readonly"],
    )
    return build("drive", "v3", credentials=creds, cache_discovery=False)


def _drive_children(drive, folder_id):
    out, token = [], None
    while True:
        res = drive.files().list(
            q=f"'{folder_id}' in parents and trashed = false",
            fields="nextPageToken, files(id,name,mimeType,webViewLink)",
            pageSize=1000, pageToken=token,
            supportsAllDrives=True, includeItemsFromAllDrives=True,
        ).execute()
        out += res.get("files", [])
        token = res.get("nextPageToken")
        if not token:
            return out


@st.cache_data(ttl=3600, show_spinner=False)
def contract_files(contract: str):
    """Bill of lading and invoice files under the contract's Drive folder."""
    drive = drive_service()
    safe = contract.replace("\\", "\\\\").replace("'", "\\'")
    roots = drive.files().list(
        q=f"name contains '{safe}' and mimeType = '{FOLDER_MIME}' and trashed = false",
        fields="files(id,name)", pageSize=200,
        supportsAllDrives=True, includeItemsFromAllDrives=True,
    ).execute().get("files", [])
    files, seen = [], set()
    for root in roots:
        stack = [(root["id"], root["name"], False)]   # (folder id, car path, inside a bill folder)
        while stack:
            fid, path, in_bl = stack.pop()
            for item in _drive_children(drive, fid):
                if item["mimeType"] == FOLDER_MIME:
                    if item["name"].strip().lower() in BL_FOLDER_NAMES:
                        stack.append((item["id"], path, True))
                    else:
                        stack.append((item["id"], f"{path} / {item['name']}", in_bl))
                    continue
                if item["id"] in seen or item["name"].startswith(".") or PI_RE.search(item["name"]):
                    continue
                if in_bl:
                    kind = "Bill of lading"
                elif INVOICE_RE.search(item["name"]):
                    kind = "Invoice"
                else:
                    continue
                seen.add(item["id"])
                files.append({"id": item["id"], "name": item["name"], "mime": item["mimeType"],
                              "link": item.get("webViewLink"), "kind": kind, "car": path})
    return sorted(files, key=lambda f: (f["car"], f["name"]))


@st.cache_data(ttl=3600, show_spinner=False)
def download_drive_file(file_id: str, name: str, mime: str):
    """Returns (bytes, file name, mime type). Google Docs/Sheets are exported as PDF."""
    drive = drive_service()
    if mime.startswith("application/vnd.google-apps."):
        req = drive.files().export_media(fileId=file_id, mimeType="application/pdf")
        name = re.sub(r"\.\w+$", "", name) + ".pdf"
        out_mime = "application/pdf"
    else:
        req = drive.files().get_media(fileId=file_id, supportsAllDrives=True)
        out_mime = mime
    from googleapiclient.http import MediaIoBaseDownload

    buf = io.BytesIO()
    dl = MediaIoBaseDownload(buf, req)
    done = False
    while not done:
        _, done = dl.next_chunk()
    return buf.getvalue(), name, out_mime


# ---------------------------------------------------------------- loading the workbook
def download_workbook():
    """Returns (file bytes, when the file was last changed - or None if unknown)."""
    local = setting("LOCAL_PATH")
    if local:
        with open(local, "rb") as f:
            data = f.read()
        return data, dt.datetime.fromtimestamp(os.path.getmtime(local), TZ)

    file_id = setting("DRIVE_FILE_ID")
    if not file_id:
        st.error("DRIVE_FILE_ID is not set. Add it to the app secrets.")
        st.stop()

    # Private file: read it with a Google service account.
    if setting("gcp_service_account"):
        from googleapiclient.http import MediaIoBaseDownload

        drive = drive_service()
        meta = drive.files().get(fileId=file_id, fields="mimeType,modifiedTime",
                                 supportsAllDrives=True).execute()
        modified = dt.datetime.fromisoformat(meta["modifiedTime"].replace("Z", "+00:00")).astimezone(TZ)
        if meta["mimeType"] == "application/vnd.google-apps.spreadsheet":
            req = drive.files().export_media(
                fileId=file_id,
                mimeType="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
            )
        else:
            req = drive.files().get_media(fileId=file_id, supportsAllDrives=True)
        buf = io.BytesIO()
        dl = MediaIoBaseDownload(buf, req)
        done = False
        while not done:
            _, done = dl.next_chunk()
        return buf.getvalue(), modified

    # File shared as "Anyone with the link".
    urls = [
        f"https://drive.google.com/uc?export=download&id={file_id}",
        f"https://docs.google.com/spreadsheets/d/{file_id}/export?format=xlsx",
    ]
    for url in urls:
        r = requests.get(url, timeout=60)
        if r.ok and r.content[:2] == b"PK":  # an .xlsx is a zip file
            modified = None
            if r.headers.get("Last-Modified"):
                modified = parsedate_to_datetime(r.headers["Last-Modified"]).astimezone(TZ)
            return r.content, modified
    st.error("Couldn't download the workbook. Check the file is shared and DRIVE_FILE_ID is right.")
    st.stop()


def pdate(v):
    if isinstance(v, (dt.datetime, pd.Timestamp)):
        return pd.Timestamp(v)
    if isinstance(v, str):
        m = re.search(r"(\d{1,2})[/\-.](\d{1,2})[/\-.](\d{2,4})", v)
        if m:
            d, mo, y = map(int, m.groups())
            y += 2000 if y < 100 else 0
            try:
                return pd.Timestamp(y, mo, d)
            except ValueError:
                return pd.NaT
    return pd.NaT


def txt(v):
    if v is None or (isinstance(v, float) and pd.isna(v)):
        return ""
    return re.sub(r"\s+", " ", str(v)).strip()


def clean_status(v):
    s = txt(v).lower()
    if "deliver" in s:
        return "Delivered"
    if "load" in s:
        return "Loaded"
    return "Other"


def clean_dest(v):
    s = txt(v)
    if not s:
        return "Not set"
    return s.split(",")[0].replace(" PORT", "").strip().title()


def _norm(s):
    """Lowercase and no spaces: 'Booking #' and 'booking#' both become 'booking#'."""
    return re.sub(r"\s+", "", str(s)).lower()


def _sheet(xls, name_part):
    key = _norm(name_part)
    for s in xls.sheet_names:
        if key in _norm(s):
            return s
    raise ValueError(f"ما لقيت شيت اسمه '{name_part}'. الشيتات الموجودة: {xls.sheet_names}")


def find_col(df, *names):
    """First column whose name matches one of the names (spaces and case ignored)."""
    wanted = {_norm(n) for n in names}
    for c in df.columns:
        if _norm(c) in wanted:
            return c
    return None


def read_table(xls, name_part):
    """Read a sheet and find its header row (the first row within 15 that has 'Booking')."""
    raw = pd.read_excel(xls, sheet_name=_sheet(xls, name_part), header=None)
    for i in range(min(15, len(raw))):
        if any("booking" in _norm(v) for v in raw.iloc[i] if not pd.isna(v)):
            df = raw.iloc[i + 1:].copy()
            df.columns = [re.sub(r"\s+", " ", str(v)).strip() for v in raw.iloc[i]]
            return df.reset_index(drop=True)
    raise ValueError(f"'{name_part}': ما لقيت سطر عنوان فيه Booking ضمن أول 15 سطر.")


SHIP_COLUMNS = ["Status", "Cars", "Booking #", "Model", "Destination", "Shipping line",
                "Sail date", "ETA", "Supplier", "Consignee", "Contract", "Year"]


def read_sheet(xls, name_part, line_cols):
    df = read_table(xls, name_part)
    c = {
        "booking": find_col(df, "Booking#", "Booking #", "Booking No", "Booking"),
        "cars": find_col(df, "# cars", "#cars", "Cars"),
        "model": find_col(df, "UNIT - MODEL", "UNIT-MODEL", "Model"),
        "dest": find_col(df, "Destin.", "Destin", "Destination"),
        "sail": find_col(df, "Sail Date", "Sail"),
        "eta": find_col(df, "ETA"),
        "dlv": find_col(df, "Delivery Date", "Delivery"),
        "status": find_col(df, "Status"),
        "supplier": find_col(df, "Supplier"),
        "consignee": find_col(df, "Consignee - Tafweed", "Consignee"),
        "contract": find_col(df, "CHINA Contract", "Contract"),
    }
    if c["booking"] is None or c["cars"] is None:
        raise ValueError(f"ما لقيت عمود Booking أو # cars. الأعمدة الموجودة: {list(df.columns)}")

    line_c = [x for x in (find_col(df, n) for n in line_cols) if x is not None]

    def g(r, key):
        return r.get(c[key]) if c[key] is not None else None

    rows = []
    for _, r in df.iterrows():
        booking = txt(g(r, "booking"))
        cars = pd.to_numeric(g(r, "cars"), errors="coerce")
        if not booking or pd.isna(cars):  # notes and parts-only lines
            continue
        sail, eta, dlv = pdate(g(r, "sail")), pdate(g(r, "eta")), pdate(g(r, "dlv"))
        when = next((t for t in (sail, eta, dlv) if not pd.isna(t)), pd.NaT)
        line = next((txt(r.get(x)) for x in line_c
                     if txt(r.get(x)) not in ("", "-") and not txt(r.get(x)).isdigit()), "")
        rows.append({
            "Status": clean_status(g(r, "status")),
            "Cars": int(cars),
            "Booking #": booking,
            "Model": txt(g(r, "model")),
            "Destination": clean_dest(g(r, "dest")),
            "Shipping line": line,
            "Sail date": sail,
            "ETA": eta,
            "Supplier": txt(g(r, "supplier")).strip("- "),
            "Consignee": txt(g(r, "consignee")),
            "Contract": txt(g(r, "contract")),
            "Year": "No date" if pd.isna(when) else str(when.year),
        })
    return pd.DataFrame(rows, columns=SHIP_COLUMNS)


def read_f550_vins(xls):
    """F-550 VINs: one row per car; its booking is in the BK# column."""
    df = pd.read_excel(xls, sheet_name=_sheet(xls, "F-550 VINs"))
    df.columns = [str(c).strip() for c in df.columns]
    df = df[df["VIN"].map(txt) != ""].copy()
    df["Booking#"] = df["BK#"].map(txt)
    return df.reset_index(drop=True)


def read_vins(xls):
    """China VINs: one row per car, with its contract (Order) and booking number."""
    df = pd.read_excel(xls, sheet_name=_sheet(xls, "China VINs"))
    df.columns = [str(c).strip() for c in df.columns]   # 'Order date' first occurrence = the order date
    df = df[df["VIN"].map(txt) != ""]

    contracts = pd.read_excel(xls, sheet_name=_sheet(xls, "China Contracts"))
    known_col = next(c for c in contracts.columns if "china contract" in str(c).lower())
    known = {txt(v) for v in contracts[known_col] if txt(v)}

    order = df["Order"].map(txt)
    date = pd.to_datetime(df["Order date"], errors="coerce")
    out = pd.DataFrame({
        "VIN": df["VIN"].map(txt).str.upper(),
        "Model": df["Model, Exterior, Interior / Contract"].map(txt),
        "Color": df["Color"].map(txt),
        "Contract": order,
        "Contract matched": order.isin(known).map({True: "Yes", False: "No"}),
        "Booking #": df["Booking#"].map(txt),
        "Status": df["Status"].map(txt),
        "Order date": date,
    })
    # Year: from the contract code (e.g. JFEX-26-290F -> 2026), since most rows have no order date
    code = order.str.extract(r"-(\d{2})-")[0]
    from_code = code.map(lambda c: "" if pd.isna(c) else f"20{c}")
    from_date = date.dt.year.map(lambda y: "" if pd.isna(y) else str(int(y)))
    out["Year"] = from_code.where(from_code != "", from_date).replace("", "No date")

    # a car can appear twice (cancelled line + real line): keep the real one
    # and leave out cancelled / never-shipped lines
    out = out[~out["Status"].str.contains("Cancelled|Not Shipped", case=False, regex=True)]
    out = out.assign(_has_booking=out["Booking #"] != "")
    out = out.sort_values("_has_booking", ascending=False).drop_duplicates("VIN")
    full = df.loc[out.index]                      # every column of the sheet, same rows
    out = out.drop(columns="_has_booking")
    return out.reset_index(drop=True), full.reset_index(drop=True)


@st.cache_data(max_entries=2, show_spinner="Loading shipments…")
def load_data(slot_key: str):
    raw, modified = download_workbook()
    xls = pd.ExcelFile(io.BytesIO(raw))
    china = read_sheet(xls, "China Shipments", ["Shipping Line.1", "Shipping Line"])
    f550 = read_sheet(xls, "F-550 Shipments", ["SL"])
    vins, vins_full = read_vins(xls)
    f550_vins = read_f550_vins(xls)
    china_raw = read_table(xls, "China Shipments")
    f550_raw = read_table(xls, "F-550 Shipments")
    loaded_at = dt.datetime.now(TZ)
    return china, f550, vins, vins_full, f550_vins, china_raw, f550_raw, modified, loaded_at


# ---------------------------------------------------------------- styling
st.markdown(
    """
    <style>
      .block-container {padding-top: 2rem; max-width: 1300px;}
      h1 {font-weight: 500; margin-bottom: 0;}
      .sub {color: #8a8f98; font-size: .9rem; margin-top: -.4rem;}
      .kpi {border: 1px solid rgba(128,128,128,.25); border-radius: 10px; padding: .8rem 1rem;
            border-top-width: 3px; height: 100%;}
      .kpi b {font-size: 1.9rem; font-weight: 500; display: block; line-height: 1.15;}
      .kpi span {font-weight: 600; font-size: .9rem;}
      .kpi small {display: block; color: #8a8f98; font-size: .78rem;}
    </style>
    """,
    unsafe_allow_html=True,
)


def kpi(col, value, label, sub, color):
    col.markdown(
        f'<div class="kpi" style="border-top-color:{color}"><b>{value:,}</b><span>{label}</span><small>{sub}</small></div>',
        unsafe_allow_html=True,
    )


def nb(df):
    return df["Booking #"].nunique()


# ---------------------------------------------------------------- contracts
def contract_tokens(contract_col):
    return sorted({t.strip() for c in contract_col for t in c.split("&")
                   if t.strip() not in ("", "-") and "same booking" not in t.lower()})


def contract_labels(table, contract_col, tokens):
    """'CONTRACT (100 UNIT KIA K3)' for every contract in the table."""
    labels = {}
    for tok in tokens:
        mask = contract_col.map(lambda c, t=tok: t in [x.strip() for x in c.split("&")])
        rows = table[mask]
        cars_n = int(rows["Cars"].sum())
        models = ", ".join(sorted({
            re.sub(r"^\s*\d+\s*UNIT\s*-?\s*", "", m, flags=re.I).strip()
            for m in rows["Model"] if m
        } - {""}))   # the sheet already says "36 UNIT - KIA KX1": keep only the model
        labels[tok] = f"{tok} ({cars_n} UNIT {models})" if models else f"{tok} ({cars_n} UNIT)"
    return labels


def contract_documents(key: str, tokens: list):
    """Pick a contract, then choose its bills of lading or its invoices."""
    if not tokens:
        return
    st.subheader("Documents")
    pick = st.selectbox("Contract", tokens, index=None, key=f"{key}-docs-contract",
                        placeholder="Pick a contract to see its documents")
    if not pick:
        return
    if not setting("gcp_service_account"):
        st.info("Documents need the Google service account in the app secrets.")
        return
    with st.spinner("Looking in Google Drive…"):
        try:
            files = contract_files(pick)
        except Exception as e:
            st.error(f"Couldn't search Google Drive: {e}")
            return
    kind = st.radio("Show", DOC_KINDS, horizontal=True, key=f"{key}-docs-kind")
    shown = [f for f in files if f["kind"] == kind]
    if not shown:
        st.info(f"No {kind.lower()} found in Drive for {pick}.")
        return
    for f in shown:
        c1, c2, c3 = st.columns([5, 1, 1])
        c1.markdown(f"**{f['car']}**  \n{f['name']}")
        if f["link"]:
            c2.link_button("Open", f["link"], width="stretch")
        try:
            data, name, mime = download_drive_file(f["id"], f["name"], f["mime"])
            c3.download_button("Download", data, file_name=name, mime=mime,
                               key=f"{key}-dl-{f['id']}", width="stretch")
        except Exception as e:
            c3.caption(f"Download failed: {e}")


# ---------------------------------------------------------------- page
slot = last_refresh_slot()
china, f550, vins, vins_full, f550_vins, china_raw, f550_raw, modified, loaded_at = load_data(slot.isoformat())

t_col, b_col = st.columns([6, 1])
with t_col:
    st.title("China & F-550 Shipments")
with b_col:
    st.write("")
    if st.button("↻ Refresh", width="stretch", help="Read the latest file from Google Drive now"):
        st.cache_data.clear()
        st.rerun()
file_txt = f"{modified:%d/%m/%Y, %H:%M}" if modified else "not available"
st.markdown(f'<p class="sub">File last updated: <b>{file_txt}</b> · '
            f'Loaded here: <b>{loaded_at:%d/%m/%Y, %H:%M}</b></p>', unsafe_allow_html=True)

tab_china, tab_f550 = st.tabs(["China Shipments", "F-550 Shipments"])


def drill_down(key: str, table: pd.DataFrame, raw: pd.DataFrame, vins_full=None):
    """Pick one booking: its shipment lines, every sheet column, and (China) its VINs."""
    st.subheader("Open a shipment")
    if "Contract" not in table.columns:
        table = table.assign(Contract="")
    contract_col = table["Contract"].fillna("").astype(str)
    if contract_col.str.strip().ne("").any():
        tokens = contract_tokens(contract_col)
        labels = contract_labels(table, contract_col, tokens)
        pick_contract = st.multiselect("China contract", tokens, key=f"{key}-contract",
                                       placeholder="All contracts",
                                       format_func=lambda t: labels[t])
        if pick_contract:
            table = table[contract_col.map(
                lambda c: any(t.strip() in pick_contract for t in c.split("&")))]
        contract_documents(key, tokens)
    opts = sorted(b for b in table["Booking #"].unique() if b)
    if not opts:
        st.info("No shipments match this contract.")
        return
    pick = st.selectbox("Booking #", opts, index=None, key=f"{key}-open",
                        placeholder="Pick a booking number to see its details and VINs")
    if not pick:
        return

    lines = table[table["Booking #"] == pick]
    st.markdown(f"**Booking {pick}** · {int(lines['Cars'].sum())} cars · "
                f"{', '.join(sorted(set(lines['Status'])))}")
    st.dataframe(lines.drop(columns=["Year"]), hide_index=True, width="stretch")

    bcol = find_col(raw, "Booking#", "Booking #", "Booking No", "Booking")
    sheet_rows = raw[raw[bcol].map(txt) == pick].dropna(axis=1, how="all")
    with st.expander("Everything in the sheet for this booking", expanded=False):
        st.dataframe(sheet_rows, hide_index=True, width="stretch")

    if vins_full is None:
        return
    cars = (vins_full[vins_full["Booking#"].map(txt) == pick]
            .drop(columns=["Inventory", "SOLD YEAR"], errors="ignore")
            .dropna(axis=1, how="all"))
    st.markdown(f"**VINs in this booking: {len(cars)}**")
    if cars.empty:
        st.caption("No VINs in the China VINs sheet for this booking.")
    else:
        st.dataframe(cars, hide_index=True, width="stretch", height=420)


def render(df: pd.DataFrame, key: str, raw: pd.DataFrame, vins_full=None):
    if df.empty:
        st.warning("ما انقرأ ولا سطر من هاد الشيت. هاي الأعمدة اللي لقيتها:")
        st.write([str(c) for c in raw.columns])
        st.dataframe(raw.head(5), hide_index=True)
        return

    years = sorted([y for y in df["Year"].unique() if y != "No date"], reverse=True)
    options = years + ["All years"]
    this_year = str(dt.datetime.now(TZ).year)
    default = options.index(this_year) if this_year in options else 0

    c1, c2 = st.columns([3, 1])
    with c2:
        year = st.selectbox("Year", options, index=default, key=f"{key}-year")
    with c1:
        status_pick = st.segmented_control(
            "Show", ["All"] + STATUS_ORDER, default="All", key=f"{key}-status",
        ) or "All"

    view = df if year == "All years" else df[df["Year"] == year]
    model_q = st.text_input("Car model", placeholder="e.g. Elantra, Tucson", key=f"{key}-model")
    if model_q.strip():
        view = view[view["Model"].str.contains(model_q.strip(), case=False, regex=False)]
    if view.empty:
        st.warning("No shipments match these filters.")
        return

    # Headline figures (distinct booking numbers)
    cols = st.columns(5)
    kpi(cols[0], nb(view), "All shipments", "booking numbers", "#8a8f98")
    kpi(cols[1], nb(view[view.Status == "Loaded"]), "Loaded", "booking numbers", STATUS_COLORS["Loaded"])
    kpi(cols[2], nb(view[view.Status == "Delivered"]), "Delivered", "booking numbers", STATUS_COLORS["Delivered"])
    kpi(cols[3], nb(view[view.Status == "Other"]), "No status / other", "booking numbers", STATUS_COLORS["Other"])
    kpi(cols[4], int(view["Cars"].sum()), "Cars", "units shipped", "#8a8f98")

    st.write("")
    st.subheader("By destination")
    dest = view.groupby("Destination")["Booking #"].nunique().sort_values()
    fig = go.Figure(go.Bar(
        x=dest.values, y=dest.index, orientation="h", marker_color="#14b8a6",
        text=dest.values, textposition="outside",
        hovertemplate="%{y}: %{x} booking numbers<extra></extra>",
    ))
    fig.update_layout(height=max(140, 34 * len(dest) + 30), margin=dict(l=0, r=30, t=0, b=0),
                      xaxis=dict(visible=False), paper_bgcolor="rgba(0,0,0,0)", plot_bgcolor="rgba(0,0,0,0)")
    st.plotly_chart(fig, width="stretch", config={"displayModeBar": False}, key=f"{key}-dest")

    # Details table
    st.subheader("Shipment details")
    q = st.text_input("Search", placeholder="Search booking, model, consignee, line…",
                      key=f"{key}-q", label_visibility="collapsed")
    table = view if status_pick == "All" else view[view.Status == status_pick]
    if q:
        mask = table.astype(str).apply(lambda col: col.str.contains(q, case=False, regex=False)).any(axis=1)
        table = table[mask]
    table = table.sort_values("Sail date", ascending=False, na_position="last")
    st.caption(f"{nb(table):,} booking numbers · {len(table):,} lines")
    st.dataframe(
        table.drop(columns=["Contract"], errors="ignore"),
        hide_index=True,
        width="stretch",
        height=520,
        column_config={
            "Sail date": st.column_config.DateColumn(format="DD/MM/YYYY"),
            "ETA": st.column_config.DateColumn(format="DD/MM/YYYY"),
            "Cars": st.column_config.NumberColumn(format="%d"),
        },
    )

    drill_down(key, table, raw, vins_full)


def render_vins(v: pd.DataFrame):
    if v.empty:
        st.info("No cars found in the China VINs sheet.")
        return

    # filters
    years = sorted([y for y in v["Year"].unique() if y != "No date"], reverse=True)
    options = ["All years"] + years
    default = options.index(VINS_DEFAULT_YEAR) if VINS_DEFAULT_YEAR in options else 0
    f1, f2, f3 = st.columns([1, 2, 2])
    year = f1.selectbox("Year (order date)", options, index=default, key="vins-year")
    sub = v if year == "All years" else v[v["Year"] == year]
    model_q = st.text_input("Car model", placeholder="e.g. Elantra, Tucson", key="vins-model")
    if model_q.strip():
        sub = sub[sub["Model"].str.contains(model_q.strip(), case=False, regex=False)]

    contracts = sorted(c for c in sub["Contract"].unique() if c)
    pick_c = f2.multiselect("Contract", contracts, key="vins-contract", placeholder="All contracts")
    bookings = sorted(b for b in sub["Booking #"].unique() if b)
    pick_b = f3.multiselect("Booking #", bookings, key="vins-booking", placeholder="All bookings")
    q = st.text_input("Search VIN", placeholder="Paste a VIN or part of it", key="vins-q")
    only_unmatched = st.checkbox("Only cars without a matching China contract", key="vins-unmatched")

    if pick_c:
        sub = sub[sub["Contract"].isin(pick_c)]
    if pick_b:
        sub = sub[sub["Booking #"].isin(pick_b)]
    if only_unmatched:
        sub = sub[sub["Contract matched"] == "No"]
    if q.strip():
        sub = sub[sub["VIN"].str.contains(q.strip().upper(), regex=False)]
    if sub.empty:
        st.warning("No cars match these filters.")
        return

    k = st.columns(4)
    kpi(k[0], len(sub), "Cars", "VINs", "#8a8f98")
    kpi(k[1], sub["Contract"].nunique(), "Contracts", "China contracts", "#14b8a6")
    kpi(k[2], sub["Booking #"].nunique(), "Bookings", "booking numbers", STATUS_COLORS["Loaded"])
    kpi(k[3], int((sub["Contract matched"] == "No").sum()), "No matching contract", "cars",
        STATUS_COLORS["Other"])

    # by booking
    st.subheader("By booking")
    by_b = (sub.groupby(["Booking #", "Contract"], dropna=False)
              .agg(Cars=("VIN", "count"), VINs=("VIN", lambda s: ", ".join(s)))
              .reset_index()
              .sort_values("Cars", ascending=False))
    st.dataframe(
        by_b,
        hide_index=True,
        width="stretch",
        height=280,
        column_config={
            "Cars": st.column_config.NumberColumn(format="%d"),
            "VINs": st.column_config.TextColumn(width="large"),
        },
    )

    # every car
    st.subheader("Cars")
    cols = ["VIN", "Model", "Color", "Contract", "Contract matched", "Booking #", "Status", "Order date"]
    st.dataframe(
        sub[cols].sort_values("Order date", ascending=False, na_position="last"),
        hide_index=True,
        width="stretch",
        height=420,
        column_config={
            "Order date": st.column_config.DateColumn(format="DD/MM/YYYY"),
            "Contract matched": st.column_config.TextColumn("Matches a China contract"),
        },
    )
    st.caption(f"{len(sub):,} car(s) with the filters above")


with tab_china:
    render(china, "china", china_raw, vins_full)
with tab_f550:
    render(f550, "f550", f550_raw, f550_vins)
