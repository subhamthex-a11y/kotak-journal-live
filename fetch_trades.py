import json
import os
from datetime import datetime
import firebase_admin
from firebase_admin import credentials, db
from neo_api_client import NeoAPI
import pandas as pd
import pyotp

# Load secrets from GitHub Actions environment
CONSUMER_KEY = os.environ["KOTAK_CONSUMER_KEY"]
MOBILE = os.environ["KOTAK_MOBILE_NUMBER"]
UCC = os.environ["KOTAK_UCC"]
MPIN = os.environ["KOTAK_MPIN"]
TOTP_SECRET = os.environ["KOTAK_TOTP_SECRET"].replace(" ", "")
FIREBASE_URL = os.environ["FIREBASE_DB_URL"]
FIREBASE_CRED_JSON = os.environ["FIREBASE_CREDENTIALS"]

# Initialize Firebase Admin
cred = credentials.Certificate(json.loads(FIREBASE_CRED_JSON))
firebase_admin.initialize_app(cred, {"databaseURL": FIREBASE_URL})


def detect_index(symbol):
  s = str(symbol).upper()
  for idx in ["BANKNIFTY", "FINNIFTY", "MIDCPNIFTY", "SENSEX", "NIFTY"]:
    if idx in s:
      return idx
  return "OTHER"


def main():
  # Auto-login to Kotak Neo
  totp = pyotp.TOTP(TOTP_SECRET).now()
  client = NeoAPI(
      environment="prod",
      access_token=None,
      neo_fin_key=None,
      consumer_key=CONSUMER_KEY,
  )
  client.totp_login(mobile_number=MOBILE, ucc=UCC, totp=totp)
  client.totp_validate(mpin=MPIN)

  rep = client.trade_report()
  data = rep.get("data", []) if isinstance(rep, dict) else []
  if not data:
    print("Aaj koi executed trade nahi mila:", rep)
    return

  df = pd.DataFrame(data)
  raw_dates = df.get(
      "flDt", pd.Series([datetime.now().strftime("%Y-%m-%d")] * len(df))
  )
  df["Date"] = (
      pd.to_datetime(raw_dates, errors="coerce", dayfirst=True)
      .dt.strftime("%Y-%m-%d")
      .fillna(datetime.now().strftime("%Y-%m-%d"))
  )
  df["Fill_Time"] = df.get("flTm", "-").astype(str)
  df["Symbol"] = df.get("trdSym", "UNKNOWN")
  df["Index"] = df["Symbol"].apply(detect_index)
  df["Qty"] = pd.to_numeric(df.get("fldQty", 0), errors="coerce").fillna(0)
  df["Price"] = pd.to_numeric(df.get("avgPrc", 0), errors="coerce").fillna(0)
  df["Type"] = df.get("trnsTp", "").astype(str).str.upper()
  df["Signed_Cashflow"] = df.apply(
      lambda r: (r["Qty"] * r["Price"])
      if "S" in r["Type"]
      else -(r["Qty"] * r["Price"]),
      axis=1,
  )

  sym_grp = (
      df.groupby(["Date", "Index", "Symbol"])
      .agg(
          Entry_Time=("Fill_Time", "min"),
          Exit_Time=("Fill_Time", "max"),
          Total_Qty=("Qty", lambda x: int(x.sum() / 2)),
          Fills=("Symbol", "count"),
          Gross_PnL=("Signed_Cashflow", "sum"),
      )
      .reset_index()
  )
  sym_grp["Est_Charges"] = sym_grp["Fills"] * 15
  sym_grp["Net_PnL"] = sym_grp["Gross_PnL"] - sym_grp["Est_Charges"]
  sym_grp["Trades"] = (sym_grp["Fills"] // 2).clip(lower=1)

  # Push each date to Firebase under /journal/YYYY-MM-DD
  for date_str, group in sym_grp.groupby("Date"):
    records = group.to_dict(orient="records")
    db.reference(f"journal/{date_str}").set(records)
    print(f"Synced {len(records)} symbols for {date_str} to Firebase.")

  db.reference("meta/last_sync").set(datetime.now().strftime("%Y-%m-%d %H:%M:%S"))


if __name__ == "__main__":
  main()
