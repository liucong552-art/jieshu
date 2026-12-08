"""Read-only combined node views and diagnostics."""
import datetime as dt
import json
import os
from pathlib import Path
import re
import runpy
import shutil
import subprocess
import sys
import time
import unicodedata

BJ = dt.timezone(dt.timedelta(hours=8))
VLESS = Path("/var/lib/vless-reality")
SOCKS = Path("/var/lib/socks5-manager")
VLESS_QUERY = Path("/usr/local/lib/vless-reality/quota-query.py")
SOCKS_CORE = Path("/usr/local/lib/socks5-manager/socks5.py")
D30 = 30 * 86400
PHASES = {"monitor": "监测", "hold": "降速保护", "cooldown": "冷却", "static": "静态"}
STATUS_COLORS = {
    "运行中": 32, "正常": 32, "配置异常": 31, "服务或监听异常": 31, "异常": 31,
    "已到期": 31, "已封禁": 31, "待恢复": 33, "用尽": 31, "清理中": 33,
    "无法确认": 33, "白名单未加载": 33, "封禁未加载": 33, "防护异常": 31, "到点待执行": 33, "等待重置": 32,
}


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
    for exponent, unit in reversed(list(enumerate(("KiB", "MiB", "GiB", "TiB", "PiB", "EiB"), start=1))):
        scale = 1024 ** exponent
        if value >= scale:
            return f"{value/scale:.2f} {unit}"
    return f"{value:,} B"


def output(api, *command):
    try:
        return api.run(*command, capture=True)
    except (api.Failure, OSError, subprocess.SubprocessError):
        return None


def table_rows(items, table):
    return [item for item in items if any(
        isinstance(rec, dict) and rec.get("family") == "inet"
        and (rec.get("table") == table or (kind == "table" and rec.get("name") == table))
        for kind, rec in item.items())]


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


def integer(value):
    text = str(value)
    return int(text) if re.fullmatch(r"[0-9]{1,18}", text) else None


def vless_records(api):
    if not api.installed("vless"):
        return
    main = VLESS / "main/main.env"
    for path in (main, *sorted((VLESS / "temp").glob("*.env"))):
        meta = api.fields(path)
        port = integer(meta.get("PORT"))
        if port is not None and 1 <= port <= 65535:
            quota = api.fields(VLESS / "quota" / f"{port}.env")
            yield path.stem, path == main, str(port), meta, quota


def socks_records(api):
    if api.installed("socks5"):
        for path in sorted((SOCKS / "nodes").glob("*.json")):
            node = api.read(path)
            if node and node.get("id") == path.stem:
                yield node


def vless_quota(meta, quota):
    declared = meta.get("PQ_LIMIT_BYTES") or None
    total = integer(quota.get("ORIGINAL_LIMIT_BYTES", declared))
    invalid = bool((declared and (not quota or integer(declared) != total))
                   or (quota and not total))
    return total, invalid or quota.get("REBUILD_PENDING") == "1"


def reset_records(api):
    for _, main, port, meta, quota in vless_records(api):
        total, pending = vless_quota(meta, quota)
        yield dict(port=port, label="WG-NAT" if meta.get("LANDING") == "nat" else "VLESS",
                   quota=total, pending=pending or bool(integer(meta.get("RENEW_EXPIRE_EPOCH"))),
                   created=integer(meta.get("CREATE_EPOCH")), expires=None if main else integer(meta.get("EXPIRE_EPOCH")),
                   deleting=meta.get("DELETE_PENDING") == "1",
                   interval=integer(quota.get("RESET_INTERVAL_SECONDS") or 0),
                   reset=integer(quota.get("NEXT_RESET_EPOCH") or 0))
    for node in socks_records(api):
        quota = node.get("quota") or {}
        reset = quota.get("reset_at") or 0
        yield dict(port=str(node["port"]), label="SOCKS5", quota=integer(quota.get("original")),
                   pending=bool(node.get("pending") or (quota and not integer(quota.get("original")))),
                   created=integer(node.get("created")), expires=integer(node.get("expires")),
                   deleting=node.get("phase") == "deleting",
                   interval=D30 if reset else 0, reset=integer(reset))


def abnormal(node):
    return (node["status"] != "运行中" or node["wg"] not in ("正常", None) or node["pending"]
            or node.get("guard") in ("防护异常", "无法确认")
            or node["limit"] == "无法确认" or "异常" in node["limit"]
            or "未加载" in node["firewall"] or node["firewall"] == "无法确认")


def snapshot(api, *, check_wg=True):
    now = int(time.time())
    # The native SOCKS5 validator expects symbolic protocol names in nft JSON.
    raw = output(api, "nft", "-j", "-a", "list", "ruleset")
    try:
        rules = json.loads(raw)["nftables"] if raw else None
    except (ValueError, KeyError, TypeError):
        rules = None
    units = output(api, "systemctl", "list-units", "--type=service", "--all", "--plain", "--no-legend", "--no-pager")
    unit_status = {cols[0]: cols[2] for row in (units or "").splitlines()
                   if len(cols := row.split()) >= 3}
    ss = output(api, "ss", "-Hltn")
    listeners = {value.rsplit(":", 1)[-1] for row in (ss or "").splitlines()
                 if len(cols := row.split()) >= 4 for value in [cols[3]]}
    table_names = {r["table"]["name"] for r in rules or () if "table" in r}
    by_set = {(x["set"]["table"], x["set"]["name"]): x["set"] for x in rules or () if "set" in x}
    ip_tags = {row.get("comment") for item in rules or ()
               if (row := item.get("rule")) and row.get("table") == "vr_iplimit"}
    bans = {match[1] for row in rules or () if (match := re.match(
        r"jshcidr:([0-9]+):", row.get("rule", {}).get("comment", "")))}
    for item in by_set.get(("jsh_ipban", "banned"), {}).get("elem", ()):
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
    for tag, main, p, meta, q in vless_records(api):
        expire = None if main else integer(meta.get("EXPIRE_EPOCH"))
        total, pending = vless_quota(meta, q)
        used = left = None
        if total and q and kernel is not None and not pending:
            try:
                saved = int(q["SAVED_USED_BYTES"])
                quota_api["state"](p, total, saved, kernel)
                used = min(total, saved + quota_api["live"](p, kernel))
                left = total - used
            except (ValueError, KeyError, TypeError):
                pass
        ip_policy = api.fields(VLESS / "iplimit" / f"{p}.env")
        iplimit = integer(ip_policy.get("IP_LIMIT", meta.get("IP_LIMIT", "0")))
        family = ip_policy.get("IP_VERSION", meta.get("IP_VERSION", "4"))
        ipset = by_set.get(("vr_iplimit", f"vr_il{family}_{p}"))
        slots = len(ipset.get("elem", [])) if ipset is not None else None
        guard = "正常"
        if rules is None:
            guard = "无法确认"
        elif (pending or (total is not None and left is None) or iplimit is None
              or (not main and f"vr-il-family-{p}" not in ip_tags)
              or (iplimit and (ipset is None or any(f"vr-il-{name}-{p}" not in ip_tags
                                                   for name in ("refresh", "claim", "drop"))))):
            guard = "防护异常"
        wg = meta.get("LANDING") == "nat"
        wgstatus = None
        if wg and check_wg:
            key = wireguard_key(meta)
            if key not in wireguard:
                try:
                    wireguard[key] = ready(api, key)
                except (api.Failure, OSError, subprocess.SubprocessError):
                    wireguard[key] = "无法确认"
            wgstatus = wireguard[key]
        nodes.append(dict(kind="vless", label="WG-NAT" if wg else "VLESS", port=p, id=tag,
                          main=main, unit="xray.service" if main else f"{tag}.service",
                          expires=expire, quota=total, used=used, left=left, slots=slots, iplimit=iplimit,
                          sticky=ip_policy.get("IP_STICKY_SECONDS", meta.get("IP_STICKY_SECONDS")),
                          domain=meta.get("PUBLIC_DOMAIN"), guard=guard,
                          pending=pending or (not main and not expire),
                          deleting=meta.get("DELETE_PENDING") == "1", wg=wgstatus,
                          grace=integer(meta.get("WATCHDOG_GRACE_START_EPOCH")) or 0))
    if SOCKS_CORE.is_file() and api.installed("socks5"):
        socks = runpy.run_path(str(SOCKS_CORE))
        snaps = {name: table_rows(rules or (), name) for name in ("s5m_ip", "s5m_quota")}
        for n in socks_records(api):
            q = n.get("quota")
            used = left = None
            guard = "无法确认"
            if rules is not None:
                guard = "正常" if socks["ready"](n, snaps) else "防护异常"
                if q:
                    try:
                        used = min(q["original"], q["saved"] + socks["live_bytes"](n, snaps))
                        left = q["original"] - used
                    except socks["Fail"]:
                        guard = "防护异常"
            nodes.append(dict(kind="socks5", label="SOCKS5", port=str(n["port"]), id=n["id"], main=False,
                              public=str(n["public_port"]), unit=socks["service"](n), expires=n["expires"],
                              quota=q["original"] if q else None, used=used, left=left,
                              slots=socks["occupied_ip_slots"](n, snaps["s5m_ip"]), iplimit=n["ip_limit"],
                              sticky=n["sticky"], domain=n.get("host"), guard=guard,
                              pending=n["pending"] or n.get("pending_ip", False),
                              deleting=n["phase"] == "deleting", wg=None, grace=0))
    for n in nodes:
        p = n["port"]
        restriction = []
        if f"pause_vless_{p}" in table_names:
            restriction.append("已封禁")
        elif (Path("/var/lib/jieshu/node-pauses") / p).is_file():
            restriction.append("封禁未加载")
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


def display_width(value):
    return sum(0 if unicodedata.combining(ch) else 2 if unicodedata.east_asian_width(ch) in ("W", "F") else 1
               for ch in value)


def render_table(headers, rows, *, right=()):
    if not rows:
        return
    cells = [[value.split("\n") for value in row] for row in (headers, *rows)]
    widths = [max(display_width(line) for cell in column for line in cell) for column in zip(*cells)]
    # Start each section with the port so narrow terminals keep the same row identity.
    terminal = shutil.get_terminal_size(fallback=(120, 24)).columns
    sections = [[0]]
    used = widths[0] + 2
    for i in range(1, len(headers)):
        if len(sections[-1]) > 1 and used + widths[i] + 1 > terminal:
            sections.append([0])
            used = widths[0] + 2
        sections[-1].append(i)
        used += widths[i] + 1

    colored = sys.stdout.isatty() and os.environ.get("TERM") not in (None, "", "dumb") and "NO_COLOR" not in os.environ

    def pad(value, i, *, header=False):
        spaces = " " * (widths[i] - display_width(value))
        color = STATUS_COLORS.get(value) if colored and not header else None
        body = f"\x1b[{color}m{value}\x1b[0m" if color else value
        return spaces + body if i in right and not header else body + spaces

    for section in sections:
        if section is not sections[0]:
            print()
        bars = ["━" * widths[i] for i in section]
        divide = "┣" + "╋".join(bars) + "┫"
        print("┏" + "┳".join(bars) + "┓")
        for row_number, row in enumerate(cells):
            if row_number:
                print(divide)
            for line in range(max(len(row[i]) for i in section)):
                print("┃" + "│".join(pad(row[i][line] if line < len(row[i]) else "", i, header=row_number == 0)
                                     for i in section) + "┃")
        print("┗" + "┻".join(bars) + "┛")


def render(nodes):
    rows = []
    wg_notes = []
    now = int(time.time())
    for n in nodes:
        port = n["port"]
        public = n.get("public", port)
        label = port if public == port else f"{port}\n公网 {public}"
        unlimited = n["quota"] is None
        total, used, left = (("不限量", "—", "—") if unlimited else
                             tuple(amount(n[k]) for k in ("quota", "used", "left")))
        quota_state = ("待恢复" if n["pending"] else "不限量" if unlimited else
                       "配置异常" if n["quota"] <= 0 else "无法确认" if n["left"] is None else
                       "用尽" if n["left"] == 0 else "正常")
        if unlimited:
            percent = "—"
        elif n["used"] is None or n["quota"] <= 0:
            percent = "未知"
        else:
            ratio = n["used"] / n["quota"]
            percent = f"{ratio:.4%}" if 0 < ratio < 0.0001 else f"{ratio:.2%}"
        slots = "未启用" if not n["iplimit"] else f"{n['slots'] if n['slots'] is not None else '?'}/{n['iplimit']}"
        sticky = f"{n['sticky']}s" if n["iplimit"] and n.get("sticky") else "—"
        wg = n["wg"] or "—"
        if wg not in ("—", "正常", "配置异常", "无法确认", "故障"):
            wg_notes.append(f"{port} WG：" + " ".join(wg.split()))
            wg = "异常"
        elif wg == "故障":
            wg = "异常"
        if n["grace"]:
            wg_notes.append(f"{port} WG 清理宽限剩余 {countdown(n['grace'] + 259200 - now)}")
        status = n["status"]
        if status == "运行中" and n.get("guard") in ("防护异常", "无法确认"):
            status += "\n" + n["guard"]
        rows.append((label, n["label"], status, countdown(n["ttl"]), timestamp(n["expires"]).replace(" ", "\n"),
                     quota_state, total, used, left, percent, slots, sticky,
                     n["limit"].replace(" / ", "\n"), n["firewall"].replace("、", "\n"), wg))
    render_table(("端口", "类型", "状态", "有效期", "到期时间\n北京时间", "配额", "总配额",
                  "已用", "剩余", "用量%", "IP占位", "占位时长", "限速", "防火墙", "WG"),
                 rows, right=(0, 6, 7, 8, 9, 10, 11))
    for note in wg_notes:
        print(note)


def reset_view(api, choose, select_port):
    sort = choose("重置时间查询", [("按端口", "port"), ("按最近重置时间", "reset"),
                                  ("只看指定端口", "selected")])
    if not sort:
        return
    port = select_port() if sort == "selected" else None
    if sort == "selected" and not port:
        return
    now = int(time.time())
    rows = []
    nodes = sorted(reset_records(api), key=lambda n: (
        (n["reset"] or 10**15, int(n["port"])) if sort == "reset" else (int(n["port"]),)))
    for n in nodes:
        if port and n["port"] != port:
            continue
        reset, interval, created = n["reset"], n["interval"], n["created"]
        invalid = (reset is None or interval not in (0, D30) or bool(reset) != bool(interval)
                   or (reset and (not created or reset <= created or (reset - created) % D30)))
        status = ("清理中" if n["deleting"] else "已到期" if n["expires"] and n["expires"] <= now
                  else "配置异常" if invalid or n["pending"] else "不限量" if n["quota"] is None
                  else "未启用" if not reset else "到期前无下次重置" if n["expires"] and reset >= n["expires"]
                  else "到点待执行" if reset <= now else "等待重置")
        rows.append((n["port"], n["label"], "30天" if interval == D30 else "—",
                     timestamp(reset), countdown(reset-now) if reset else "—", status))
    render_table(("端口", "类型", "重置周期", "下次重置（北京时间）", "距下次重置", "重置状态"), rows, right=(0,))
    if not rows:
        print(f"未找到端口 {port}。" if port else "当前没有节点。")


def limit_view(api, port=None):
    raw = output(api, "portbw", "report", "--json")
    try:
        items = json.loads(raw) if raw else []
        if raw is None or not isinstance(items, list):
            raise ValueError
        listeners = output(api, "ss", "-Hltnu")
        listened = {line.split()[4].rsplit(":", 1)[-1] for line in (listeners or "").splitlines()
                    if len(line.split()) > 4}
        rows = []
        for entry in items:
            p = str(entry["port"])
            if port is not None and p != str(port):
                continue
            policy, directions = entry["policy"], entry["directions"]
            auto = policy.get("auto")
            up, down = (directions[d] for d in ("up", "down"))
            current = f"{up['target']/1e6:g}/{down['target']/1e6:g}"
            base = policy["base"]
            normal = f"{base['up']/1e6:g}/{base['down']/1e6:g}"
            reduced = f"{auto['limit']['up']/1e6:g}/{auto['limit']['down']/1e6:g}" if auto else "—"
            phase = "/".join(PHASES.get(d["phase"], d["phase"]) for d in (up, down))
            tuning = (f"{auto['trigger_bp']/100:g}%", f"{auto['after']}s", f"{auto['hold']}s",
                      f"{auto['cooldown']}s") if auto else ("—",) * 4
            listening = "无法确认" if listeners is None else "是" if p in listened else "否"
            healthy = "正常" if all(d["healthy"] for d in (up, down)) else "异常"
            rows.append((p, "自动" if auto else "静态", current, normal, reduced, phase,
                         *tuning, listening, healthy))
    except (KeyError, TypeError, ValueError):
        api.run("portbw", "report")
        return
    if not rows:
        print("未找到此端口的限速策略。" if port is not None else "暂无限速策略。")
        return
    print("单位 Mbps（上传/下载）")
    render_table(("端口", "模式", "当前", "基础", "降速", "阶段", "阈值", "持续", "保护", "冷却", "监听", "内核"),
                 rows, right=(0, 2, 3, 4, 6, 7, 8, 9))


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
    domains = {}
    for node in nodes:
        host = node.get("domain")
        if host and host.upper() not in ("AUTO", "-"):
            domains.setdefault(host, []).append(node["port"])
    settings_path = Path("/etc/socks5-manager/settings.json")
    if api.installed("socks5") and settings_path.is_file():
        default = api.read(settings_path).get("host")
        if default and default.upper() not in ("AUTO", "-"):
            domains.setdefault(default, [])
    for name, ports in sorted(domains.items()):
        try:
            result = api.run("getent", "ahostsv4", name, capture=True, check=False, timeout=8)
            addresses = sorted({line.split()[0] for line in result.stdout.splitlines() if line.strip()})
        except (api.Failure, OSError, subprocess.SubprocessError):
            addresses = []
        scope = f"（端口 {', '.join(ports)}）" if ports else ""
        print(f"DNS {name}{scope}: " + ("、".join(addresses) or "解析失败或无法确认"))
    if api.installed("wg-vps"):
        for dev in ("wg-nat",):
            print(f"{dev} 防护和真实出口检查")
            code = api.run("wg_nat_healthcheck.sh", "--read-only", check=False, timeout=45).returncode
            print("已验证" if not code else "异常或无法确认，按检查输出定位")
    if api.installed("nat"):
        api.run("jieshu-wg", "status", "wg-exit", check=False)
