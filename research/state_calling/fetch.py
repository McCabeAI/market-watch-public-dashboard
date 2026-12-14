"""Download the public FRED series the tests read into ``data/``. Run by hand; nothing in Market Watch calls this."""
import os
import subprocess
import sys

from common import DATA

SERIES = [
    "UNRATE", "LRUNTTTTCAM156S", "LRUNTTTTAUM156S", "USREC",
    "GDPC1", "PCE", "PCEPI", "RSAFS", "RRSFS", "DSPIC96", "UMCSENT", "INDPRO", "CFNAIMA3", "PAYEMS",
    "BSCICP03USM665S", "CSCICP03USM665S",
    "NGDPRSAXDCCAQ", "NAEXKP02CAQ189S", "CSCICP03CAM665S", "BSCICP03CAM665S",
    "NGDPRSAXDCAUQ", "NAEXKP02AUQ189S", "CSCICP03AUM665S", "BSCICP03AUM665S",
]

if __name__ == "__main__":
    os.makedirs(DATA, exist_ok=True)
    failed = []
    for sid in SERIES:
        out = os.path.join(DATA, f"fred_{sid}.csv")
        r = subprocess.run(
            ["curl", "-sS", "-L", "--compressed", "-m", "60", "-A", "curl/8.5.0", "-o", out, "-w", "%{http_code}",
             f"https://fred.stlouisfed.org/graph/fredgraph.csv?id={sid}"],
            capture_output=True, text=True,
        )
        if r.stdout.strip() != "200":
            failed.append(sid)
    print("failed:", failed or "none")
    sys.exit(1 if failed else 0)
