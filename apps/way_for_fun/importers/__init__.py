"""本機的資料匯入 CLI（cli.py）。只在本機跑，routes 從不 import 這個套件。

為什麼不做成給 cron 打的 API：不用多一把 JOB_TOKEN、不受 gunicorn 120 秒逾時限制、Render 不用處理
十幾 MB 的 JSON，LLM 套件和金鑰也不用上 Render。代價是每月要手動跑一次（README 有步驟）。
"""
