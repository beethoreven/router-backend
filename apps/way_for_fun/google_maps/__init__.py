"""呼叫 Google Maps Platform（Places API (New)、Routes API）。共用的部分在 client.py。

★ 子套件刻意不叫 google：會跟 google-auth 這類套件的 google 命名空間搞混。
★ Google 的內容（名稱、地址、營業時間、路線時間）只在一個請求裡用，不寫進資料庫、不跨請求保留；
  只有 place_id 可以留（由前端存在瀏覽器）。
"""
