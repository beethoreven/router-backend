"""被擋下的請求：只計數，一分鐘最多寫一行 log（shared.rejections）。

沒有這一行的話，有人在試簽章、或沒開通的人一直傳訊息時，log 裡什麼都看不到。
★ 只有原因與次數，不記是誰、也不記傳了什麼。
"""

from __future__ import annotations

from shared.rejections import RejectionLog

rejections = RejectionLog("mama-stocker")
