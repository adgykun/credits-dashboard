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
import urllib.parse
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
    if v < 1e9:  # 2001 年之前，视为无效占位值（部分平台 expireDate 会混此类脏数据）
        return None
    return datetime.datetime.fromtimestamp(v, BJ).isoformat(timespec="seconds")


def first_num(obj, keys):
    """从 dict 中按顺序取第一个可用的数值字段。"""
    if not isinstance(obj, dict):
        return None
    for k in keys:
        v = obj.get(k)
        if v in (None, "", 0, "0"):
            continue
        try:
            return round(float(v), 3)
        except (TypeError, ValueError):
            continue
    return None


def earliest_live_pack(packs):
    """ packs 中未过期、仍有余额且带到期时间的最早一笔。 """
    now = datetime.datetime.now(BJ).timestamp()
    cands = []
    for p in packs or []:
        exp = p.get("expire")
        if not exp:
            continue
        try:
            ts = datetime.datetime.fromisoformat(exp).timestamp()
        except ValueError:
            continue
        if p.get("remaining") is not None and p["remaining"] <= 0:
            continue
        if ts < now:
            continue
        cands.append((exp, p))
    cands.sort(key=lambda x: x[0])
    return cands[0][0] if cands else None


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
    exp = fmt_ts(detail.get("daily_credits_expire_at_ms"))
    packs = []
    if bal is not None:
        remain = round(float(bal), 3)
        packs.append({
            "desc": "每日登录赠送",
            "day": now_bj()[:10],
            "expire": (exp or "")[:16],
            "limit": 300,
            "used": round(300 - remain, 3),
            "remaining": remain,
        })
    return {
        "expire": exp,
        "balance": "%s 积分（当日登录赠送）" % bal if bal is not None else None,
        "packs": packs,
        "source": "Actions 签到时回读 daily_credits_expire_at_ms",
    }


def collect_astudio():
    import astudio_daily as ad

    accounts = ad.load_accounts()
    client = ad.AStudioClient(timeout=20)
    bal = client.balance(accounts[0])
    total = float(bal.total or 0)
    activity = float(bal.activity or 0)
    general = round(max(0.0, total - activity), 3)
    packs = [
        {
            "desc": "活动积分",
            "day": "",
            "expire": (bal.activity_next_expire or "")[:16],
            "limit": round(activity, 3),
            "used": 0,
            "remaining": round(activity, 3),
        },
        {
            "desc": "通用积分",
            "day": "",
            "expire": "",
            "limit": general,
            "used": 0,
            "remaining": general,
        },
    ]
    return {
        "expire": bal.activity_next_expire,
        "balance": "活动积分 %s · 通用积分 %s" % (bal.activity, general),
        "packs": packs,
        "source": "Actions 签到时回读 points/balance → activityNextExpireTime",
    }


def collect_atomgit():
    import codingplan

    try:
        from daily_tasks import normalize_cookie
        cookie = normalize_cookie(os.environ["ATOMGIT_COOKIE"])
    except Exception:
        cookie = os.environ["ATOMGIT_COOKIE"]
    u = codingplan.fetch_usage(cookie)
    if u.get("error"):
        raise RuntimeError(u["error"])
    used = u.get("calls_used")
    limit = u.get("call_limit")
    plan = u.get("plan") or "CodingPlan"
    # 7 天只是体验资格周期；调用额度按 5 小时滚动窗口限流（默认 300 次/5h），
    # 窗口到期自动重置，与资格是否到期无关。
    wh = u.get("window_hours") or 5
    pct = u.get("usage_percent")
    win_txt = "%s 小时窗口已用 %s / %s 次" % (wh, used, limit)
    if pct is not None:
        win_txt += "（%s%%）" % pct
    packs = []
    if u.get("expires_at"):
        packs.append({
            "desc": "%s 体验资格（额度 %s 小时滚动）" % (plan, wh),
            "day": "",
            "expire": (u.get("expires_at") or "")[:19],
        })
    return {
        "expire": u.get("expires_at"),
        "balance": "%s · %s" % (plan, win_txt),
        "packs": packs,
        "quota": {
            "windowHours": wh,
            "callLimit": limit,
            "callsUsed": used,
            "usagePercent": pct,
            "windowResetAt": u.get("reset_at") or None,
        },
        "source": "Actions 签到时回读 codingplan.expires_at（资格）+ current_usage / rate_limit_windows（5 小时窗口）",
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
    now = datetime.datetime.now(BJ).timestamp()
    source_desc = {
        "daily_login_grant": "每日签到赠送",
        "login_bonus": "每日签到赠送",
        "invite": "邀请奖励",
        "subscription": "订阅积分",
        "purchase": "增购积分包",
    }
    packs = []
    for key in ("subscription", "incremental"):
        for item in payload.get(key) or []:
            if not isinstance(item, dict):
                continue
            if str(item.get("status", "active")) in ("inactive", "expired", "2", "3"):
                continue
            raw = item.get("expireDate")
            try:
                ts = float(raw)
            except (TypeError, ValueError):
                ts = 0
            # 异常占位值（如约 2.5e8 会落到 1978 年）不是有效到期时间，
            # 真实的 Unix 秒时间戳均在 1e9 以上（2001 年之后）；null 表示永久。
            exp = fmt_ts(ts) if ts >= 1e9 else None
            if exp and datetime.datetime.fromisoformat(exp).timestamp() < now:
                continue
            src = str(item.get("source") or "")
            desc = source_desc.get(src) or str(
                item.get("name") or item.get("title") or item.get("packageName")
                or src or ("订阅积分" if key == "subscription" else "增购/赠送积分")
            )
            day_raw = None
            for dk in ("startDate", "grantDate", "createDate", "effectiveDate", "startTime", "createTime"):
                if item.get(dk) not in (None, "", 0, "0"):
                    day_raw = item[dk]
                    break
            day = (fmt_ts(day_raw) or str(day_raw or ""))[:10] if day_raw else ""
            lim = first_num(item, ("totalPoints", "totalQuota", "quota", "amount", "points", "total"))
            used = first_num(item, ("usedPoints", "usedQuota", "used", "consumed"))
            rem = first_num(item, ("remainingPoints", "remainingQuota", "remainPoints", "remain", "available"))
            if lim is not None and used is not None and rem is None:
                rem = round(max(0.0, lim - used), 3)
            elif lim is not None and rem is None:
                rem = lim
            packs.append({
                "desc": desc,
                "day": day,
                "expire": (exp or "")[:16],
                "limit": lim,
                "used": used,
                "remaining": rem,
            })
            if len(packs) == 1:
                print("[debug dumate] sample keys:", list(item.keys())[:24])
    packs.sort(key=lambda x: x["expire"] or "9999")
    quota = dd.parse_quota(payload)
    return {
        "expire": earliest_live_pack(packs),
        "balance": "积分剩余 %s" % round(float(quota.get("quota_remaining") or 0), 2),
        "packs": packs,
        "source": "Actions 签到时回读 quota_overview → expireDate（逐笔积分包）",
    }


def collect_chatglm():
    import chatglm_daily as cg

    accounts = cg.load_accounts()
    client = cg.ChatGLMClient(accounts[0], {})
    bal, _ = client.query_balance()
    # daily_login_score 为幂等接口：已领取时返回 status=10001，响应仍带 until
    # （下一个北京时间 0 点的毫秒时间戳），即当日登录积分的失效时刻。
    expire = None
    source = "Actions 签到时回读 daily_login_score → until"
    try:
        resp = client.post(cg.PATH_DAILY_LOGIN_SCORE, {}, "到期查询")
        expire = walk_expire(resp)
    except Exception as e:
        print("[report] chatglm 到期查询失败:", str(e)[:120])
    if not expire:
        now = datetime.datetime.now(BJ)
        midnight = (now + datetime.timedelta(days=1)).replace(hour=0, minute=0, second=0, microsecond=0)
        expire = midnight.isoformat(timespec="seconds")
        source = "每日登录积分次日北京时间 0 点失效（规则推算）"
    packs = [{
        "desc": "每日登录积分（当日有效）",
        "day": now_bj()[:10],
        "expire": (expire or "")[:16],
        "limit": None,
        "used": None,
        "remaining": None,
    }]
    return {
        "expire": expire,
        "balance": "当前积分 %s" % bal if bal is not None else None,
        "packs": packs,
        "source": source,
    }


def _wb_credentials():
    """从环境变量取 WorkBuddy 的 OAuth Bearer token 与 uid（由 workbuddy-daily 工作流传入）。"""
    token = (os.environ.get("WB_ACCESS_TOKEN") or "").strip()
    uid = (os.environ.get("WB_UID") or "").strip()
    if not token:
        return None, None
    if not token.startswith("eyJ"):
        raise RuntimeError("WB_ACCESS_TOKEN 不可用（不是 JWT）")
    if not uid:
        raise RuntimeError("缺少 WB_UID（WorkBuddy 账号标识）")
    return token, uid


def _wb_parse_expire(val):
    """WorkBuddy 到期字段可能是毫秒时间戳、YYYY-MM-DD HH:mm:ss 或 ISO 字符串。"""
    if val in (None, "", 0, "0"):
        return None
    if isinstance(val, (int, float)) or str(val).isdigit():
        return fmt_ts(val)
    s = str(val).strip().replace(" ", "T")
    try:
        dt = datetime.datetime.fromisoformat(s)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=BJ)
        return dt.astimezone(BJ).isoformat(timespec="seconds")
    except ValueError:
        return None


def _wb_models_headers(token, uid):
    return {
        "Authorization": "Bearer " + token,
        "X-User-Id": uid,
        "X-Product": "SaaS",
        "X-Device-Id": uid,
        "X-Client-Version": "5.8.3",
        "X-Platform": "win32",
        "Accept": "application/json",
        "Content-Type": "application/json",
        "User-Agent": "WorkBuddy/5.8.3 WorkBuddy/5.8.3 CLI/2.161.0",
    }


def _wb_fetch_models(token, uid):
    """抓取 WorkBuddy 限免模型的每日免费额度。

    目录 GET /v2/enterprises/personal/models 的
    productFeaturesConfig.ModelRateLimitCap.lines[] 给出免费额度行
    （freeId / paidId / displayName）；进度 POST /v2/chat/rate-limit/progress
    返回每个 freeId 的 percent（已用百分比）、status 与 reset_at（秒）。
    status=exhausted / pending_auth 视为当日额度耗尽，authorized 缺 percent 视为满额。
    """
    headers = _wb_models_headers(token, uid)
    req = urllib.request.Request(
        "https://www.workbuddy.cn/v2/enterprises/personal/models", headers=headers
    )
    with urllib.request.urlopen(req, timeout=20) as r:
        cat = json.loads(r.read().decode())
    if cat.get("code") != 0:
        raise RuntimeError("models 目录返回 code=%s" % cat.get("code"))
    data = cat.get("data") or {}
    pfc = data.get("productFeaturesConfig") or {}
    cap = pfc.get("ModelRateLimitCap") or pfc.get("modelRateLimitCap") or {}
    lines = [x for x in (cap.get("lines") or []) if isinstance(x, dict) and x.get("freeId")]
    if not lines:
        raise RuntimeError("模型目录缺少 ModelRateLimitCap.lines")

    promos = {}
    for pr in data.get("modelPromotions") or []:
        if not isinstance(pr, dict) or pr.get("enabled") is False:
            continue
        sched = pr.get("schedule") or {}
        hover = pr.get("hover") or {}
        info = {
            "text": hover.get("textZh") or "",
            "from": sched.get("validFrom") or "",
            "until": sched.get("validUntil") or "",
        }
        for mid in pr.get("modelIds") or []:
            promos[str(mid)] = info

    ids = [str(x["freeId"]) for x in lines]
    body = json.dumps({"models": ids}).encode()
    preq = urllib.request.Request(
        "https://www.workbuddy.cn/v2/chat/rate-limit/progress",
        data=body, method="POST", headers=headers,
    )
    with urllib.request.urlopen(preq, timeout=20) as r:
        prog = json.loads(r.read().decode())
    if prog.get("code") != 0:
        raise RuntimeError("rate-limit/progress 返回 code=%s" % prog.get("code"))
    recs = {str(x.get("model")): x for x in ((prog.get("data") or {}).get("models") or [])
            if isinstance(x, dict) and x.get("model")}

    out = []
    for ln in lines:
        mid = str(ln["freeId"])
        rec = recs.get(mid) or {}
        status = str(rec.get("status") or "")
        pct = rec.get("percent")
        try:
            used = max(0, min(100, int(float(pct))))
        except (TypeError, ValueError):
            used = None
        if status == "exhausted":
            remain = 0
            if used is None or used < 100:
                used = 100
        elif status == "pending_auth" and used is None:
            # 待授权确认时接口可能暂缺 percent，保留未知状态，不再误判成已用完
            remain = None
            used = None
        elif used is None:
            remain = 100 if status == "authorized" else None
            used = 0 if remain is not None else None
        else:
            remain = 100 - used
        reset_at = rec.get("reset_at", rec.get("resetAt"))
        reset_iso = None
        try:
            if reset_at is not None and float(reset_at) > 0:
                reset_iso = datetime.datetime.fromtimestamp(
                    float(reset_at), BJ
                ).isoformat(timespec="seconds")
        except (TypeError, ValueError, OverflowError):
            reset_iso = None
        promo = promos.get(mid) or promos.get(str(ln.get("paidId") or "")) or {}
        # 活动 validUntil 是次日 0 点，减 1 秒取最后一天作为「限免至」
        promo_until = ""
        until_raw = promo.get("until") or ""
        if until_raw:
            try:
                until_dt = datetime.datetime.fromisoformat(until_raw.replace("Z", "+00:00"))
                promo_until = (until_dt - datetime.timedelta(seconds=1)).astimezone(BJ).date().isoformat()
            except ValueError:
                promo_until = until_raw[:10]
        out.append({
            "id": mid,
            "paidId": ln.get("paidId") or "",
            "name": ln.get("displayName") or mid,
            "usedPercent": used,
            "remainPercent": remain,
            "status": status or ("normal" if used is not None else "unknown"),
            "resetAt": reset_iso,
            "promoUntil": promo_until,
            "promoText": promo.get("text") or "",
        })
    out.sort(key=lambda x: (x["remainPercent"] is None, x["remainPercent"] if x["remainPercent"] is not None else 999))
    return out


def _wb_fetch_growth(token, uid):
    """抓取 WorkBuddy 成长计划（活跃地图）连续登录天数与兑换档位。"""
    req = urllib.request.Request(
        "https://www.workbuddy.cn/v2/activity/growth/streak",
        headers=_wb_models_headers(token, uid),
    )
    with urllib.request.urlopen(req, timeout=20) as r:
        obj = json.loads(r.read().decode())
    if obj.get("code") != 0:
        raise RuntimeError("growth/streak 返回 code=%s" % obj.get("code"))
    d = obj.get("data") or {}
    st = d.get("streak") or {}
    rs = d.get("redemption_status") or {}
    tiers = []
    for t in rs.get("tiers") or []:
        if not isinstance(t, dict):
            continue
        tier = str(t.get("tier") or "")
        tiers.append({
            "tier": tier,
            "days": t.get("days"),
            "credit": t.get("credit"),
            "energy": t.get("energy"),
            "cards": t.get("cards"),
            "chances": t.get("chances"),
            "status": rs.get("tier_%s_status" % tier),
        })
    return {
        "days": st.get("days"),
        "monthTotalDays": st.get("month_total_days"),
        "nextTier": st.get("next_tier"),
        "nextTierRemaining": st.get("next_tier_remaining"),
        "makeupCards": (d.get("makeup_cards") or {}).get("balance"),
        "tiers": tiers,
    }


def collect_wb_models():
    token, uid = _wb_credentials()
    if not token:
        return {"models": None, "source": "未提供 WorkBuddy 凭据（WB_ACCESS_TOKEN）"}
    models = _wb_fetch_models(token, uid)
    print("[debug workbuddy] models:", [(m["name"], m["usedPercent"], m["status"]) for m in models])
    growth = None
    try:
        growth = _wb_fetch_growth(token, uid)
        print("[debug workbuddy] growth:", growth)
    except Exception as exc:
        print("[debug workbuddy] growth 采集失败（不影响额度）:", str(exc)[:160])
    return {"models": models, "growth": growth}


def collect_workbuddy():
    """复用 OAuth Bearer token 直接查 get-user-resource。

    鉴权走 Authorization: Bearer（不是网页 Cookie），与 magpie-codebuddy 等客户端一致。
    响应路径 data.Response.Data.Accounts[]，每包到期优先 DeductionEndTime（毫秒），
    体验版（CapacityType=4）以 CycleEndTime 为主口径（当月有效不结转）。
    """
    token, uid = _wb_credentials()
    if not token:
        raise RuntimeError("未提供 WorkBuddy 凭据（WB_ACCESS_TOKEN）")

    endpoints = [
        "https://www.workbuddy.cn/billing/meter/get-user-resource",
        "https://copilot.tencent.com/billing/meter/get-user-resource",
        "https://copilot.tencent.com/v2/billing/meter/get-user-resource",
    ]
    headers = {
        "Authorization": "Bearer " + token,
        "X-User-Id": uid,
        "Accept": "application/json",
        "Content-Type": "application/json",
        "User-Agent": "WorkBuddy",
    }
    payload = None
    used_ep = None
    for ep in endpoints:
        try:
            req = urllib.request.Request(ep, data=b"{}", method="POST", headers=headers)
            with urllib.request.urlopen(req, timeout=20) as r:
                body = json.loads(r.read().decode())
            if body.get("code") == 0 and isinstance(body.get("data"), dict):
                payload = body
                used_ep = ep
                break
            print("[debug workbuddy]", ep, "code=", body.get("code"), "msg=", str(body.get("data"))[:100])
        except Exception as e:
            print("[debug workbuddy]", ep, "err:", str(e)[:100])
    if payload is None:
        raise RuntimeError("get-user-resource 所有端点均未返回有效数据")

    inner = (((payload.get("data") or {}).get("Response") or {}).get("Data") or {})
    accounts = inner.get("Accounts")
    if not isinstance(accounts, list):
        print("[debug workbuddy] data keys:", list(inner.keys())[:20])
        raise RuntimeError("响应中缺少 data.Response.Data.Accounts")
    print("[debug workbuddy] endpoint:", used_ep, "packs:", len(accounts))

    now = datetime.datetime.now(BJ).timestamp()
    total = 0.0
    cands = []
    packs = []
    for a in accounts:
        if not isinstance(a, dict):
            continue
        status = str(a.get("Status", "0"))
        def precise(key):
            v = a.get(key + "Precise")
            if v is None:
                v = a.get(key) or 0
            try:
                return float(v)
            except (TypeError, ValueError):
                return 0.0
        remain = precise("CycleCapacityRemain")
        size = precise("CycleCapacitySize")
        used = precise("CycleCapacityUsed")
        ded = _wb_parse_expire(a.get("DeductionEndTime"))
        cyc = _wb_parse_expire(a.get("CycleEndTime"))
        exp = _wb_parse_expire(a.get("ExpiredTime"))
        # 体验版（CapacityType=4）按当月有效、不结转，取 CycleEndTime 与 DeductionEndTime 中较早者
        cap_type = str(a.get("CapacityType", ""))
        if cap_type == "4" and cyc:
            eff = min([x for x in (cyc, ded) if x]) if ded else cyc
        else:
            eff = ded or cyc or exp
        expired = status in ("2", "3") or (exp and datetime.datetime.fromisoformat(exp).timestamp() < now)
        if eff and datetime.datetime.fromisoformat(eff).timestamp() < now:
            expired = True
        if expired:
            continue
        total += remain
        packs.append({
            "desc": a.get("PackageName") or a.get("SubProductName") or a.get("PackageCode") or "?",
            "day": str(a.get("CycleStartTime") or "")[:10],
            "expire": (eff or "")[:16],
            "limit": round(size, 2),
            "used": round(used, 2),
            "remaining": round(remain, 2),
        })
        if eff and remain > 0:
            cands.append((eff, packs[-1]["desc"], round(remain, 2)))
    cands.sort()
    packs.sort(key=lambda x: x["expire"] or "9999")
    print("[debug workbuddy] earliest:", cands[:5])
    out = {
        "expire": cands[0][0] if cands else None,
        "balance": "余额 %s 积分" % round(total, 2),
        "packs": packs,
        "source": "签到时回读 get-user-resource → DeductionEndTime / CycleEndTime（Bearer）",
    }
    try:
        out["models"] = _wb_fetch_models(token, uid)
        print("[debug workbuddy] models:", [(m["name"], m["usedPercent"], m["status"]) for m in out["models"]])
    except Exception as exc:
        print("[debug workbuddy] 限免模型额度抓取失败（不影响积分）:", str(exc)[:150])
    return out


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


# AtomGit 为 7 天一轮权益续领（非积分到账、非过期），不记入领取记录
CLAIM_SKIP = {"atomgit-grow"}
# AStudio 的 points/balance 只给汇总池，用余额增量识别当日到账
CLAIM_DELTA = {"astudio-daily"}


def run_url():
    server = os.environ.get("GITHUB_SERVER_URL") or "https://github.com"
    repo = os.environ.get("GITHUB_REPOSITORY") or ""
    rid = os.environ.get("GITHUB_RUN_ID") or ""
    if repo and rid:
        return "%s/%s/actions/runs/%s" % (server, repo, rid)
    return None


def pack_sig(p):
    return (
        str(p.get("desc") or ""), str(p.get("day") or ""),
        str(p.get("expire") or ""), str(p.get("limit") or ""),
    )


def parse_bj_ts(s):
    s = str(s or "").strip().replace(" ", "T")
    if not s:
        return None
    if len(s) == 16:
        s += ":00"
    if "+" not in s and not s.endswith("Z"):
        s += "+08:00"
    try:
        return datetime.datetime.fromisoformat(s).timestamp()
    except ValueError:
        return None


def is_daily_reset(p):
    """判断当日发放、次日零点清零（不结转）的积分笔。"""
    start = parse_bj_ts(str(p.get("day") or "")[:10] + "T00:00:00")
    end = parse_bj_ts(p.get("expire"))
    if start is None or end is None:
        return False
    return 0 < end - start <= 86400


def build_claims(platform, name, old_packs, new_packs, updates, ts):
    """对比本次与上次逐笔包，生成本次新增到账的领取记录（含当日清零笔）。"""
    if platform in CLAIM_SKIP or not new_packs:
        return []
    out = []
    balance = updates.get("balance")
    url = run_url()
    if platform in CLAIM_DELTA:
        old_act = next((p.get("limit") for p in old_packs if p.get("desc") == "活动积分"), None)
        new_act = next((p.get("limit") for p in new_packs if p.get("desc") == "活动积分"), None)
        if old_act is not None and new_act is not None and float(new_act) > float(old_act):
            out.append({
                "at": ts, "day": ts[:10], "platform": name, "repo": platform,
                "desc": "每日登录积分（活动积分池）",
                "amount": round(float(new_act) - float(old_act), 3),
                "expire": (next((p.get("expire") for p in new_packs if p.get("desc") == "活动积分"), None) or None),
                "balance": balance, "run": url,
            })
        return out
    if not old_packs:  # 首次采集，存量不冒充今日领取
        return []
    seen = {pack_sig(p) for p in old_packs}
    for p in new_packs:
        sig = pack_sig(p)
        if sig in seen:
            continue
        seen.add(sig)
        lim = p.get("limit")
        daily = is_daily_reset(p)
        # 汇总型或额度字段缺失时不记录为具体金额，但当日签到笔仍记录「领到了什么」
        if lim is None or float(lim) <= 0:
            if not daily:
                continue
            amount = None
        else:
            amount = round(float(lim), 3)
        out.append({
            "at": ts, "day": p.get("day") or ts[:10], "platform": name, "repo": platform,
            "desc": p.get("desc") or "积分包",
            "amount": amount,
            "expire": p.get("expire") or None,
            "balance": balance, "run": url,
            "daily": True if daily else None,
        })
    return out


def merge(token, platform, updates):
    ts = now_bj()
    updates = dict(updates)
    if not updates:
        print("[report] %s 无新数据，跳过写入" % platform)
        return False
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
            old_packs = list((data.get("packs") or {}).get(platform) or [])
            for k, v in updates.items():
                if k == "packs":
                    if v:
                        data.setdefault("packs", {})[platform] = v
                        if platform == "trae-daily":
                            data["traePacks"] = v
                        elif platform == "workbuddy-daily":
                            data["wbPacks"] = v
                        if not updates.get("expire"):
                            auto_exp = earliest_live_pack(v)
                            if auto_exp:
                                target["expire"] = norm_expire(auto_exp)
                elif k == "models":
                    if v:
                        data["wbModels"] = v
                        data["wbModelsAt"] = ts
                elif v not in (None, "", []):
                    target[k] = v
            target["reportedAt"] = ts
            target["lastCheckin"] = ts[:16]
            if updates.get("expire"):
                target["visibility"] = "auto"
            data["snapshot"] = ts
            claims = build_claims(platform, target["name"], old_packs, updates.get("packs"), updates, ts)
            if claims:
                existing = data.setdefault("claims", [])
                keys = {(c.get("repo"), c.get("day") or str(c.get("at") or "")[:10],
                         c.get("desc"), c.get("expire"), c.get("amount")) for c in existing}
                for c in claims:
                    k = (c.get("repo"), c.get("day") or str(c.get("at") or "")[:10],
                         c.get("desc"), c.get("expire"), c.get("amount"))
                    if k not in keys:
                        existing.append(c)
                        keys.add(k)
                existing.sort(key=lambda c: c.get("at") or "", reverse=True)
                data["claims"] = existing[:400]
                print("[report] 新增领取记录 %d 条: %s" % (
                    len(claims), ", ".join("%s %s" % (c.get("amount"), c.get("desc")) for c in claims[:5])
                ))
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


# 额度无变化时，最多隔这么久刷新一次看板「更新于」时间戳
# 2027-01-01：1 小时太长（用户误以为看板停更），缩到 30 分钟
WB_STAMP_REFRESH_SEC = 1800


def _norm_wb_list(items):
    """按 id 排序后比较，避免接口返回顺序变化被误判成数据变化。"""
    try:
        rows = [json.loads(json.dumps(x, sort_keys=True)) for x in (items or [])]
        return sorted(rows, key=lambda x: str(x.get("id") or x.get("name") or ""))
    except Exception:
        return items


def merge_wb_models(token, models, growth=None):
    """只更新 WorkBuddy 限免模型额度与成长计划连续天数，不动签到字段。

    每 10 分钟轮询时，数据没有变化就跳过 commit（避免一天上百个空提交），
    但最多每小时刷新一次时间戳，保证看板「更新于」不会太旧。
    """
    ts = now_bj()
    for attempt in range(6):
        try:
            f = gh_request(API, token)
            data = json.loads(base64.b64decode(f["content"]).decode("utf-8"))
            same_models = _norm_wb_list(data.get("wbModels")) == _norm_wb_list(models)
            same_growth = (not growth) or (data.get("wbGrowth") == growth)
            if same_models and same_growth:
                try:
                    old = datetime.datetime.fromisoformat(str(data.get("wbModelsAt") or ""))
                    age = abs((datetime.datetime.fromisoformat(ts) - old).total_seconds())
                except Exception:
                    age = 1e9
                if age < WB_STAMP_REFRESH_SEC:
                    print("[report] wbModels 无变化（距上次更新 %d 分钟），跳过写入" % int(age // 60))
                    return True
            data["wbModels"] = models
            data["wbModelsAt"] = ts
            if growth:
                data["wbGrowth"] = growth
                data["wbGrowthAt"] = ts
            gh_request(API, token, "PUT", {
                "message": "chore: update WorkBuddy free model quotas (%s)" % ts[:16],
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


# AtomGit 5 小时窗口额度无变化时，最多隔这么久刷新一次时间戳
# 2027-01-01：1 小时太长，缩到 30 分钟
ATOMGIT_STAMP_REFRESH_SEC = 1800


def _norm_json(obj):
    try:
        return json.loads(json.dumps(obj or {}, sort_keys=True))
    except Exception:
        return obj


def merge_atomgit(token, updates):
    """只刷新 AtomGit 5 小时窗口额度（10 分钟轮询），不动签到字段。

    额度没变时不写 commit（最多 1 小时刷一次 atomgitQuotaAt 心跳），
    避免 10 分钟一轮带来上百个空提交与 Pages 重复部署。
    """
    ts = now_bj()
    if not updates:
        print("[report] atomgit-grow 无新数据，跳过写入")
        return False
    quota = updates.get("quota") or {}
    balance = updates.get("balance")
    expire = norm_expire(updates.get("expire")) if updates.get("expire") else None
    packs = updates.get("packs") or []
    for attempt in range(6):
        try:
            f = gh_request(API, token)
            data = json.loads(base64.b64decode(f["content"]).decode("utf-8"))
            target = next((p for p in data["platforms"] if p["repo"] == "atomgit-grow"), None)
            if target is None:
                print("[report] 未知平台 atomgit-grow，跳过")
                return False
            old_packs = (data.get("packs") or {}).get("atomgit-grow") or []
            same = (
                _norm_json(target.get("quota")) == _norm_json(quota)
                and target.get("balance") == balance
                and (not expire or norm_expire(target.get("expire")) == expire)
                and (not packs or _norm_json(old_packs) == _norm_json(packs))
            )
            if same:
                try:
                    old = datetime.datetime.fromisoformat(str(target.get("atomgitQuotaAt") or ""))
                    age = abs((datetime.datetime.fromisoformat(ts) - old).total_seconds())
                except Exception:
                    age = 1e9
                if age < ATOMGIT_STAMP_REFRESH_SEC:
                    print("[report] atomgit-grow 额度无变化（距上次更新 %d 分钟），跳过写入" % int(age // 60))
                    return True
            target["balance"] = balance
            target["quota"] = quota
            target["atomgitQuotaAt"] = ts
            if expire:
                target["expire"] = expire
            if packs:
                data.setdefault("packs", {})["atomgit-grow"] = packs
            gh_request(API, token, "PUT", {
                "message": "chore: refresh AtomGit 5h window quota (%s)" % ts[:16],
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
    ap.add_argument("--platform", choices=sorted(COLLECTORS))
    ap.add_argument("--models-only", action="store_true",
                    help="只抓 WorkBuddy 限免模型每日免费额度")
    ap.add_argument("--atomgit-quota", action="store_true",
                    help="只刷新 AtomGit 5 小时窗口额度（10 分钟轮询用）")
    ap.add_argument("--token", default=os.environ.get("CREDITS_DASHBOARD_TOKEN", ""))
    args = ap.parse_args()

    if not args.token:
        print("[report] 未配置 CREDITS_DASHBOARD_TOKEN，跳过上报")
        return 0
    if args.atomgit_quota:
        try:
            updates = collect_atomgit()
            ok = merge_atomgit(args.token, updates)
            print("[report] atomgit-grow 额度刷新%s: %s" % (
                "成功" if ok else "跳过", updates.get("balance")))
        except Exception as exc:
            print("[report] atomgit-grow 额度刷新失败（不影响守护）: %s" % str(exc)[:200])
        return 0
    if args.models_only:
        try:
            updates = collect_wb_models()
            models = updates.get("models")
            ok = merge_wb_models(args.token, models, updates.get("growth")) if models else False
            print("[report] wbModels 上报%s: %s" % (
                "成功" if ok else "跳过",
                [(m["name"], m["usedPercent"], m["remainPercent"], m["status"]) for m in (models or [])],
            ))
        except Exception as exc:
            print("[report] wbModels 失败（不影响签到）: %s" % str(exc)[:200])
        return 0
    if not args.platform:
        print("[report] 缺少 --platform")
        return 2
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
