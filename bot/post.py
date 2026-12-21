"""GitHub の自動のしくみから動く、Instagram への投稿（Meta公式API・システムユーザーの合鍵）。

予定表 schedule.json（パソコンの scripts/export_schedule.py が作る）を見て、
今の時間（日本時間）の分を投稿する。

投稿の前に確かめること（ひとつでもダメなら出さない）：
  ・投稿日が今日（日本時間）。前の日の投稿はあとから出さない
  ・パソコンで確かめた結果（blockers）が空
  ・出典の公式ページを読み直して、照合済みの数字・日付がまだ書いてある
  ・ページに「中止」「延期」「満員」などの言葉が新しく出ていない
  ・画像がネットで開けて、パソコンで確かめた画像と同じ
  ・まだ出していない（posted.json）

合鍵（トークン）は GitHub の Secrets から受け取り、URLには入れずヘッダーで送る。
画面・ログ・エラー文にトークンを出さない。いいね・フォロー・コメントはしない（投稿だけ）。
うまくいかなかったときは、GitHub の Issue に日本語で理由を書き、失敗で終わる（オーナーにメールが届く）。
"""
import hashlib
import json
import os
import re
import sys
import time
import urllib.robotparser
from datetime import datetime, timedelta
from pathlib import Path
from urllib.parse import quote, urlparse
from datetime import timezone

import requests
from bs4 import BeautifulSoup

HERE = Path(__file__).resolve().parent.parent
JST = timezone(timedelta(hours=9), "JST")
USER_AGENT = "kosodate-info-collector/0.1 (non-commercial; reads public pages only)"
WAIT = 5  # 公式ページを読むときの間隔（秒）
ALARM = ["中止", "延期", "休止", "満員", "定員に達", "受付終了", "受付を終了", "締め切りました", "終了しました", "変更になりました", "取りやめ"]
TOKEN = os.environ.get("INSTAGRAM_ACCESS_TOKEN", "").strip()


def hide(text):
    return text.replace(TOKEN, "＊＊＊") if TOKEN else text


def norm(s):
    s = s.translate(str.maketrans("０１２３４５６７８９，：－−‐", "0123456789,:---"))
    return re.sub(r"\s+", "", s)


# ---------- 公式ページの読み直し ----------
_robots, _last = {}, [0.0]


def allowed(url):
    p = urlparse(url)
    base = f"{p.scheme}://{p.netloc}"
    if base not in _robots:
        rp = urllib.robotparser.RobotFileParser()
        try:
            r = requests.get(base + "/robots.txt", headers={"User-Agent": USER_AGENT}, timeout=20)
            rp.parse(r.text.splitlines() if r.status_code == 200 else [])
        except requests.RequestException:
            rp.parse([])
        _robots[base] = rp
    return _robots[base].can_fetch(USER_AGENT, url)


def read_page(url, cache):
    if url in cache:
        return cache[url]
    text = None
    if allowed(url):
        gap = WAIT - (time.time() - _last[0])
        if gap > 0:
            time.sleep(gap)
        try:
            r = requests.get(url, headers={"User-Agent": USER_AGENT}, timeout=30)
            if r.status_code == 200:
                r.encoding = r.apparent_encoding if r.encoding in (None, "ISO-8859-1") else r.encoding
                text = norm(BeautifulSoup(r.text, "html.parser").get_text(" ", strip=True))
        except requests.RequestException:
            pass
        _last[0] = time.time()
    cache[url] = text
    return text


def recheck(job, cache):
    probs = []
    for c in job["checks"]:
        texts = [read_page(u, cache) for u in c["urls"]]
        if texts[0] is None:
            probs.append(f"出典のページを読み直せなかった：{c['urls'][0]}")
            continue
        page = "".join(t for t in texts if t)
        missing = [t for t in c["need"] if t not in page]
        missing += [forms[0] for forms in c["dates"] if not any(f in page for f in forms)]
        if missing:
            probs.append(f"{c['title']}：公式ページに見つからない → " + "・".join(missing))
    for u, before in job["alarm_before"].items():
        t = cache.get(u)
        if t:
            added = [w for w in ALARM if w in t and w not in before]
            if added:
                probs.append(f"ページに新しく「{'・'.join(added)}」が出てきた（中止や変更かも）：{u}")
    return probs


def check_images(job, base):
    probs, urls = [], []
    for im in job["images"]:
        u = f"{base}/" + "/".join(quote(p) for p in im["path"].split("/"))
        urls.append(u)
        try:
            r = requests.get(u, timeout=30, headers={"Cache-Control": "no-cache"})
            if r.status_code != 200:
                probs.append(f"画像が開けない（{r.status_code}）：{im['path']}")
            elif hashlib.sha256(r.content).hexdigest() != im["sha256"]:
                probs.append(f"画像がパソコンで確かめたものと違う：{im['path']}")
        except requests.RequestException as e:
            probs.append(f"画像が開けない（{type(e).__name__}）：{im['path']}")
    return probs, urls


# ---------- Instagram ----------
class IG:
    def __init__(self):
        uid, ver = os.environ.get("INSTAGRAM_USER_ID", "").strip(), os.environ.get("INSTAGRAM_API_VERSION", "").strip()
        if not (TOKEN and uid and ver):
            raise RuntimeError("GitHub の Secrets に INSTAGRAM_ACCESS_TOKEN・INSTAGRAM_USER_ID・INSTAGRAM_API_VERSION が入っていません")
        self.uid, self.base = uid, f"https://graph.facebook.com/{ver}"

    def call(self, method, path, retry=True, **params):
        headers = {"Authorization": f"Bearer {TOKEN}"}
        tries = 4 if retry else 1
        for n in range(tries):
            try:
                r = requests.request(method, f"{self.base}/{path}", data=params if method == "POST" else None,
                                     params=params if method == "GET" else None, headers=headers, timeout=60)
                break
            except requests.RequestException as e:
                # 通信が一瞬切れたときは待ってやり直す。最後の「公開」はやり直さない（二重投稿を防ぐ）
                if n == tries - 1:
                    raise RuntimeError(f"Instagramにつながりませんでした（{type(e).__name__}）")
                time.sleep(10 * (n + 1))
        if r.status_code != 200:
            raise RuntimeError("Instagramがエラーを返しました：" + hide(r.text)[:400])
        return r.json()

    def wait_ready(self, cid):
        for _ in range(30):
            st = self.call("GET", cid, fields="status_code").get("status_code")
            if st == "FINISHED":
                return
            if st in ("ERROR", "EXPIRED"):
                raise RuntimeError(f"画像の準備に失敗しました（{st}）")
            time.sleep(5)
        raise RuntimeError("画像の準備が終わりませんでした（時間切れ）")

    def carousel(self, urls, caption, alts):
        kids = []
        for u, alt in zip(urls, alts + [""] * len(urls)):
            try:
                c = self.call("POST", f"{self.uid}/media", image_url=u, is_carousel_item="true",
                              **({"alt_text": alt} if alt else {}))["id"]
            except RuntimeError:
                if not alt:
                    raise
                c = self.call("POST", f"{self.uid}/media", image_url=u, is_carousel_item="true")["id"]
            self.wait_ready(c)
            kids.append(c)
        cid = self.call("POST", f"{self.uid}/media", media_type="CAROUSEL", children=",".join(kids), caption=caption)["id"]
        self.wait_ready(cid)
        return self.call("POST", f"{self.uid}/media_publish", retry=False, creation_id=cid)["id"]

    def story(self, url):
        cid = self.call("POST", f"{self.uid}/media", media_type="STORIES", image_url=url)["id"]
        self.wait_ready(cid)
        return self.call("POST", f"{self.uid}/media_publish", retry=False, creation_id=cid)["id"]

    def already_on_instagram(self, caption):
        """念のため：同じキャプションの投稿が最近にないか（基本情報を見るだけ）"""
        head = caption.splitlines()[0] if caption else ""
        data = self.call("GET", f"{self.uid}/media", fields="caption,timestamp", limit=5).get("data", [])
        return bool(head) and any((d.get("caption") or "").startswith(head) for d in data)


# ---------- GitHub（Issue でオーナーに知らせる） ----------
def issue(title, body):
    repo, gh = os.environ.get("GITHUB_REPOSITORY"), os.environ.get("GITHUB_TOKEN")
    if not (repo and gh):
        print(f"（Issue のかわりに表示）{title}\n{body}")
        return
    h = {"Authorization": f"Bearer {gh}", "Accept": "application/vnd.github+json"}
    try:
        opened = requests.get(f"https://api.github.com/repos/{repo}/issues", headers=h,
                              params={"state": "open", "per_page": 50}, timeout=30).json()
        if any(i.get("title") == title for i in opened if isinstance(i, dict)):
            return  # 同じお知らせは2回出さない
        requests.post(f"https://api.github.com/repos/{repo}/issues", headers=h,
                      json={"title": title, "body": body}, timeout=30)
    except requests.RequestException:
        print(f"Issue を作れませんでした：{title}")


def key_of(j):
    return f"{j['date']} {j['slot']} {j['folder']} {j['story'] or ''}".strip()


def stock_warning(jobs, today):
    nights, ams = [], []
    for n in range(1, 11):
        d = today + timedelta(days=n)
        ds = d.isoformat()
        js = [j for j in jobs if j["date"] == ds and not j["story"]]
        if not any(j["slot"] == "night" for j in js):
            nights.append(d)
        if d.weekday() < 5 and not any(j["slot"] == "am" for j in js):
            ams.append(d)
    if not nights and not ams:
        return ""
    f = lambda xs: "、".join(f"{x.month}/{x.day}" for x in xs)
    return ("これから10日のうち、投稿がない日があります。\n\n" + (f"- 夜21時：{f(nights)}\n" if nights else "")
            + (f"- 平日の朝7時半：{f(ams)}\n" if ams else "") + "\nClaudeに「作り置きを作って」と伝えてください。")


def main():
    sys.stdout.reconfigure(encoding="utf-8")
    slot = os.environ.get("SLOT", "").strip()
    dry = os.environ.get("DRY", "").strip().lower() in ("1", "true", "yes")
    now = datetime.now(JST)
    today = now.date()
    if os.environ.get("TODAY") and dry:  # ためしのときだけ、日付を仮に変えられる
        today = datetime.fromisoformat(os.environ["TODAY"]).date()
    base = os.environ.get("IMAGE_BASE_URL", "").strip().rstrip("/")
    sched = json.loads((HERE / "schedule.json").read_text(encoding="utf-8"))
    posted_f = HERE / "posted.json"
    posted = json.loads(posted_f.read_text(encoding="utf-8")) if posted_f.exists() else []
    done = {p["key"] for p in posted}
    jobs = [j for j in sched["jobs"] if j["date"] == today.isoformat() and j["slot"] == slot]
    print(f"[{'ためし' if dry else '本番'}] {today} {slot}：{len(jobs)} 件（予定表 {sched['made_at']}）")
    problems, ig, cache = [], None, {}

    manual = [j for j in jobs if j["manual"]]
    if manual and not dry:
        issue(f"{today} 手で出すストーリーズがあります",
              "質問箱などスタンプを使うストーリーズは、公式のしくみでは出せません。Instagramのアプリで、スタンプを置いて投稿してください。\n\n"
              + "\n".join(f"- パソコンの posts/{j['folder']}/{j['story']}.png" for j in manual))
    for j in jobs:
        if j["manual"] or key_of(j) in done:
            print(f"  とばす：{key_of(j)}（{'手で出す' if j['manual'] else '出し済み'}）")
            continue
        name = f"{j['folder']} {j['story'] or ''}".strip()
        probs = list(j["blockers"])
        if not probs:
            probs += recheck(j, cache)
        img_probs, urls = check_images(j, base)
        probs += img_probs
        if probs:
            problems.append((name, probs))
            print(f"  出しません：{name}")
            for p in probs:
                print(f"    - {p}")
            continue
        print(f"  確認OK：{name}（画像 {len(urls)} 枚）")
        if dry:
            continue
        try:
            ig = ig or IG()
            if not j["story"] and ig.already_on_instagram(j["caption"]):
                raise RuntimeError("同じキャプションの投稿が、もうInstagramにあります（二重投稿を防ぐため止めました）")
            media = ig.story(urls[0]) if j["story"] else ig.carousel(urls, j["caption"], j["alts"])
        except RuntimeError as e:
            problems.append((name, [hide(str(e))]))
            print(f"    - {hide(str(e))}")
            continue
        posted.append({"key": key_of(j), "media": media, "at": datetime.now(JST).isoformat(timespec="seconds")})
        posted_f.write_text(json.dumps(posted, ensure_ascii=False, indent=1) + "\n", encoding="utf-8")
        print(f"  投稿しました：{name}（media {media}）")

    if slot == "night" and not dry:
        low = stock_warning(sched["jobs"], today)
        if low:
            issue(f"作り置きが少なくなっています（{today:%Y-%m}）", low)
    if problems:
        body = "\n\n".join(f"### {n}\n" + "\n".join(f"- {p}" for p in ps) for n, ps in problems)
        if not dry:
            issue(f"{today} {jobs[0]['slot_name'] if jobs else slot} 出せなかった投稿があります",
                  body + "\n\nClaudeに「GitHubで出せなかった投稿がある」と伝えてください。")
        print("\n出せなかった投稿があります")
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
