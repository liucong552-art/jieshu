"""Read-only combined node views and diagnostics."""
import datetime as dt
import json
from pathlib import Path
import re
import runpy
import time

BJ = dt.timezone(dt.timedelta(hours=8))
VLESS = Path("/var/lib/vless-reality")
SOCKS = Path("/var/lib/socks5-manager")
VLESS_QUERY = Path("/usr/local/lib/vless-reality/quota-query.py")
SOCKS_CORE = Path("/usr/local/lib/socks5-manager/socks5.py")
PHASES = {"monitor": "监测", "hold": "降速保护", "cooldown": "冷却", "static": "静态"}


def timestamp(value):
    return dt.datetime.fromtimestamp(value, BJ).strftime("%Y-%m-%d %H:%M:%S") if value else "—"


def countdown(value):
    if value is None:
        return "—"
    value = max(0, value)
    d, left = divmod(value, 86400)
    h, left = divmod(left, 3600)
    m, seconds = divmod(left, 60)
    return f"{d}天{h}时" if d else f"{h}时{m}分" if h else f"{m}分{seconds}秒"


def amount(value):
    if value is None:
        return "未知"
    return "0 B" if value == 0 else f"{value/1024**3:.3f} GiB" if value >= 1024**2 else f"{value:,} B"


def output(api, *command):
    try:
        return api.run(*command, capture=True)
    except (api.Failure, OSError):
        return None


def table_rows(items, table):
    return [item for item in items if any(isinstance(rec, dict) and rec.get("table") == table
                                          for rec in item.values())]


def wireguard_key(meta):
    return (meta.get("WG_IF"), meta.get("MARK"), meta.get("TABLE_ID"),
            meta.get("RULE_PRIORITY"), meta.get("HANDSHAKE_MAX", "180"))


def ready(api, key):
    interface, mark, table, priority, age = key
    if not interface or not all(str(raw or "").isdigit() for raw in (mark, table, priority, age)):
        return "配置异常"
    result = api.run("jieshu-wg", "ready", interface, mark, table, priority, age,
                     capture=True, check=False, timeout=18)
    return "正常" if result.returncode == 0 else (result.stderr.strip() or "故障")


def snapshot(api, *, check_wg=True):
    now = int(time.time())
    raw = output(api, "nft", "-j", "-n", "-a", "list", "ruleset")
    rules = json.loads(raw).get("nftables", []) if raw else None
    units = output(api, "systemctl", "list-units", "--type=service", "--all", "--plain", "--no-legend", "--no-pager")
    unit_status = {cols[0]: cols[2] for row in (units or "").splitlines()
                   if len(cols := row.split()) >= 3}
    ss = output(api, "ss", "-Hltn")
    listeners = {value.rsplit(":", 1)[-1] for row in (ss or "").splitlines()
                 if len(cols := row.split()) >= 4 for value in [cols[3]]}
    table_names = {r["table"]["name"] for r in rules or () if "table" in r}
    by_set = {x["set"]["name"]: x["set"] for x in rules or () if "set" in x}
    bans = {match[1] for row in rules or () if (match := re.match(
        r"jshcidr:([0-9]+):", row.get("rule", {}).get("comment", "")))}
    for item in by_set.get("banned", {}).get("elem", ()):
        if isinstance(item, dict):
            data = item.get("elem", item)
            data = data.get("val", data) if isinstance(data, dict) else {}
            fields = data.get("concat", ()) if isinstance(data, dict) else ()
            if fields:
                bans.add(str(fields[-1]))
    policies = {}
    if Path("/var/lib/portbw-tbf/policies.json").is_file():
        raw_limits = output(api, "portbw", "report", "--json")
        if raw_limits:
            policies = {str(x["port"]): x["directions"] for x in json.loads(raw_limits)}
        else:
            policies = dict.fromkeys(api.read(Path("/var/lib/portbw-tbf/policies.json")).get("ports", {}))
    kernel = None
    if rules and VLESS_QUERY.is_file() and "vr_pq" in table_names:
        quota_api = runpy.run_path(str(VLESS_QUERY))
        try:
            kernel = quota_api["index"]({"nftables": rules})
        except ValueError:
            pass
    wireguard = {}
    nodes = []
    if api.installed("vless"):
        path = VLESS / "main/main.env"
        for file in (path, *sorted((VLESS / "temp").glob("*.env"))):
            meta = api.fields(file)
            p = meta.get("PORT")
            if not p or not p.isdecimal():
                continue
            expire = int(meta.get("EXPIRE_EPOCH", "0")) if file != path else None
            q = api.fields(VLESS / "quota" / f"{p}.env")
            declared = meta.get("PQ_LIMIT_BYTES")
            total = int(q["ORIGINAL_LIMIT_BYTES"]) if q else int(declared) if declared else None
            missing_quota = bool(declared and not q)
            used = limit = None
            if q and kernel is not None and q.get("REBUILD_PENDING") != "1":
                try:
                    saved = int(q["SAVED_USED_BYTES"])
                    quota_api["state"](p, total, saved, kernel)
                    used = min(total, saved + quota_api["live"](p, kernel))
                    limit = total - used
                except (ValueError, KeyError):
                    pass
            iplimit = int(meta.get("IP_LIMIT", "0"))
            family = meta.get("IP_VERSION", "4")
            ipset = by_set.get(f"vr_il{family}_{p}")
            slots = len(ipset.get("elem", [])) if ipset is not None else None
            wg = meta.get("LANDING") == "nat"
            wgstatus = None
            if wg and check_wg:
                key = wireguard_key(meta)
                if key not in wireguard:
                    try:
                        wireguard[key] = ready(api, key)
                    except Exception as error:
                        if isinstance(error, (KeyboardInterrupt, EOFError)):
                            raise
                        wireguard[key] = "无法确认"
                wgstatus = wireguard[key]
            nodes.append(dict(kind="vless", label="WG-NAT" if wg else "VLESS", port=p, id=file.stem,
                              main=file == path, unit="xray.service" if file == path else f"{file.stem}.service",
                              expires=expire, quota=total, used=used, left=limit, slots=slots, iplimit=iplimit,
                              interval=int(q.get("RESET_INTERVAL_SECONDS", "0")),
                              reset=int(q.get("NEXT_RESET_EPOCH", "0")),
                              pending=missing_quota or q.get("REBUILD_PENDING") == "1",
                              deleting=meta.get("DELETE_PENDING") == "1", wg=wgstatus,
                              grace=int(meta.get("WATCHDOG_GRACE_START_EPOCH", "0") or 0)))
    if api.installed("socks5") and SOCKS_CORE.is_file():
        socks = runpy.run_path(str(SOCKS_CORE))
        snaps = {name: table_rows(rules or (), name) for name in ("s5m_ip", "s5m_quota")}
        for file in sorted((SOCKS / "nodes").glob("*.json")):
            n = api.read(file)
            q = n.get("quota")
            used = left = None
            if q and rules is not None:
                try:
                    used = min(q["original"], q["saved"] + socks["live_bytes"](n, snaps))
                    left = q["original"] - used
                except socks["Fail"]:
                    pass
            next_reset = (q or {}).get("reset_at") or 0
            nodes.append(dict(kind="socks5", label="SOCKS5", port=str(n["port"]), id=n["id"], main=False,
                              public=str(n["public_port"]), unit=socks["service"](n), expires=n["expires"],
                              quota=q["original"] if q else None, used=used, left=left,
                              slots=socks["occupied_ip_slots"](n, snaps["s5m_ip"]), iplimit=n["ip_limit"],
                              interval=socks["D30"] if next_reset else 0, reset=next_reset,
                              pending=n["pending"], deleting=n["phase"] == "deleting", wg=None, grace=0))
    for n in nodes:
        p = n["port"]
        restriction = []
        if f"pause_vless_{p}" in table_names:
            restriction.append("已封禁")
        if p in bans:
            restriction.append("黑名单")
        if f"s5wl_{p}" in table_names:
            restriction.append("白名单")
        elif (Path("/etc/jsh-whitelist") / f"{p}.nft").is_file():
            restriction.append("白名单未加载")
        status = "清理中" if n["deleting"] else "已到期" if n["expires"] and n["expires"] <= now else (
            "无法确认" if ss is None or units is None else "运行中" if unit_status.get(n["unit"]) == "active"
            and p in listeners else "服务或监听异常")
        flags = policies.get(p, {})
        n.update(firewall="、".join(restriction) or ("无法确认" if rules is None else "无"),
                 limit=("无法确认" if flags is None else " / ".join(
                     f"{'上传' if d=='up' else '下载'}{float(row['target'])/1000000:g}Mbps"
                     f" {PHASES.get(row['phase'], row['phase'])}{'' if row.get('healthy') else '异常'}"
                     for d,row in flags.items())) or "未限速",
                 status=status, ttl=None if n["expires"] is None else n["expires"]-now)
    return now, nodes


def render(nodes):
    for n in nodes:
        p = n["port"] + (f"（公网 {n['public']}）" if n.get("public", n["port"]) != n["port"] else "")
        quota = "不限量" if n["quota"] is None else " / ".join(amount(n[k]) for k in ("quota","used","left"))
        slots = "未启用" if not n["iplimit"] else f"{n['slots'] if n['slots'] is not None else '?'}/{n['iplimit']}"
        print(f"{p}  {n['label']}  {n['status']}  剩余 {countdown(n['ttl'])}  到期 {timestamp(n['expires'])}")
        print(f"    配额总/已用/剩余 {quota} · IP占位 {slots} · {n['limit']} · 防火墙 {n['firewall']}")
        if n["wg"] is not None:
            print(f"    WG {n['wg']}" + (f" · 清理宽限剩余 {countdown(n['grace'] + 259200 - int(time.time()))}" if n["grace"] else ""))


def reset_view(api, choose):
    now, nodes = snapshot(api, check_wg=False)
    sort = choose("重置时间排序", [("按端口", "port"), ("按最近重置时间", "reset")])
    if not sort:
        return
    for n in sorted(nodes, key=lambda n: (n["reset"] or 10**15, int(n["port"])) if sort == "reset" else int(n["port"])):
        reset = n["reset"]
        status = ("不限量" if n["quota"] is None else "配置异常" if n["pending"] or bool(reset) != bool(n["interval"])
                  else "未启用" if not reset else "到期前无下次重置" if n["expires"] and reset >= n["expires"]
                  else "到点待执行" if reset <= now else "等待重置")
        print(n["port"], n["label"], "30天" if reset and n["interval"] else "—",
              timestamp(reset), countdown(reset-now) if reset else "—", status)


def diagnose(app, api):
    _, nodes = snapshot(api)
    render(nodes)
    print("\n公网入站与外部防火墙：未进行外部验证")
    pending = [n["port"] for n in nodes if n["deleting"] or n["pending"]]
    if pending:
        print("待清理或配额事务："+"、".join(pending))
    source = Path("/usr/local/lib/jieshu-portstate.py")
    if source.is_file():
        try:
            ports = runpy.run_path(str(source))["inspect_ports"]()
            managed = {int(n["port"]) for n in nodes}
            orphan = {p: causes for p,causes in ports.items()
                      if p not in managed and causes-{"系统监听"}}
            for p,causes in sorted(orphan.items()):
                print(f"端口 {p} 保留或残留规则："+ "、".join(sorted(causes)))
        except (OSError, RuntimeError, ValueError) as error:
            print(f"无法确认端口残留：{error}")
    for meta_file in (VLESS / "main/main.env", Path("/etc/socks5-manager/settings.json")):
        if not meta_file.is_file():
            continue
        if meta_file.suffix == ".env":
            name = api.fields(meta_file).get("PUBLIC_DOMAIN")
        else:
            name = api.read(meta_file).get("host")
        if name and name not in ("AUTO", "-"):
            try:
                result = api.run("getent", "ahostsv4", name, capture=True, check=False, timeout=8)
                addresses = sorted({l.split()[0] for l in result.stdout.splitlines() if l.strip()})
            except OSError:
                addresses = []
            print(f"DNS {name}: " + ("、".join(addresses) if addresses else "无法确认"))
    if api.installed("wg-vps"):
        for dev in ("wg-nat",):
            print(f"{dev} 防护和真实出口检查")
            code = api.run("wg_nat_healthcheck.sh", "--read-only", check=False, timeout=45).returncode
            print("已验证" if not code else "异常或无法确认，按检查输出定位")
    if api.installed("nat"):
        api.run("jieshu-wg", "status", "wg-exit", check=False)
