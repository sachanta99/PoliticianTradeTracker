from datetime import date, timedelta

import pandas as pd
import streamlit as st

from PoliticianTradeTracker import load_all_trades


st.set_page_config(page_title="Politician Trade Explorer", layout="wide")
st.title("Politician Trade Explorer")
st.caption("Filter trades by politician and date range")


@st.cache_data(ttl=3600)
def get_trade_dataframe() -> pd.DataFrame:
    trades = load_all_trades()
    rows = []
    for t in trades:
        rows.append(
            {
                "chamber": t.get("chamber", ""),
                "politician": t.get("politician", "Unknown"),
                "party": t.get("party", ""),
                "state": t.get("state", ""),
                "ticker": t.get("ticker", "N/A"),
                "asset": t.get("asset", ""),
                "asset_sector": t.get("asset_sector", "Unknown"),
                "type": t.get("type", "Unknown"),
                "amount_raw": t.get("amount_raw", ""),
                "amount": float(t.get("amount", 0) or 0),
                "trade_date": t.get("trade_date"),
                "filed_date": t.get("filed_date"),
                "date_issue": t.get("date_issue", ""),
            }
        )

    df = pd.DataFrame(rows)
    if df.empty:
        return df

    df["trade_date"] = pd.to_datetime(df["trade_date"], errors="coerce").dt.date
    df["filed_date"] = pd.to_datetime(df["filed_date"], errors="coerce").dt.date
    df["asset_sector"] = df["asset_sector"].fillna("Unknown")
    df["effective_date"] = df["trade_date"].fillna(df["filed_date"])
    return df


def build_asset_summary(filtered: pd.DataFrame) -> pd.DataFrame:
    if filtered.empty:
        return pd.DataFrame(
            columns=[
                "politician",
                "asset",
                "asset_sector",
                "buy_date",
                "sell_date",
                "buy_value",
                "sell_value",
                "net_profit_est",
            ]
        )

    group_cols = ["politician", "asset", "asset_sector"]

    buys = (
        filtered[filtered["type"] == "Buy"]
        .groupby(group_cols, as_index=False)
        .agg(buy_date=("trade_date", "max"), buy_value=("amount", "sum"))
    )
    sells = (
        filtered[filtered["type"] == "Sell"]
        .groupby(group_cols, as_index=False)
        .agg(sell_date=("trade_date", "max"), sell_value=("amount", "sum"))
    )

    summary = buys.merge(sells, on=group_cols, how="outer")
    summary["buy_value"] = summary["buy_value"].fillna(0.0)
    summary["sell_value"] = summary["sell_value"].fillna(0.0)
    summary["net_profit_est"] = summary["sell_value"] - summary["buy_value"]
    summary = summary.sort_values(["net_profit_est", "sell_value"], ascending=[False, False])
    return summary


def filter_frame(df: pd.DataFrame, selected_politicians: list[str], selected_parties: list[str], start_dt: date, end_dt: date, date_basis: str) -> pd.DataFrame:
    if df.empty:
        return df

    work = df.copy()
    date_col = "trade_date" if date_basis == "Trade Date" else "filed_date"

    work = work[work[date_col].notna()]
    work = work[(work[date_col] >= start_dt) & (work[date_col] <= end_dt)]

    if selected_parties:
        work = work[work["party"].isin(selected_parties)]

    if selected_politicians:
        work = work[work["politician"].isin(selected_politicians)]

    return work


def main() -> None:
    df = get_trade_dataframe()
    if df.empty:
        st.warning("No trades found. Check your data sources or local fallback files.")
        return

    min_date = df["effective_date"].dropna().min()
    max_date = df["effective_date"].dropna().max()

    with st.sidebar:
        st.header("Filters")
        date_basis = st.radio("Date Basis", options=["Trade Date", "Filed Date"], index=0)

        all_chambers = sorted(df["chamber"].dropna().unique().tolist())
        selected_chambers = st.multiselect("Source", options=all_chambers, default=all_chambers)

        start_dt = st.date_input("Start Date", value=min_date, min_value=min_date, max_value=max_date)
        end_dt = st.date_input("End Date", value=max_date, min_value=min_date, max_value=max_date)

        pol_base = df[df["chamber"].isin(selected_chambers)] if selected_chambers else df.iloc[0:0]

        all_parties = sorted(pol_base["party"].dropna().replace("", pd.NA).dropna().unique().tolist())
        selected_parties = st.multiselect("Party", options=all_parties)

        party_base = pol_base[pol_base["party"].isin(selected_parties)] if selected_parties else pol_base
        all_politicians = sorted(party_base["politician"].dropna().unique().tolist())
        selected_politicians = st.multiselect("Politician", options=all_politicians)

        st.divider()
        recent_days = st.selectbox("Recent window (days)", options=[7, 14, 30, 60, 90], index=2)

    if start_dt > end_dt:
        st.error("Start Date must be on or before End Date.")
        return

    # Data health panel makes it explicit which sources are currently populated.
    chamber_counts = (
        df.groupby("chamber", as_index=False)
        .agg(trades=("chamber", "size"), politicians=("politician", "nunique"))
        .sort_values("trades", ascending=False)
    )
    st.subheader("Data Coverage")
    st.dataframe(chamber_counts, use_container_width=True)

    if not ("House" in chamber_counts["chamber"].values and "Senate" in chamber_counts["chamber"].values):
        st.warning(
            "Congressional datasets are currently empty/unavailable, so results may only show Executive entries. "
            "Populate House/Senate local files or provide working mirrors to see multiple politicians."
        )

    bad_dates = df[df["date_issue"] != ""]
    if not bad_dates.empty:
        with st.expander(f"{len(bad_dates)} trades with impossible trade dates (left out of Trade Date views)"):
            st.dataframe(
                bad_dates[["chamber", "politician", "ticker", "asset", "type", "amount_raw", "filed_date", "date_issue"]],
                use_container_width=True,
            )

    if selected_chambers:
        df = df[df["chamber"].isin(selected_chambers)]
    else:
        df = df.iloc[0:0]

    filtered = filter_frame(df, selected_politicians, selected_parties, start_dt, end_dt, date_basis)
    asset_summary = build_asset_summary(filtered)

    col1, col2, col3, col4 = st.columns(4)
    col1.metric("Trades", f"{len(filtered):,}")
    col2.metric("Buys", f"{(filtered['type'] == 'Buy').sum():,}")
    col3.metric("Sells", f"{(filtered['type'] == 'Sell').sum():,}")
    col4.metric("Net Profit Est.", f"${asset_summary['net_profit_est'].sum():,.0f}")

    # ── Recent Trades ──────────────────────────────────────────────────────────
    recent_cutoff = date.today() - timedelta(days=recent_days)
    date_col = "trade_date" if date_basis == "Trade Date" else "filed_date"
    recent = filtered[filtered[date_col].notna() & (filtered[date_col] >= recent_cutoff)]

    recent_view_cols = ["chamber", "politician", "party", "state", "ticker", "asset", "type", "trade_date", "filed_date", "amount_raw"]
    st.subheader(f"Recent Trades — last {recent_days} days ({recent_cutoff} → today)")
    if recent.empty:
        st.info(f"No trades found in the last {recent_days} days. The most recent data is from {max_date}.")
    else:
        rc1, rc2, rc3 = st.columns(3)
        rc1.metric("Recent Trades", f"{len(recent):,}")
        rc2.metric("Recent Buys", f"{(recent['type'] == 'Buy').sum():,}")
        rc3.metric("Recent Sells", f"{(recent['type'] == 'Sell').sum():,}")
        st.dataframe(
            recent[recent_view_cols].sort_values(date_col, ascending=False),
            use_container_width=True,
        )

    st.subheader("Trades Over Time")
    series = (
        filtered.groupby(date_col, as_index=False)["amount"]
        .sum()
        .rename(columns={"amount": "estimated_value"})
        .sort_values(date_col)
    )
    if not series.empty:
        st.line_chart(series.set_index(date_col)["estimated_value"])
    else:
        st.info("No trades in the selected range.")

    st.subheader("By Politician")
    by_pol = (
        filtered.groupby("politician", as_index=False)
        .agg(
            trades=("politician", "size"),
            buys=("type", lambda s: (s == "Buy").sum()),
            sells=("type", lambda s: (s == "Sell").sum()),
            estimated_value=("amount", "sum"),
        )
        .sort_values(["estimated_value", "trades"], ascending=[False, False])
    )
    st.dataframe(by_pol, use_container_width=True)

    st.subheader("By Asset (Buy Date / Sell Date / Net Profit)")
    st.dataframe(asset_summary, use_container_width=True)

    st.subheader("Filtered Trades")
    view_cols = [
        "chamber",
        "politician",
        "party",
        "state",
        "ticker",
        "asset",
        "asset_sector",
        "type",
        "trade_date",
        "filed_date",
        "amount_raw",
        "amount",
    ]
    st.dataframe(filtered[view_cols].sort_values(date_col, ascending=False), use_container_width=True)

    csv_data = filtered[view_cols].to_csv(index=False).encode("utf-8")
    st.download_button("Download Filtered CSV", data=csv_data, file_name="filtered_trades.csv", mime="text/csv")


if __name__ == "__main__":
    main()
