# portbw TBF 版

在 Linux 上对本机服务端口做静态或自动限速。一个方向共享一个队列，同端口的 TCP、UDP、IPv4、IPv6 流量合计受限。下载匹配本机源端口，上传匹配本机目的端口。管理器在指定网卡上做流量分类，每个受限方向的 TBF 队列放在自己的 IFB 上。主网卡的根队列、TCP 拥塞控制和其他项目模块由现有系统管理。

## 新机安装

需要 systemd、支持 IFB 和 TBF 的 Linux 内核，以及 Python 3 和 iproute2。Debian 上可执行以下命令。

```bash
sudo apt-get install python3 iproute2
sudo bash portbw-install.sh --iface eth0
sudo portbw audit
```

把 `eth0` 换成连接客户端的网卡。只有一个默认出口时，可以省略 `--iface`。确保该网卡已能看到本机服务端口，单独在 WireGuard 上转发的其他业务流量不属于本机端口策略。普通 TCP/UDP 流量应采用路径 MTU 可承载的包长，无法提取端口的非首分片不会命中端口分类。

## 静态限速

```bash
sudo portbw set 40005 40 40
sudo portbw down 40005 20
sudo portbw up 40005 0
sudo portbw show 40005
sudo portbw del 40005
```

速度单位是 Mbps，`0` 表示取消该方向限速。手动设置速度会结束该端口的自动模式。

## 自动限速

```bash
sudo portbw auto set 40005 --up 40 --down 40 --trigger 100 --after 30s \
  --auto-up 18 --auto-down 18 --hold 120s --cooldown 0s
sudo portbw auto status 40005
sudo portbw report
sudo journalctl -u portbw-tbf.service
```

上传和下载分别计时。100% 模式按 `--after` 指定时长计算平均速率。满窗均速至少达到基础速度的 95%，且窗口中至少 80% 的时间能看到限速器在延后发包，才会降档。短时跌速会计入均速，停流或连续约 3 秒没有足够的限速压力会重开窗口。较低阈值仍按每次采样累计达标时间。降档后若仍有负载，保护时间会滚动续期。

`portbw auto off PORT` 恢复该端口的基础限速。策略保存在 `/var/lib/portbw-tbf/policies.json`，开机由服务重新应用，自动计时从基础档开始。用 `portbw audit` 核对内核状态，必要时用 `portbw repair` 重新应用已保存的策略。

TBF 的默认排队时间参数为 160 ms，用于吸收进入物理网卡 `fq` 之前的发送突发。自动降档时速率立即改变，队列容量短暂保留，上限为低速档约 400 ms 的排队参数。至少 4 秒后，积压降到新上限时恢复 160 ms，最迟在约 9 秒后恢复。满载时，队列内的包可能要等更久。减少本机丢包也可减少配额虚耗，项目的配额扣除顺序仍由配额模块决定。

如果所选网卡上已有同方向、优先级较高的 `tc` 规则，且它可能阻止受限端口进入整形队列，`portbw` 会拒绝启用或在审计中报告冲突。明确不包含该端口的端口范围，以及只执行无条件 `continue` 的软件规则，可以与限速规则共存。`portbw` 只管理自己创建的过滤规则和 IFB。
