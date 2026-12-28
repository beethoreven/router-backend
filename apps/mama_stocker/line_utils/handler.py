"""一則 LINE 事件 → 回什麼。

路由負責驗簽與取出事件，client 負責呼叫 LINE，資料由 stock_utils 與 db 查，
這裡只決定「這則訊息代表什麼、該回哪一句」。

回覆的文字是產品規格的一部分：改字要跟著改測試，也要確認跟 LINE 後台的歡迎訊息一致。
"""

from __future__ import annotations

import logging
import time
from datetime import date, timedelta

from ..db import speakers, users
from . import client
from . import commands
from . import ids
from .images import ImageReply
from ..rejections import rejections
from ..stock_utils import market

log = logging.getLogger(__name__)

# 「群組名單」上標「剛加入」的期限。
_JUST_JOINED = timedelta(days=7)

_PERIOD_TEXT = {12: "年配", 6: "六個月配", 3: "三個月配", 1: "每個月配"}


def mentionees_of(event: dict) -> list[dict]:
    msg = event.get("message") or {}
    return ((msg.get("mention") or {}).get("mentionees")) or []


def text_to_me(event: dict) -> str | None:
    """這則事件如果是在跟 bot 講話，回傳清乾淨的指令文字；不是就回 None。

        私訊  每一則文字都算
        群組  有 tag 我的才算，@mention 那幾段會先挖掉

    ★ 判斷 tag 用 mentionees[].isSelf，不是比對文字。比對文字會被「訊息
      裡剛好提到 bot 的名字」誤觸，而 isSelf 是 LINE 明確告訴我們的。
    """
    if event.get("type") != "message":
        return None
    msg = event.get("message") or {}
    if msg.get("type") != "text":
        return None
    text = msg.get("text") or ""
    source_type = (event.get("source") or {}).get("type")
    if source_type == "user":
        return commands.clean(text)
    if source_type in ("group", "room"):
        mentionees = mentionees_of(event)
        if any(m.get("isSelf") is True for m in mentionees):
            return commands.clean(commands.strip_mentions(text, mentionees))
    return None


def is_my_id(event: dict, text: str) -> bool:
    """私訊問「我的ID」。只在私訊回：群組裡回的話，那串 id 整個群組都看得到。"""
    if (event.get("source") or {}).get("type") != "user":
        return False
    return text.replace(" ", "").upper() in ("我的ID", "MYID")


def track_group_members(event: dict) -> None:
    """群組名單（見 _group_list）跟著群組的進出更新：還沒開通的人記下來，離開或封鎖的刪掉。

        message       群組裡有人說話（不必 tag 我），發話者在 source.userId   → 記
                      （只有手機版發的訊息會附 userId）
        memberJoined  有人加入，新成員在 joined.members[]                     → 記
        memberLeft    有人離開，離開的人在 left.members[]                     → 刪（只刪記在這個群組的）
        leave         bot 被移出群組，source 裡只有 groupId                   → 刪掉這個群組的所有人
        unfollow      有人封鎖 bot（一對一的事件，source 是那個人）           → 刪

    記：同一個人一天最多記一次——那一次會多打一支 LINE API 查名字、連一次資料庫；同一天之內
    他說的其他每一句都直接略過。所有人加起來一天也有上限（見 db/speakers.py 的「一天最多連幾次資料庫」）。

    ID 一律先過 ids 的形狀檢查，形狀不對的當作沒有：它們會拿去組 LINE API 的網址、寫進資料庫。

    ★ 每一則都在自己的執行緒處理，LINE 也不保證照順序送到。記一個人要好幾秒，這段時間他可能就離開了，
      所以離開先記下時間（speakers.mark_left），記之前與記完之後都對一次。
    """
    kind = event.get("type")
    source = event.get("source") or {}
    # 事件發生的時刻（毫秒）；沒有就用現在。
    at = event.get("timestamp")
    if not isinstance(at, int):
        at = int(time.time() * 1000)
    if kind == "unfollow":
        uid = ids.user_id(source.get("userId"))
        if uid:
            speakers.mark_left(uid, None, at)
            speakers.forget([uid])
        return
    if source.get("type") != "group":
        return
    group_id = ids.group_id(source.get("groupId"))
    if kind == "leave":
        if group_id:
            speakers.mark_left(None, group_id, at)
            speakers.forget_group(group_id)
        return
    if kind == "memberLeft":
        if group_id:
            members = (event.get("left") or {}).get("members") or []
            gone = sorted({ids.user_id(m.get("userId")) for m in members if m.get("type") == "user"} - {None})
            for uid in gone:
                speakers.mark_left(uid, group_id, at)
            speakers.forget(gone, group_id=group_id)
        return
    if kind == "message":
        found = [(source.get("userId"), "message")]
    elif kind == "memberJoined":
        members = (event.get("joined") or {}).get("members") or []
        found = [(m.get("userId"), "joined") for m in members if m.get("type") == "user"]
    else:
        return
    for raw_uid, via in found:
        uid = ids.user_id(raw_uid)
        if not uid or users.on_list(uid) or speakers.has_left(uid, group_id, at):
            continue
        if speakers.daily_limit_reached() or not speakers.claim(uid):
            continue
        try:
            name = client.group_member_name(group_id, uid) if group_id else None
            speakers.record(uid, group_id, name, via)
        finally:
            speakers.release(uid)
        if speakers.has_left(uid, group_id, at):
            speakers.forget([uid], group_id=group_id)


def _group_list() -> str:
    people = speakers.pending()
    if not people:
        return ("群組裡還沒有「說過話或剛加入、但還沒開通」的人。\n"
                "請對方用手機在群組裡隨便說一句話，再問我一次。")
    lines = ["群組裡還沒開通的人（最近的在前）："]
    for name, uid, via, seen_at in people:
        label = name or "（查不到名字）"
        # via 記的是第一次看到他是哪一種，之後不會變；不加期限的話，一個人
        # 進群後說過再多話都還標「剛加入」。
        if via == "joined" and market.now() - seen_at <= _JUST_JOINED:
            label += "（剛加入）"
        lines += ["", label, uid]
    return "\n".join(lines)


def handle_command(text: str, *, sender: str | None, private: bool,
                   dry_run: bool = False) -> str | ImageReply:
    """處理一段已經清乾淨的指令文字，回傳要回覆的東西。

    多半是幾行字；走勢回的是 ImageReply，由 app.py 換成圖片訊息——網址要在
    請求裡才組得出來，這一層不碰 HTTP。

    ★ 不論看不看得懂都回一句——傳了訊息卻沒有任何反應，使用者無從判斷是
      「格式錯」還是「bot 死了」。資料來源掛掉時也一樣要回。
    """
    # ★ 權限排在**所有判斷之前**。這個 bot 只給綁定過的人用：沒開通的人不管
    #   傳什麼都回同一句，連格式列表都不給。名單讀不到（資料庫連不上）時不知道
    #   對方有沒有開通，回另一句：不能讓已開通的人以為自己被停權。
    access = users.access(sender)
    if access == users.UNKNOWN:
        return commands.ACCESS_UNKNOWN
    if access != users.ALLOWED:
        if not dry_run:
            rejections.note("沒有權限")
        return commands.NO_PERMISSION

    # 只在私訊回：群組裡回的話，別人的 userId 整個群組都看得到。
    if private and text.replace(" ", "") == commands.GROUP_LIST:
        if dry_run:
            # 試跑的「誰在問」是呼叫的人自己填的（見 app.py）。股價是公開資料，冒充誰都一樣；
            # 群組名單是別人的 userId 與名字，不能交給一個自己說是誰就是誰的入口。
            return commands.DRY_RUN_NO_GROUP_LIST
        try:
            return _group_list()
        except Exception as exc:  # noqa: BLE001 - 見上面：一定要回一句（名單在資料庫裡）
            log.warning("查詢失敗（群組名單）：%s", type(exc).__name__, exc_info=True)
            return commands.UNAVAILABLE

    kind, payload = commands.parse(text)
    if kind == commands.UNKNOWN:
        return commands.USAGE
    try:
        return _answer(kind, payload)
    except Exception as exc:  # noqa: BLE001 - 見上面：一定要回一句
        # ★ 不記使用者打的字（router-backend 的規則），只記查的是哪一種與例外。
        log.warning("查詢失敗（%s）：%s", kind, type(exc).__name__, exc_info=True)
        return commands.UNAVAILABLE


def _answer(kind: str, payload: dict) -> str | ImageReply:
    wanted = payload["symbol"]
    if "name" in wanted:
        sym = market.by_name(wanted["name"])
    else:
        # 沒有這個代號時當名稱找：有的公司名稱全是英數字。
        sym = market.by_code(wanted["code"]) or market.by_name(wanted["code"])
    if sym is None:
        # 找不到就直接回格式說明，前面不加「找不到『xx』這支股票」那一句：
        # 讀者包含不熟悉手機的人，每一則回覆只放必要的資訊。
        return commands.USAGE

    if kind == commands.BAD_DIVIDEND:
        return commands.DIVIDEND_USAGE
    if kind == commands.TREND:
        return ImageReply.trend(sym.code)

    if kind == commands.PRICE:
        intraday, current, backup = market.price(sym)
        label = "盤中即時價" if intraday else "當前收盤價"
        return _with_backup_note(f"{label}：{_num(current)}", backup)

    # 利率、配息不一定用得到現價：個股的殖利率用官方的表（只有表上沒有這支時才要），已經公告金額的
    # 配息只要股數。所以現價問不到不能讓整則跟著失敗；真的用得到卻沒有時，下面會拋錯。
    try:
        _, current, backup = market.price(sym)
    except Exception as exc:  # noqa: BLE001
        log.info("%s：現價問不到（%s）", kind, type(exc).__name__)
        current, backup = None, False

    history = market.payouts(sym)
    months = market.period_months(history)

    if kind == commands.RATE:
        rate = market.yield_percent(sym, history, current)
        how = _PERIOD_TEXT[months] if months else "近兩年沒有配息"
        # 用的是官方殖利率時，現價從哪裡來都不影響這一則，不必標。
        used_current = market.official_yield(sym) is None
        return _with_backup_note(f"配息方式：{how}\n預估年利率：{_num(rate)}%",
                                 backup and used_current)

    return _with_backup_note(_dividend(sym, payload["holding"], current, history, months), backup)


# 價格來自非官方的備用來源（Yahoo 股市）時，接在回覆最後一行。
BACKUP_NOTE = "※ 證交所暫時連不上，價格改用 Yahoo 股市的資料"


def _with_backup_note(text: str, backup: bool) -> str:
    return f"{text}\n{BACKUP_NOTE}" if backup else text


def _dividend(sym: market.Symbol, holding: tuple[str, float], current: float | None,
              history: list[market.Payout], months: int | None) -> str:
    """「配息」的三種回法：都公告了、只公告日期、都還沒公告。"""
    if not months:
        return "這支股票近兩年沒有配息紀錄。"

    unit, amount = holding
    if unit == "shares":
        shares = amount
    elif current:
        shares = amount / current
    else:
        return "現在查不到股價，沒辦法把金額換算成股數。改用「500股」或「3張」的寫法試試。"

    def estimate() -> float:
        # 還沒公告金額時的估法：殖利率是一年的，除以一年配幾次就是
        # 一期的利率，再乘上手上那些股票現在值多少。
        if not current:
            # 不能當成 0 去算：回出去的「0 元」會被讀成這次不配息。
            raise LookupError(f"{sym.code} 沒有現價，估不出配息金額")
        return shares * current * market.yield_percent(sym, history, current) / 100 / (12 // months)

    nxt = market.next_payout(history)
    if nxt is None:
        guess = market.guess_next_pay_date(history, months)
        return (
            "下次配息日：尚未公告\n"
            f"預期配息金額：{_money(estimate())}\n"
            f"非官方預估配息日：{_date(guess) if guess else '無法預估'}"
        )

    if nxt.pay_date is None:
        # 包括「已經除息、官方還沒公布發放日」那一種（見 market.next_payout），
        # 這時下面的「最晚何時前要購入」會標（已過）。
        first = "下次配息日：尚未公告"
    elif nxt.pay_estimated:
        # 上櫃 ETF 的發放日官方要到除息後才公布，這裡是用上次的間隔推的。
        first = f"ETF推估下次配息日：約 {_date(nxt.pay_date)}"
    else:
        first = f"下次配息日：{_date(nxt.pay_date)}"

    if nxt.cash is None:
        first += "，金額尚未公告"
        second = estimate()
    else:
        second = shares * nxt.cash

    last = f"最晚何時前要購入：{_date(nxt.ex_date)}"
    if nxt.ex_date <= market.now().date():
        # 除息日當天買已經領不到。錢還沒入帳所以仍然是「下次配息」，
        # 但要講清楚現在買來不及了。
        last += "（已過）"
    return f"{first}\n預期配息金額：{_money(second)}\n{last}"


def _num(x: float) -> str:
    """2500.0 → '2,500'；57.05 → '57.05'；最多兩位小數，不留尾巴的 0。"""
    s = f"{x:,.2f}"
    return s.rstrip("0").rstrip(".") if "." in s else s


def _money(x: float) -> str:
    # 一百元以上的零頭沒有意義；小金額留到角分，不然 0.4 元會變成 0。
    return f"{x:,.0f} 元" if x >= 100 else f"{_num(x)} 元"


def _date(d: date) -> str:
    return f"{d.year}/{d.month}/{d.day}"
