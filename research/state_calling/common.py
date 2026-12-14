"""Shared helpers for the state-calling tests. Pure pandas, no Market Watch imports, no network."""
import os
import types

import pandas as pd

HERE = os.path.dirname(os.path.abspath(__file__))
DATA = os.environ.get("STATE_CALLING_DATA", os.path.join(HERE, "data"))
RESULTS = os.path.join(HERE, "results")


def _fred(hdir, sid):
    """One FRED series from ``fred_<id>.csv`` (two columns: date, value). Empty series when the file is absent."""
    f = os.path.join(hdir, f"fred_{sid}.csv")
    if not os.path.exists(f):
        return pd.Series(dtype=float)
    d = pd.read_csv(f)
    d.columns = ["d", "v"]
    return pd.Series(pd.to_numeric(d.v, errors="coerce").values, index=pd.to_datetime(d.d, errors="coerce")).dropna()


def _m(s):
    """Index on the first day of the reference month."""
    s = s.copy()
    s.index = s.index.to_period("M").to_timestamp()
    return s[~s.index.duplicated(keep="last")]


def _avail(s, k):
    """Shift a series ``k`` months later: the month its value could first have been read."""
    s = s.copy()
    s.index = s.index + pd.DateOffset(months=k)
    return s


RT = types.SimpleNamespace(_m=_m, _avail=_avail)
RGM = types.SimpleNamespace(_fred=_fred)
