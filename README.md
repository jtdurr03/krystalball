# KrystalBall2 (Simulation Only)

KrystalBall2 is a **passive, news-driven paper trading bot**. It:
- Pulls market/investing news daily
- Generates **simulated** trades starting from **$10,000**
- Tracks a paper portfolio with **explicit transaction costs**
- Posts (or dry-runs) a daily update thread to X (Twitter)

**Important:** This is **not** real trading. No broker integration. No guaranteed profits.  
Every post must end with: **“Simulated paper portfolio. Not financial advice.”**

---

## Repo location (current)
Windows dev path: `D:\krystalball2`

Linux target: Kubuntu 24/7, timezone `America/Chicago` (systemd timers later).

---

## Requirements
- Python **3.11+**
- `pip`
- (Optional) `git`

---

## Install (Windows PowerShell)

From `D:\krystalball2`:

```powershell
py -3.11 -m venv .venv
.\.venv\Scripts\Activate.ps1
python -m pip install --upgrade pip
pip install -e .
