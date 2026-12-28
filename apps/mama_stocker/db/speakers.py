"""在群組裡說過話或剛加入、還沒開通的人（為什麼要記，見 db/schema.py）。

## 留多久

    開通了            刪（users 表裡有這個 userId，不論啟用或停用）
    90 天沒再出現      刪
    離開群組          刪，但只刪記在那個群組底下的（他可能還在別的群組）
    bot 被移出群組    刪掉記在那個群組底下的所有人
    封鎖 bot          刪；之後他在群組裡說話，還是會再被記：那時看得到的就是他在群組裡

前兩種沒有對應的事件，所以每次讀寫這張表都先順手刪一次（_prune）：記人、查名單、處理離開或
封鎖都會。過期的列會留到下一次有人讀寫為止；但查名單一定先刪過，名單上不會出現該刪的人。

## 一天最多連幾次資料庫

這些事件誰都送得出來，而且可以一直重複：反覆退出又加入、封鎖又解除、把 bot 拉進群組又移出。每一次都連
資料庫的話，一個人就能讓資料庫一直醒著（Neon 每被叫醒一次至少醒五分鐘，算用量）。所以：

    記人  所有人加起來一天最多 RECORDS_PER_DAY 次，同一個人一天最多一次（_RECORD_EVERY）
    刪人  表裡有他才連（_rows）。要先記過才有得刪，所以「記」有上限，「刪」就有上限

## 離開的人一定要刪掉

離開的事件 LINE 只送一次，錯過就要等 90 天。兩種會漏掉的情況：

    刪的時候資料庫連不上      留在 _owed，下一次連得上（記人、查名單、刪別人）時先刪掉
    記到一半他就離開了        先處理完的是「離開」，那時表裡還沒有他；記完之後再對一次時間（has_left）
"""

from __future__ import annotations

import threading
import time
from collections.abc import Iterable
from datetime import datetime

from shared.quota import DailyCounter

from . import connection

# 多久沒再出現就刪。
KEEP_DAYS = 90

# 所有群組、所有人加起來，一天最多記幾次（台北時間）。查名單一次也只列二十個。
RECORDS_PER_DAY = 20
_records = DailyCounter(lambda: RECORDS_PER_DAY)
_EVERYONE = "everyone"   # DailyCounter 照鍵計數；這裡所有人共用一個

# 同一個人在這個行程裡，隔多久才再記一次（更新 seen_at 與名字）。
#
# 群組裡同一個人會講很多句，不必每一句都連一次資料庫。但也不能整個行程只記一次：服務可以連續
# 跑好幾個月不重啟，seen_at 會停在第一次看到的那天，人明明一直在說話，90 天後卻被當成沒出現而
# 刪掉，而且因為這個行程記得「記過了」，要等到重啟才會再記。一天記一次，seen_at 最多差一天。
_RECORD_EVERY = 86400

# userId → 這個行程上次記他的時刻（monotonic）。重新部署後會清空，那時每個人再記一次而已。
# 多條執行緒同時處理 webhook，清舊的時候要走過整份，所以要鎖。
_recorded: dict[str, float] = {}
_recorded_lock = threading.RLock()
# 正在記的人。他同時送來好幾句時只有第一句去記，不然每一句都會用掉一次當天的次數。
_recording: set[str] = set()

# 離開了的：(userId, groupId)。None 是「不管哪個群組」（封鎖 bot）或「不管是誰」（bot 被移出群組）。
_Left = tuple[str | None, str | None]
# → 離開那個事件的時刻（毫秒）。最多記 _LEFT_MAX 筆，忘掉最舊的：有人可以一直反覆進出。
_left: dict[_Left, int] = {}
_LEFT_MAX = 1000

# 表裡有誰：userId → 記在哪個群組。第一次要刪人時從資料庫讀一次，之後跟著這個行程的寫入更新。
# 可以多、不能少：多的（已經在別處刪掉的）只會讓刪除白連一次，少了就會該刪的沒刪。
_rows: dict[str, str | None] | None = None
_rows_lock = threading.Lock()
# 該刪、還沒刪成的（資料庫連不上），最多 _LEFT_MAX 筆。跟 _rows 用同一把鎖。
_owed: list[_Left] = []


def already_recorded(line_user_id: str) -> bool:
    """這個人在 _RECORD_EVERY 之內記過了。"""
    with _recorded_lock:
        at = _recorded.get(line_user_id)
    return at is not None and time.monotonic() - at < _RECORD_EVERY


def claim(line_user_id: str) -> bool:
    """這個人現在要不要記。一天之內記過了、或另一則訊息正在記他，是 False；是 True 的記完要 release。"""
    with _recorded_lock:
        if line_user_id in _recording or already_recorded(line_user_id):
            return False
        _recording.add(line_user_id)
        return True


def release(line_user_id: str) -> None:
    with _recorded_lock:
        _recording.discard(line_user_id)


def mark_left(line_user_id: str | None, group_id: str | None, at: int) -> None:
    """記下誰在什麼時刻離開了哪個群組（None 的意思見 _Left）。要在刪除之前呼叫。"""
    key = (line_user_id, group_id)
    with _recorded_lock:
        _left[key] = max(at, _left.pop(key, at))
        while len(_left) > _LEFT_MAX:
            del _left[next(iter(_left))]


def has_left(line_user_id: str, group_id: str | None, at: int) -> bool:
    """at 那一刻（或更晚）他離開了這個群組。之後又回來的，事件的時刻比較晚，不算。"""
    with _recorded_lock:
        return any(_left.get(key, at - 1) >= at
                   for key in ((line_user_id, group_id), (line_user_id, None), (None, group_id)))


def daily_limit_reached() -> bool:
    """今天記的次數用完了：現在記也不會寫入，不必先去問 LINE 他的名字。"""
    return _records.used(_EVERYONE) >= RECORDS_PER_DAY


def _remember(line_user_id: str) -> None:
    now = time.monotonic()
    with _recorded_lock:
        # 順手清掉超過 _RECORD_EVERY 的：這份記憶只留最近一天出現過的人，不會一直長大。
        for uid in [u for u, at in _recorded.items() if now - at >= _RECORD_EVERY]:
            del _recorded[uid]
        _recorded[line_user_id] = now


def _prune(cur) -> None:
    """刪掉開通了的人，以及 KEEP_DAYS 天沒再出現的人（見開頭「留多久」）。"""
    cur.execute("DELETE FROM group_speakers s USING users u WHERE u.line_user_id = s.line_user_id")
    cur.execute("DELETE FROM group_speakers WHERE seen_at < now() - %s * interval '1 day'",
                (KEEP_DAYS,))


def _covers(left: _Left, line_user_id: str, group_id: str | None) -> bool:
    who, where = left
    return who in (None, line_user_id) and where in (None, group_id)


def _owing() -> list[_Left]:
    """該刪、還沒刪成的有哪些。要在開連線之前拿：等鎖的時候不能佔著連線的名額。"""
    with _rows_lock:
        return list(_owed)


def _pay(cur, owed: list[_Left]) -> None:
    """把 owed 刪掉。交易成功之後要呼叫 _paid 劃掉。"""
    for who, where in owed:
        cur.execute("DELETE FROM group_speakers WHERE (%s::text IS NULL OR line_user_id = %s)"
                    "   AND (%s::text IS NULL OR group_id = %s)", (who, who, where, where))


def _paid(owed: list[_Left]) -> None:
    with _rows_lock:
        _owed[:] = [left for left in _owed if left not in owed]
    _forget_recorded(who for who, _ in owed if who)


def _forget_recorded(line_user_ids: Iterable[str]) -> None:
    """這個行程也要忘掉：不然他再說話時會被當成「今天記過了」而不再記。"""
    with _recorded_lock:
        for uid in line_user_ids:
            _recorded.pop(uid, None)


def record(line_user_id: str, group_id: str | None, name: str | None, via: str) -> None:
    """via 是 'message'（說了話）或 'joined'（剛加入）。今天的次數用完了就不記。"""
    if not _records.try_take(_EVERYONE):
        return
    owed = _owing()
    try:
        with connection.connection() as conn:
            with conn.cursor() as cur:
                _pay(cur, owed)     # 先刪再寫：他可能就是離開之後又回來的
                cur.execute(
                    """
                    INSERT INTO group_speakers (line_user_id, name, group_id, via)
                    VALUES (%s, %s, %s, %s)
                    ON CONFLICT (line_user_id) DO UPDATE
                       SET name = COALESCE(EXCLUDED.name, group_speakers.name),
                           group_id = EXCLUDED.group_id,
                           seen_at = now()
                    """,
                    (line_user_id, name, group_id, via),
                )
                # 寫入之後才刪：停用中的人（users 裡有、但不是啟用中）也會走到這裡，剛寫入的
                # 那一列要在同一個交易裡刪掉。
                _prune(cur)
    except Exception:
        _records.give_back(_EVERYONE)   # 沒記成，不算一次：資料庫回來之後要能再記
        raise
    _paid(owed)
    with _rows_lock:
        if _rows is not None:
            _rows[line_user_id] = group_id
    _remember(line_user_id)


def _delete(left: list[_Left]) -> None:
    """刪掉這些離開的人。表裡沒有他們、也沒有欠著沒刪的，就不連資料庫。"""
    global _rows

    def recorded(each: _Left) -> bool:
        return any(_covers(each, uid, gid) for uid, gid in _rows.items())

    # 讀整張表的時候也握著鎖：record 寫完要拿到同一把鎖才更新 _rows，同時進行也不會漏掉剛寫的那一列。
    with _rows_lock:
        new = [each for each in left if each not in _owed]
        if _rows is None:
            # 還不知道表裡有誰。讀不到（拋錯）的話先全部欠著；讀到了，只留表裡真的有的。
            _owed.extend(new)
            del _owed[:-_LEFT_MAX]
            with connection.connection() as conn:
                with conn.cursor() as cur:
                    cur.execute("SELECT line_user_id, group_id FROM group_speakers")
                    _rows = dict(cur.fetchall())
            _owed[:] = [each for each in _owed if recorded(each)]
        else:
            _owed.extend(each for each in new if recorded(each))
        # 刪之前就先從 _rows 拿掉：他要是馬上又回來，record 會再加上去，不能被這裡後來才拿掉。
        gone = [uid for uid, gid in _rows.items() if any(_covers(each, uid, gid) for each in _owed)]
        for uid in gone:
            del _rows[uid]
        owed = list(_owed)
    _forget_recorded(gone)
    if not owed:
        return
    with connection.connection() as conn:
        with conn.cursor() as cur:
            _prune(cur)
            _pay(cur, owed)
    _paid(owed)


def forget(line_user_ids: list[str], *, group_id: str | None = None) -> None:
    """刪掉這些人。給 group_id 時，只刪記在那個群組底下的（離開一個群組，可能還在別的群組）。"""
    if line_user_ids:
        _delete([(uid, group_id) for uid in line_user_ids])


def forget_group(group_id: str) -> None:
    """bot 被移出這個群組：刪掉記在這個群組底下的所有人。"""
    _delete([(None, group_id)])


def pending() -> list[tuple[str | None, str, str, datetime]]:
    """還沒開通的人，[(顯示名稱, userId, via, 最近一次看到)]，最近看到的排前面。

    ★ 開通的人是查的時候才刪（_prune），不是開通的時候：開通是管理者直接下 SQL，這裡不會知道。
      下面的 NOT EXISTS 在 _prune 之後其實篩不掉任何人，留著是讓這一句自己就是對的。
    """
    owed = _owing()
    with connection.connection() as conn:
        with conn.cursor() as cur:
            _pay(cur, owed)
            _prune(cur)
            cur.execute(
                """
                SELECT s.name, s.line_user_id, s.via, s.seen_at
                  FROM group_speakers s
                 WHERE NOT EXISTS (
                           SELECT 1 FROM users u WHERE u.line_user_id = s.line_user_id)
                 ORDER BY s.seen_at DESC
                 LIMIT 20
                """
            )
            people = cur.fetchall()
    _paid(owed)
    return people
