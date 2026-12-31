#!/usr/bin/env python3
"""签到工作流末尾顺带调用：采集本平台到期时间，合并更新 credits-dashboard 的 data.json。

用法（在对应签到仓库 checkout 后执行）：
    curl -fsSL https://raw.githubusercontent.com/adgykun/credits-dashboard/main/report_credits.py -o /tmp/report_credits.py
    CREDITS_DASHBOARD_TOKEN=xxx python3 /tmp/report_credits.py --platform <repo 名>

设计原则：
  1. 复用各仓库已有的签到模块与凭据，不重复实现登录/鉴权逻辑；
  2. 任何采集异常都安全降级，只更新 reportedAt，绝不让签到 workflow 变红；
  3. 对 data.json 做乐观锁（sha）重试，避免多个平台同时上报互相覆盖。
"""
import argparse
import base64
import datetime
import json
import os
import sys
import time
import urllib.error
import urllib.request

# 本脚本由各签到仓库下载到 /tmp 执行，需把仓库检出目录加入模块搜索路径
sys.path.insert(0, os.getcwd())

API = "https://api.github.com/repos/adgykun/credits-dashboard/contents/data.json"
RAW = "https://raw.githubusercontent.com/adgykun/credits-dashboard/main/data.json"
BJ = datetime.timezone(datetime.timedelta(hours=8))


def now_bj():
    return datetime.datetime.now(BJ).isoformat(timespec="seconds")


def fmt_ts(value):
    """秒或毫秒时间戳 -> 北京时间 ISO 字符串。"""
    if value in (None, "", 0, "0"):
        return None
    try:
        v = float(value)
    except (TypeError, ValueError):
        return str(value)[:25] or None
    if v > 1e11:  # 毫秒
        v /= 1000.0
    return datetime.datetime.fromtimestamp(v, BJ).isoformat(timespec="seconds")


def walk_expire(obj):
    """在接口响应中递归找常见到期字段名，返回北京时间字符串。"""
    keys = (
        "until", "expire_at", "expireDate", "expire_date", "expire_time",
        "expires_at", "DeductionEndTime", "ExpiredTime", "CycleEndTime",
        "wallet_expires_at", "activityNextExpireTime", "activity_next_expire",
    )
    if isinstance(obj, dict):
        for k in keys:
            if k in obj and obj[k] not in (None, "", 0, "0"):
                s = fmt_ts(obj[k])
                if s:
                    return s
        for v in obj.values():
            s = walk_expire(v)
            if s:
                return s
    elif isinstance(obj, list):
        for v in obj:
            s = walk_expire(v)
            if s:
                return s
    return None


def collect_trae():
    import trae_credit_monitor as m

    acc = json.loads(os.environ["TRAE_ACCOUNTS"])[0]
    _, txt = m._post(
        m.EP_ENT_USAGE,
        m.ug_headers(acc["accessToken"], acc["deviceId"]),
        json.dumps({"require_usage": True}),
    )
    d = json.loads(txt)
    packs = []
    for p in d.get("user_entitlement_pack_list") or []:
        desc = p.get("display_desc")
        if not desc or desc == "免费":
            continue
        bi = p.get("entitlement_base_info") or {}
        lim = (bi.get("quota") or {}).get("credits_limit") or 0
        used = (p.get("usage") or {}).get("credits_amount") or 0
        packs.append({
            "desc": desc,
            "day": (fmt_ts(bi.get("start_time")) or "")[:10],
            "expire": (fmt_ts(p.get("expire_time")) or "")[:16],
            "limit": lim,
            "used": round(float(used), 3),
            "remaining": round(float(lim) - float(used), 3),
        })
    packs.sort(key=lambda x: x["expire"])
    live = [p for p in packs if p["remaining"] > 0 and p["expire"]]
    return {
        "expire": live[0]["expire"] + ":00+08:00" if live else None,
        "balance": "%s 积分" % round(float(d.get("total_balance") or 0), 2),
        "packs": packs,
        "source": "积分包接口逐笔到期日（签到时自动回读）",
    }


def collect_tiangong():
    import requests
    import tiangong_daily as td

    cookie = td.load_cookie()
    with requests.Session() as s:
        detail = td.fetch_detail(s, cookie)
        benefits = td.fetch_benefits(s, cookie)
    bal = detail.get("daily_credits_balance")
    if bal is None:
        bal = benefits.get("daily_login_balance")
    return {
        "expire": fmt_ts(detail.get("daily_credits_expire_at_ms")),
        "balance": "%s 积分（当日登录赠送）" % bal if bal is not None else None,
        "source": "Actions 签到时回读 daily_credits_expire_at_ms",
    }


def collect_astudio():
    import astudio_daily as ad

    accounts = ad.load_accounts()
    client = ad.AStudioClient(timeout=20)
    bal = client.balance(accounts[0])
    return {
        "expire": bal.activity_next_expire,
        "balance": "通用积分 %s · 活动积分 %s" % (bal.total, bal.activity),
        "source": "Actions 签到时回读 points/balance → activityNextExpireTime",
    }


def collect_atomgit():
    import codingplan

    u = codingplan.fetch_usage(os.environ["ATOMGIT_COOKIE"])
    if u.get("error"):
        raise RuntimeError(u["error"])
    used = u.get("calls_used")
    limit = u.get("call_limit")
    balance = "%s · 已用 %s / %s 次" % (u.get("plan") or "CodingPlan", used, limit)
    return {
        "expire": u.get("expires_at"),
        "balance": balance,
        "source": "Actions 签到时回读 codingplan.expires_at",
    }


def collect_dumate():
    import dumate_daily as dd

    if not dd._load_profile():
        dd._apply_app_version(dd.resolve_app_version(os.environ))
    acc = dd.load_accounts()[0]
    base = dd.resolve_base_url(os.environ)
    payload, _ = dd._request_json(
        dd.make_session(), "GET", base + dd.QUOTA_OVERVIEW_PATH,
        headers=dd._headers(acc, base_url=base, post=False),
        secrets=(),
    )
    raw_exps = []
    expires = []
    for key in ("subscription", "incremental"):
        for item in payload.get(key) or []:
            if not isinstance(item, dict):
                continue
            if str(item.get("status", "active")) in ("active", "0", "1"):
                raw = item.get("expireDate")
                raw_exps.append((key, item.get("source"), item.get("status"), raw,
                                 item.get("totalPoints"), item.get("usedPoints")))
                exp = fmt_ts(raw)
                if exp:
                    expires.append(exp)
    print("[debug dumate] packs:", raw_exps[:12])
    expires.sort()
    quota = dd.parse_quota(payload)
    return {
        "expire": expires[0] if expires else None,
        "balance": "积分剩余 %s" % quota.get("quota_remaining"),
        "source": "Actions 签到时回读 quota_overview → expireDate",
    }


def collect_chatglm():
    import chatglm_daily as cg

    accounts = cg.load_accounts()
    client = cg.ChatGLMClient(accounts[0], {})
    bal, _ = client.query_balance()
    expire = None
    for path in ("/chatglm/member-api/member/score_record",
                 "/chatglm/member-api/member/score_activity_open"):
        try:
            resp = client.get(path, "到期查询")
            hits = {}
            def collect_hits(o):
                if isinstance(o, dict):
                    for k, v in o.items():
                        if any(t in k.lower() for t in ("expire", "until", "valid", "time")) and v not in (None, "", 0):
                            hits[k] = str(v)[:40]
                        collect_hits(v)
                elif isinstance(o, list):
                    for v in o[:20]: collect_hits(v)
            collect_hits(resp)
            print("[debug chatglm]", path, "keys:", list(resp.keys()) if isinstance(resp, dict) else type(resp).__name__, "time_fields:", list(hits.items())[:12])
            expire = walk_expire(resp)
        except Exception as e:
            print("[debug chatglm]", path, "err:", str(e)[:120])
            expire = None
        if expire:
            break
    return {
        "expire": expire,
        "balance": "当前积分 %s" % bal if bal is not None else None,
        "source": "Actions 签到时回读积分流水到期字段" if expire else "Actions 签到时回读余额（到期接口暂未返回字段）",
    }


def collect_workbuddy():
    # 现有凭据为 copilot.tencent.com OAuth token；网页端 get-user-resource 需网页 Cookie，
    # 暂不猜测，保留已有到期信息，仅刷新上报时间与签到时间。
    return {
        "expire": None,
        "balance": None,
        "source": "www.workbuddy.cn/billing/meter/get-user-resource → DeductionEndTime（待补网页 Cookie）",
    }


COLLECTORS = {
    "trae-daily": collect_trae,
    "tiangong-daily": collect_tiangong,
    "astudio-daily": collect_astudio,
    "atomgit-grow": collect_atomgit,
    "dumate-daily": collect_dumate,
    "chatglm-daily": collect_chatglm,
    "workbuddy-daily": collect_workbuddy,
}


def gh_request(url, token, method="GET", body=None):
    data = json.dumps(body, ensure_ascii=False).encode() if body is not None else None
    req = urllib.request.Request(
        url, data=data, method=method,
        headers={
            "Authorization": "Bearer " + token,
            "Accept": "application/vnd.github+json",
            "Content-Type": "application/json",
            "User-Agent": "credits-dashboard-reporter",
            "X-GitHub-Api-Version": "2022-11-28",
        },
    )
    with urllib.request.urlopen(req, timeout=25) as r:
        return json.loads(r.read().decode())


def norm_expire(value):
    """统一到期时间为带时区的北京时间 ISO 字符串。"""
    if not value:
        return None
    s = str(value).strip()
    if "+" in s or s.endswith("Z"):
        return s
    if len(s) == 16:  # YYYY-MM-DD HH:MM
        s += ":00"
    return s + "+08:00"


def merge(token, platform, updates):
    ts = now_bj()
    updates = dict(updates)
    if updates.get("expire"):
        updates["expire"] = norm_expire(updates["expire"])
    for attempt in range(6):
        try:
            f = gh_request(API, token)
            data = json.loads(base64.b64decode(f["content"]).decode("utf-8"))
            target = next((p for p in data["platforms"] if p["repo"] == platform), None)
            if target is None:
                print("[report] 未知平台 %s，跳过" % platform)
                return False
            for k, v in updates.items():
                if k == "packs":
                    if v:
                        data["traePacks"] = v
                elif v not in (None, "", []):
                    target[k] = v
            target["reportedAt"] = ts
            target["lastCheckin"] = ts[:16]
            if updates.get("expire"):
                target["visibility"] = "auto"
            data["snapshot"] = ts
            gh_request(API, token, "PUT", {
                "message": "chore: report %s expiry (%s)" % (platform, ts[:16]),
                "sha": f["sha"],
                "content": base64.b64encode(
                    json.dumps(data, ensure_ascii=False, indent=2).encode("utf-8")
                ).decode(),
            })
            return True
        except urllib.error.HTTPError as e:
            if e.code == 409 and attempt < 5:
                time.sleep(1.5 * (attempt + 1))
                continue
            raise
    return False


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--platform", required=True, choices=sorted(COLLECTORS))
    ap.add_argument("--token", default=os.environ.get("CREDITS_DASHBOARD_TOKEN", ""))
    args = ap.parse_args()

    if not args.token:
        print("[report] 未配置 CREDITS_DASHBOARD_TOKEN，跳过上报")
        return 0
    try:
        updates = COLLECTORS[args.platform]()
    except Exception as exc:  # 采集失败绝不影响签到主流程
        print("[report] %s 采集失败（不影响签到）: %s" % (args.platform, str(exc)[:200]))
        updates = {}
    try:
        ok = merge(args.token, args.platform, updates)
        print("[report] %s 上报%s: expire=%s balance=%s" % (
            args.platform, "成功" if ok else "跳过",
            updates.get("expire"), updates.get("balance"),
        ))
    except Exception as exc:
        print("[report] %s 写入失败（不影响签到）: %s" % (args.platform, str(exc)[:200]))
    return 0


if __name__ == "__main__":
    sys.exit(main())
