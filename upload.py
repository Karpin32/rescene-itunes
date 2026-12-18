"""아이튠즈 나라별 인기곡 원본을 받아 리센느 뉴스 워커(/ingest/itunes)로 올린다.

리센느 차트 수집기는 클라우드플레어에서 돌아 아이튠즈가 403으로 막힌다. 그래서 깃허브 액션이 원본을 받아 올리고,
뉴스 워커가 R2 ingest/itunes/<나라>.json에 두면 수집기가 그것으로 해외 차트를 계산한다.

사용: ITUNES_UPLOAD_KEY=<키> python upload.py
  ITUNES_UPLOAD_KEY  아이튠즈 전용 올리기 키(깃허브 비밀값). 값은 출력하지 않는다.
  INGEST_URL  (선택) 올릴 주소. 없으면 INGEST_URL 기본값.
한 나라가 실패해도 나머지는 올린다. 한 나라도 올리지 못하면 종료 코드 1이다.
아이튠즈가 403·429를 주면 우회·재시도하지 않고 남은 나라 요청을 멈춘다(받은 나라만 올리고 종료 코드 1). 표준 라이브러리만 쓴다.
"""
import json
import os
import sys
import urllib.error
import urllib.request
from datetime import datetime, timezone

INGEST_URL = "https://rescene-news.manutd-lineup-overlay.workers.dev/ingest/itunes"
# 수집기 collector/overseas.py의 COUNTRIES에서 중국(cn, 아이튠즈 음악 판매 없음)을 뺀 것. 순서도 같다.
COUNTRIES = ("jp", "tw", "hk", "th", "vn", "id", "ph", "my", "sg")
FEED_URL = "https://itunes.apple.com/{}/rss/topsongs/limit=100/json"  # 수집기 itunes.country_url과 같은 주소
FETCH_HEADERS = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64)"}  # 수집기 collector/http.py의 UA와 같다
UPLOAD_UA = "rescene-itunes-upload/1.0"  # 없으면 클라우드플레어가 1010으로 막는다
BODY_LIMIT = 1000 * 1000  # 뉴스 워커 본문 상한(1MB = 1048576바이트)보다 조금 작게
TIMEOUT = 30
ERROR_TEXT_MAX = 200
BLOCK_CODES = (403, 429)  # 차단·요청 제한: 우회하거나 다시 시도하지 않고 그 실행의 남은 나라 받기를 멈춘다


class Blocked(Exception):
    """아이튠즈가 403·429로 막음."""


def send(req):
    """요청을 보내 (상태 코드, 본문 바이트)를 돌려준다. HTTP 오류도 (코드, 본문)으로 돌려준다."""
    try:
        with urllib.request.urlopen(req, timeout=TIMEOUT) as r:
            return r.status, r.read()
    except urllib.error.HTTPError as e:
        return e.code, e.read() or b""


def fetch_feed(cc, send_fn=send):
    """나라 하나의 원본을 받는다. 403·429면 Blocked, 그 밖에 200이 아니거나 feed.entry 목록이 없으면 ValueError."""
    status, body = send_fn(urllib.request.Request(FEED_URL.format(cc), headers=dict(FETCH_HEADERS)))
    if status in BLOCK_CODES:
        raise Blocked(f"HTTP {status}")
    if status != 200:
        raise ValueError(f"HTTP {status}")
    data = json.loads(body.decode("utf-8"))
    if not isinstance(data, dict) or not isinstance(data.get("feed"), dict) \
            or not isinstance(data["feed"].get("entry"), list):
        raise ValueError("feed.entry 목록이 없음")
    return data


def slim(data):
    """수집기가 쓰는 칸만 남긴다(9개 나라를 1MB 안에 보내려고).
    수집기 해석(itunes.parse_country)은 feed.updated와 곡마다 im:name, im:artist, im:image의 마지막(가장 큰 그림)만 본다."""
    feed = data["feed"]
    entries = []
    for e in feed["entry"]:
        if not isinstance(e, dict):
            entries.append(e)
            continue
        out = {k: e[k] for k in ("im:name", "im:artist") if k in e}
        if isinstance(e.get("im:image"), list):
            out["im:image"] = e["im:image"][-1:]
        entries.append(out)
    return {"feed": {"updated": feed.get("updated"), "entry": entries}}


def encode(fetched_at, countries):
    return json.dumps({"fetched_at": fetched_at, "countries": countries},
                      ensure_ascii=False, separators=(",", ":")).encode("utf-8")


def pack(feeds, fetched_at, limit=BODY_LIMIT):
    """{나라: 원본}을 본문 limit 이하 묶음으로 나눈다(나라 순서 유지). 대개 한 묶음이다.
    ([(나라 목록, 본문)], 혼자서도 limit을 넘어 못 보내는 나라 목록)."""
    batches, too_big, cur = [], [], {}
    for cc, data in feeds.items():
        if len(encode(fetched_at, {cc: data})) > limit:
            too_big.append(cc)
            continue
        if cur and len(encode(fetched_at, {**cur, cc: data})) > limit:
            batches.append(cur)
            cur = {}
        cur[cc] = data
    if cur:
        batches.append(cur)
    return [(list(b), encode(fetched_at, b)) for b in batches], too_big


def upload(body, key, url, send_fn=send):
    """본문 하나를 올린다. 200이 아니면 ValueError(키는 넣지 않는다)."""
    req = urllib.request.Request(url, data=body, method="POST", headers={
        "Authorization": "Bearer " + key, "Content-Type": "application/json", "User-Agent": UPLOAD_UA})
    status, text = send_fn(req)
    if status != 200:
        raise ValueError(f"HTTP {status} {text.decode('utf-8', 'replace')[:ERROR_TEXT_MAX]}")


def main(env=None, send_fn=send, now=None):
    env = os.environ if env is None else env
    key = env.get("ITUNES_UPLOAD_KEY") or ""
    if not key:
        print("ITUNES_UPLOAD_KEY가 없습니다. 저장소 비밀값 ITUNES_UPLOAD_KEY를 넣어 주세요.", flush=True)
        return 1
    url = env.get("INGEST_URL") or INGEST_URL
    fetched_at = (now or datetime.now(timezone.utc)).astimezone(timezone.utc).isoformat(timespec="seconds")
    feeds, failed, blocked = {}, [], False
    for i, cc in enumerate(COUNTRIES):
        try:
            feeds[cc] = slim(fetch_feed(cc, send_fn))
        except Blocked as e:  # 막혔으면 남은 나라는 요청하지 않는다(받은 나라만 올리고 종료 코드 1)
            blocked = True
            failed += list(COUNTRIES[i:])
            print(f"{cc} 받기 막힘({e}): 남은 나라 {len(COUNTRIES) - i - 1}개는 이번에 요청하지 않습니다", flush=True)
            break
        except Exception as e:  # 한 나라 실패는 그 나라만 빼고 계속한다
            failed.append(cc)
            print(f"{cc} 받기 실패: {type(e).__name__}: {str(e)[:ERROR_TEXT_MAX]}", flush=True)
    batches, too_big = pack(feeds, fetched_at)
    for cc in too_big:
        failed.append(cc)
        print(f"{cc} 원본이 너무 커서 올리지 않음", flush=True)
    done = []
    for countries, body in batches:
        try:
            upload(body, key, url, send_fn)
            done += countries
        except Exception as e:
            failed += countries
            print(f"올리기 실패({','.join(countries)}): {type(e).__name__}: {str(e)[:ERROR_TEXT_MAX]}".replace(key, "***"),
                  flush=True)
    print(f"받은 시각 {fetched_at} / 올림 {len(done)}개 나라: {','.join(done) or '없음'}"
          f" / 실패 {len(failed)}개: {','.join(failed) or '없음'}", flush=True)
    return 0 if done and not blocked else 1


if __name__ == "__main__":
    sys.exit(main())
