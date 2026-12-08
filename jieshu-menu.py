"""Chinese interactive frontend. All business mutations use the original component operations."""
import ipaddress
from pathlib import Path
import re
import subprocess


def choose(title, rows):
    print(f"\n—— {title} ——")
    for number, (label, _) in enumerate(rows, 1):
        print(f"  {number}. {label}")
    print("  0. 返回")
    while True:
        value = input("请选择: ").strip()
        if value in ("", "0"):
            return None
        if value.isascii() and value.isdecimal() and 1 <= int(value) <= len(rows):
            return rows[int(value) - 1][1]
        print("请选择列表里的编号。")


def field(prompt, default=""):
    return input(f"{prompt}{' [' + default + ']' if default else ''}: ").strip() or default


def integer(api, label, minimum=0, maximum=2**31 - 1, default="", optional=False):
    text = field(label, default)
    if not text and optional:
        return ""
    if not re.fullmatch(r"[0-9]{1,12}", text) or not minimum <= int(text) <= maximum:
        raise api.Failure(f"{label}需要 {minimum}～{maximum} 之间的整数。")
    return str(int(text))


def decimal(api, label, optional=False):
    value = field(label)
    if value or not optional:
        if not re.fullmatch(r"[0-9]{1,10}(?:\.[0-9]{1,6})?", value):
            raise api.Failure(f"{label}需要非负数字。")
    return value


def select_modules(api, current, extra):
    selected = set(current)
    while True:
        rows = [(f"{'●' if name in selected else '○'} {api.COMPONENTS[name][0]}", name)
                for name in extra]
        choice = choose("选择组件", [("完成选择", "done"), *rows])
        if choice is None:
            return None
        if choice == "done":
            return selected
        selected.symmetric_difference_update({choice})


def installation(app, api):
    role = choose("安装或补装", [("普通 VLESS", "vless"), ("VLESS + WG-NAT", "wg"),
                            ("WireGuard NAT 出口", "nat"), ("独立 SOCKS5", "socks"),
                            ("自选组件", "custom"), ("高级 WG-NAT 部署", "advanced")])
    if role is None:
        return
    presets = {
        "vless": (["vless"], ["vless-traffic", "vless-abuse", "portbw"]),
        "wg": (["wg-tools"], ["vless-traffic", "vless-abuse", "portbw"]),
        "advanced": (["wg-tools"], ["vless-traffic", "vless-abuse", "portbw"]),
        "nat": (["nat"], ["socks5", "socks5-traffic", "portbw"]),
        "socks": (["socks5"], ["socks5-traffic", "portbw"]),
        "custom": ([], ["vless", "wg-tools", "nat", "socks5", "vless-traffic",
                         "socks5-traffic", "vless-abuse", "portbw"]),
    }
    required, extras = presets[role]
    selected = select_modules(api, (), extras)
    if selected is None or not (selected or required):
        return
    options = {}
    if role == "advanced":
        if api.installed("wg-vps"):
            raise api.Failure("高级部署只用于首次接入。现有接口可从 WG-NAT 管理查看与维护。")
        options["wg_port"] = integer(api, "VPS WG 端口（默认 51820）", 1, 65535, optional=True)
        options["active"] = api.confirm("启用 VPS 主动连接？")
        if options["active"]:
            options["nat_listen"] = integer(api, "新 NAT 固定监听端口", 1, 65535, default="51820")
            endpoint = field("NAT 公网域名或 IPv4:UDP 端口（留空由 NAT 自动检测）")
            if endpoint:
                options["nat_endpoint"] = api.validate_endpoint(endpoint)
        else:
            endpoint = field("VPS WG 域名或 IPv4（留空沿用 VLESS 域名）")
            if endpoint:
                options["endpoint"] = api.host(endpoint)
    if role in ("nat", "socks", "custom") and api.confirm("指定网卡或 NAT 固定监听端口？"):
        iface = field("公网网卡（留空自动检测）")
        if iface and not re.fullmatch(r"[A-Za-z0-9_.-]{1,15}", iface):
            raise api.Failure("网卡名称无效。")
        options["wan"] = iface
        if "nat" in selected or role == "nat":
            options["listen"] = integer(api, "NAT 固定监听端口（留空由内核分配）",
                                        1, 65535, optional=True)
    print("选定：" + "、".join(api.COMPONENTS[name][0] for name in app.plan([*required, *selected])))
    app.start([*required, *selected], options=options)


def node_rows(api, which=None):
    rows = []
    if which in (None, "vless") and api.installed("vless"):
        meta = api.fields(api.MAIN)
        if meta.get("PORT"):
            item = {"kind": "vless", "port": str(api.port(meta["PORT"])), "id": "main", "main": True}
            rows.append((f"VLESS 主节点 · {item['port']}", item))
        for path in sorted(Path("/var/lib/vless-reality/temp").glob("*.env")):
            meta = api.fields(path)
            tag = path.stem
            if re.fullmatch(r"[A-Za-z0-9_.-]+", tag) and meta.get("PORT"):
                item = {"kind": "vless", "port": str(api.port(meta["PORT"])), "id": tag, "main": False}
                flavor = "WG-NAT" if meta.get("LANDING") == "nat" else "VLESS"
                rows.append((f"{flavor} · {meta.get('ID', tag)} · {item['port']}", item))
    if which in (None, "socks5") and api.installed("socks5"):
        for path in sorted(Path("/var/lib/socks5-manager/nodes").glob("*.json")):
            node = api.read(path)
            if node.get("port") and node.get("id") == path.stem:
                item = {"kind": "socks5", "port": str(api.port(node["port"])), "id": path.stem, "main": False}
                rows.append((f"SOCKS5 · {path.stem} · {item['port']}", item))
    return rows


def create_node(app, api):
    kinds = [("VLESS 临时节点", "vless", api.installed("vless")),
             ("VLESS WG-NAT 临时节点", "wg", api.installed("wg-tools")),
             ("SOCKS5 账号", "socks5", api.installed("socks5"))]
    path = api.STATE / "templates.json"
    templates = api.read(path)
    choices = [(label, ("new", kind)) for label, kind, present in kinds if present]
    allowed = {kind for _, kind, present in kinds if present}
    choices += [(f"模板 · {name}（{spec['kind']}）", ("load", name))
                for name, spec in sorted(templates.items()) if spec["kind"] in allowed]
    if templates:
        choices.append(("删除模板", ("delete", "")))
    selected = choose("创建节点", choices)
    if selected is None:
        return
    operation, value = selected
    if operation == "delete":
        name = choose("删除模板", [(name, name) for name in sorted(templates)])
        if name and api.confirm(f"删除模板 {name}？"):
            with api.deployment_lock():
                templates = api.read(path)
                templates.pop(name, None)
                api.save(path, templates)
        return
    if operation == "new":
        seconds = choose("有效期单位", [("分钟", 60), ("小时", 3600), ("天", 86400)])
        if seconds is None:
            return
        amount = integer(api, "有效期", 1)
        quota = decimal(api, "配额 GiB（留空表示不限制）", optional=True)
        limit = integer(api, "来源 IP 数量（0 表示不限制）", default="0")
        sticky = integer(api, "IP 占位秒数", 1, default="120") if limit != "0" else "120"
        spec = {"kind": value, "duration": str(int(amount) * seconds), "quota": quota,
                "ip_limit": limit, "sticky": sticky, "family": "4"}
        if value != "socks5" and api.fields(Path("/etc/default/vless-reality")).get("PUBLIC_IPV6_DOMAIN"):
            if api.confirm("使用 IPv6 入站？"):
                spec["family"] = "6"
    else:
        spec = templates[value]
    fixed = integer(api, "监听端口（留空自动分配）", 1, 65535, optional=True)
    env = {"D": spec["duration"], "IP_LIMIT": spec["ip_limit"], "IP_STICKY_SECONDS": spec["sticky"]}
    if spec["quota"]:
        env["PQ_GIB"] = spec["quota"]
    if spec["kind"] == "socks5":
        args = ["socks5", "add"]
        if fixed:
            args += ["--port", fixed]
        if api.confirm("指定 SOCKS5 公网地址和端口映射？"):
            args += ["--host", api.host(field("公网域名或 IPv4")),
                     "--public-port", integer(api, "公网映射端口", 1, 65535)]
        api.run(*args, env=env)
    else:
        env["IP_VERSION"] = spec["family"]
        if fixed:
            env.update(PORT_START=fixed, PORT_END=fixed)
        api.run("vless_mktemp_nat.sh" if spec["kind"] == "wg" else "vless_mktemp.sh", env=env)
    if operation == "new":
        name = field("保存为模板的名称（留空跳过）")
        if name:
            if len(name) > 48 or not name.isprintable():
                raise api.Failure("节点已创建。模板名称需为不超过 48 个可显示字符。")
            with api.deployment_lock():
                templates = api.read(path)
                if name not in templates or api.confirm(f"覆盖模板 {name}？"):
                    templates[name] = spec
                    api.save(path, templates)


POLICY = "/usr/local/lib/jieshu-portstate.py"


def owned_command(api, port, *args, env=None):
    owner = api.run(POLICY, "identity", port, capture=True)
    api.run(POLICY, "manage", port, owner, *args, env=env)


def firewall(app, api, selected_port=None):
    rows = [("查看端口封禁", "pause-list"), ("查看来源黑名单", "black-list"),
            ("查看来源白名单", "white-list"), ("封禁端口", "pause"), ("恢复端口", "unpause"),
            ("加入黑名单", "black-add"), ("移出黑名单", "black-del"), ("清空端口黑名单", "black-clear"),
            ("添加或替换端口白名单", "white-set"), ("解除端口白名单", "white-del")]
    operation = choose("防火墙限制", rows)
    if not operation:
        return
    if operation.endswith("-list"):
        app.script("jieshu-admin.sh", operation)
        return
    p = selected_port or integer(api, "本机监听端口（请核对，尤其是 SSH 端口）", 1, 65535)
    env = {"PORT": p, "P": p}
    if operation in ("black-add", "black-del"):
        addresses = field("IPv4 或规范 CIDR，多个用空格分隔").split()
        if not addresses:
            raise api.Failure("至少输入一个来源地址。")
        env["IPS"] = " ".join(str(ipaddress.IPv4Network(item)) for item in addresses)
    if operation == "white-set":
        proto = choose("协议范围", [("TCP", "tcp"), ("UDP", "udp"), ("TCP 和 UDP", "both")])
        if not proto:
            return
        v4 = field("允许的 IPv4 列表，空格分隔；留空拦截非回环 IPv4").split()
        v6 = field("允许的 IPv6 列表，空格分隔；留空拦截非回环 IPv6").split()
        if not (v4 or v6):
            raise api.Failure("至少输入一个放行地址。")
        env.update(PROTO=proto, IPS4=" ".join(str(ipaddress.IPv4Address(item)) for item in v4),
                   IPS6=" ".join(str(ipaddress.IPv6Address(item)) for item in v6))
    action_label = dict((action, label) for label, action in rows)[operation]
    if api.confirm(f"{action_label}，目标本机端口 {p}，继续？"):
        if selected_port and operation == "pause":
            owner = api.run(POLICY, "identity", p, capture=True)
            api.run(POLICY, "pause", p, owner)
        elif selected_port and operation in ("white-set", "black-add"):
            owned_command(api, p, "bash", app.source / "jieshu-admin.sh", operation, env=env)
        else:
            app.script("jieshu-admin.sh", operation, env=env)


def limiter(api, selected_port=None):
    action = choose("portbw", [("查看现有限速", "report"), ("查看最近日志", "logs"),
                               ("设置静态限速", "set"), ("添加自动限速", "auto"),
                               ("关闭自动限速", "off"), ("取消此端口限速", "del")])
    if not action:
        return
    if action == "report":
        api.run("portbw", "report")
        return
    if action == "logs":
        api.run("journalctl", "--no-pager", "-u", "portbw-tbf.service", "-n", "80")
        return
    p = selected_port or integer(api, "限制的本机端口", 1, 65535)
    if action in ("set", "auto"):
        if action == "set":
            args = ["portbw", "set", p, decimal(api, "上传 Mbps"), decimal(api, "下载 Mbps")]
        else:
            args = ["portbw", "auto", "set", p, "--up", "40", "--down", "40", "--trigger", "100",
                    "--after", "45s", "--auto-up", "18", "--auto-down", "18", "--hold", "120s", "--cooldown", "0s"]
        if selected_port:
            owned_command(api, p, *args)
        else:
            api.run(*args)
    elif api.confirm(f"调整端口 {p} 的限速？"):
        api.run(*(["portbw", "auto", "off", p] if action == "off" else ["portbw", "del", p]))


def manage_node(app, api):
    rows = node_rows(api)
    if not rows:
        print("当前没有可选节点。请先创建节点。")
        return
    node = choose("选择节点", rows)
    if not node:
        return
    p, name, socks = node["port"], node["id"], node["kind"] == "socks5"
    actions = [("查看详情", "show"), ("查看连接链接", "link"),
               ("设置总配额并清零", "quota"), ("取消配额", "quota-del"),
               ("查询 IP 限制或占位", "ips"), ("设置 IP 限制", "ip-set"),
               ("取消 IP 限制", "ip-del"), ("防火墙限制", "firewall")]
    if api.installed("socks5-traffic" if socks else "vless-traffic"):
        actions.append(("每日流量", "traffic"))
    if socks or api.installed("vless-abuse"):
        actions.append(("滥用 / 访问审计", "audit"))
    if api.installed("portbw"):
        actions.append(("端口限速", "limit"))
    if not node["main"]:
        actions.extend([("延长有效期", "renew"), ("仅清零已用流量", "quota-clear"),
                        ("修改本期剩余流量", "quota-remaining"), ("删除节点", "delete")])
        if not socks:
            actions.append(("重设总配额并保留周期", "quota-reset"))
    action = choose(f"管理 {name} · {p}", actions)
    if action == "show":
        api.run("socks5", "show", name) if socks else api.run(
            "vless_audit.sh", *(("--tag", name) if not node["main"] else ()))
    elif action == "link":
        if socks:
            api.run("socks5", "link", name)
        else:
            path = (Path("/root/vless_reality_vision_url.txt") if node["main"] else
                    Path("/var/lib/vless-reality/temp") / f"{name}.url")
            print(path.read_text(encoding="utf-8").strip())
    elif action == "ips":
        if socks:
            api.run("socks5", "ip-show", name)
        else:
            api.run("bash", "-c", 'source /usr/local/lib/vless-reality/iplimit-lib.sh; vr_il_active_ips "$1"',
                    "jieshu", p)
    elif action == "ip-set":
        limit = integer(api, "最大来源 IP 数量", 1)
        sticky = integer(api, "占位秒数", 1, default="120")
        api.run(*(["socks5", "ip-set", name, limit, sticky] if socks else ["ip_set.sh", p, limit, sticky]))
    elif action == "ip-del":
        if api.confirm(f"解除 {name} 的来源 IP 数量限制？"):
            api.run(*(["socks5", "ip-del", name] if socks else ["ip_del.sh", p]))
    elif action == "quota":
        amount = decimal(api, "配额 GiB")
        if api.confirm(f"设置 {name} 的配额为 {amount} GiB；原命令可能重置当前用量。继续？"):
            api.run(*(["socks5", "pq-set", name, amount, "--confirm-reset"] if socks else ["pq_add.sh", p, amount]))
    elif action == "quota-del":
        if api.confirm(f"解除 {name} 的配额并清除本期配额状态？"):
            api.run(*(["socks5", "pq-del", name] if socks else ["pq_del.sh", p]))
    elif action == "renew":
        unit = choose("续期时长单位", [("分钟", 60), ("小时", 3600), ("天", 86400)])
        if unit:
            seconds = str(int(integer(api, "延长时长", 1, 2147483647 // unit)) * unit)
            if api.confirm(f"从端口 {p} 的原到期时间延长 {seconds} 秒？运行中的目标节点可能短暂断开。"):
                args = ["socks5", "renew", name] if socks else ["vless_extend.sh", p]
                api.run(*args, seconds, "--confirm")
    elif action in ("quota-reset", "quota-remaining", "quota-clear"):
        value = "" if action == "quota-clear" else decimal(
            api, "重置后配额 GiB" if action == "quota-reset" else "本期剩余 GiB")
        if api.confirm(f"为端口 {p} 执行此次配额变更？原周期与每日真实流量记录保留。"):
            if socks:
                api.run("socks5", "pq-clear" if action == "quota-clear" else "pq-remaining", name,
                        *([value] if value else []), "--confirm-reset")
            else:
                env = {"PORT": p, "LEFT_GIB" if action == "quota-remaining" else "GIB": value}
                app.script("jieshu-admin.sh", "quota-reset" if action == "quota-clear" else action, env=env)
    elif action == "audit":
        days = integer(api, "查询天数", 1, 90, default="7")
        if socks:
            report = choose("访问审计", [("访问概览", "access"), ("完整域名排行", "access-domains"),
                                       ("错误码与明细", "access-errors")])
            if report:
                api.run("socks5", report, p, days)
        else:
            api.run("vless-abuse", env={"PORT": p, "DAYS": days})
    elif action == "traffic":
        api.run("socks5-traffic" if socks else "vless_traffic", "main" if node["main"] else p)
    elif action == "delete":
        if api.confirm(f"永久删除节点 {name}（端口 {p}）及其配额和 IP 限制？"):
            if socks:
                api.run("socks5", "del", name)
            else:
                api.run("vless_cleanup_one.sh", name, env={"FORCE": "1"})
    elif action == "firewall":
        firewall(app, api, p if not node['main'] else None)
    elif action == "limit":
        limiter(api, p if not node['main'] else None)


def wg_manage(app, api):
    interfaces = [(label, name) for label, name, active in
                  (("NAT 出口", "wg-exit", api.installed("nat")), ("VLESS VPS", "wg-nat", api.installed("wg-vps")))
                  if active]
    if not interfaces:
        return
    interface = interfaces[0][1] if len(interfaces) == 1 else choose("WG 接口", interfaces)
    if not interface:
        return
    actions = [("接口与 Peer 状态", "status"), ("手动自愈", "reconcile"), ("日志", "logs"),
               ("开启维护模式", "on"), ("关闭维护模式", "off"), ("查看本机公钥", "pub")]
    if interface == "wg-nat":
        actions.append(("握手、防泄漏与出网检查", "health"))
    else:
        actions.extend([("查看或控制 Peer 探测", "probe"), ("编辑已有 Peer", "edit"),
                        ("删除 Peer", "delete")])
    action = choose("WireGuard 管理", actions)
    if action in ("status", "reconcile"):
        api.run("jieshu-wg", action, interface)
    elif action == "logs":
        api.run("journalctl", "--no-pager", "-u", f"jieshu-wg-reconcile@{interface}.service", "-n", "80")
    elif action in ("on", "off"):
        if api.confirm(f"切换 {interface} 的维护模式为 {action}？"):
            api.run("jieshu-wg", "maintenance", interface, action)
    elif action == "pub":
        print((api.WGS / f"{interface}.pub").read_text(encoding="ascii").strip())
    elif action == "health":
        app.health()
    elif action in ("probe", "edit", "delete"):
        state = api.read(api.WGS / f"{interface}.jieshu/state.json")
        peers = state.get("peers", {})
        name = choose("选择 Peer", [(f"{name} · {peer['allowed']}", name) for name, peer in sorted(peers.items())])
        if not name:
            return
        if action == "probe":
            mode = choose("探测操作", [("查看状态", "status"), ("立即探测", "once"),
                                      ("开启定时探测", "enable"), ("关闭定时探测", "disable")])
            if mode and (mode not in ("enable", "disable") or api.confirm(f"修改 {name} 的探测设置？")):
                api.run("jieshu-wg", "probe", interface, mode, name)
        elif action == "delete":
            if api.confirm(f"删除 {name} 的 NAT 接入？该 VPS 的 WG-NAT 节点将失去出口。"):
                api.run("jieshu-wg", "delete", interface, name)
        else:
            peer = peers[name]
            endpoint = field("VPS 域名或 IPv4，主动连接填 -", peer["host"] or "-")
            endpoint = endpoint if endpoint == "-" else api.host(endpoint)
            udp = integer(api, "VPS UDP 端口", 1, 65535, default=str(peer["port"] or 51820))
            public_key = api.key(field("VPS 公钥（留空保留原值）", peer["key"]))
            if api.confirm(f"更新 {name}，保留已分配地址 {peer['allowed']}？"):
                api.run("jieshu-wg", "add", interface, name, public_key, f"--endpoint={endpoint}", f"--port={udp}")


def menu(app, api):
    while True:
        try:
            options = [("安装或补装组件", "install"), ("状态与安装结果", "status"), ("安全更新", "update")]
            if app.pending.exists():
                options.extend([("续办或重新显示 WG 命令", "resume"), ("取消未完成计划", "cancel")])
            if api.installed("vless") or api.installed("socks5"):
                options.extend([("创建节点与模板", "create"), ("选择节点管理", "manage"),
                                ("节点总览与审计", "overview")])
            if api.installed("vless") or api.installed("socks5") or api.installed("nat"):
                options.append(("黑白名单与端口封禁", "firewall"))
            if api.installed("vless-traffic") or api.installed("socks5-traffic"):
                options.append(("查看今日流量", "traffic"))
            if api.installed("portbw"):
                options.append(("portbw 限速", "limit"))
            if api.installed("wg-vps") or api.installed("nat"):
                options.append(("WireGuard 管理", "wg"))
            action = choose("jieshu 中文管理", options)
            if action is None:
                return
            if action == "install":
                installation(app, api)
            elif action == "status":
                app.status()
            elif action == "update":
                app.script("jieshu.sh", "update-plan")
            elif action == "resume":
                api.run(api.BIN / "jieshu", "resume")
            elif action == "cancel":
                with api.deployment_lock():
                    if api.confirm("取消计划？已安装的组件和已登记的 Peer 会保留。"):
                        app.pending.unlink(missing_ok=True)
            elif action == "create":
                create_node(app, api)
            elif action == "manage":
                manage_node(app, api)
            elif action == "overview":
                if api.installed("vless"):
                    api.run("vless_audit.sh")
                if api.installed("socks5"):
                    api.run("socks5", "list")
            elif action == "traffic":
                if api.installed("vless-traffic"):
                    api.run("vless_traffic")
                if api.installed("socks5-traffic"):
                    api.run("socks5-traffic")
            elif action == "firewall":
                firewall(app, api)
            elif action == "limit":
                limiter(api)
            elif action == "wg":
                wg_manage(app, api)
        except (api.Failure, ValueError, OSError, subprocess.SubprocessError) as error:
            print(f"未完成：{error}")
