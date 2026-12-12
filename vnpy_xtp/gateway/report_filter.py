"""在 XTP 网关按下单客户端分配共享账户的委托和成交回报。

连接前由 ``parse_report_filter`` 校验进程配置。两类回调共用 ``check_report_source``：
A 排除 B，B 只接收自己，SmartX 等其他来源继续由 A 处理。未配置时保留单实例行为。
"""

from typing import Callable, Optional, Tuple


def parse_report_filter(exclude: Optional[str], only_own: Optional[str],
                        own_id: int) -> Tuple[Optional[int], bool]:
    """校验两个互斥的进程开关，不改变网关状态。

    :param exclude: A 的 LPC_XTP_EXCLUDE_CLIENT_ID，指定 B 的登录客户号
    :param only_own: B 的 LPC_XTP_OWN_REPORTS_ONLY，1 表示仅收本机，空或 0 表示关闭
    :param own_id: 当前交易接口登录用的客户号，不是策略进程编号
    :return: (匹配客户号, 是否只收匹配项)；客户号为 None 表示不查来源
    :raises ValueError: 开关非法、两种规则冲突、客户号越界或排除自己
    """
    value = (exclude or "").strip()
    flag = (only_own or "").strip()
    if flag not in ("", "0", "1"):
        raise ValueError("LPC_XTP_OWN_REPORTS_ONLY 只接受 0 或 1")
    if flag == "1":
        if value:
            raise ValueError("仅收本机回报时不能同时设置 LPC_XTP_EXCLUDE_CLIENT_ID")
        if not 1 <= own_id <= 99:
            raise ValueError("仅收本机回报需要 1～99 的 XTP 登录客户号")
        return own_id, True
    if not value:
        return None, False
    excluded_id = int(value) if value.isascii() and value.isdecimal() else 0
    if not 1 <= excluded_id <= 99:
        raise ValueError("LPC_XTP_EXCLUDE_CLIENT_ID 必须是 1～99 的 XTP 客户号")
    if excluded_id == own_id:
        raise ValueError("LPC_XTP_EXCLUDE_CLIENT_ID 不能与本机 XTP 登录客户号相同")
    return excluded_id, False


def check_report_source(data: dict, rule: Tuple[Optional[int], bool],
                        lookup: Optional[Callable[[int], int]]) -> Tuple[bool, str]:
    """按原始柜台订单号判定公共流回报归属，包括启动时重传的回报。

    :param data: 委托或成交回报；order_client_id 是报单自定义字段，不代表登录客户号
    :param rule: 连接时确定的 (匹配客户号, 是否只收匹配项)
    :param lookup: SDK 的 getClientIDByXTPID，启用过滤时由网关提供
    :return: (是否忽略, 告警内容)。无法确定来源时 A 保留处理、B 跳过，
        两端均告警。不可根据接收会话、标的或报单自定义字段猜测归属。
    """
    client_id, only_own = rule
    if client_id is None:
        return False, ""
    order_id = data.get("order_xtp_id")
    if not order_id:
        return only_own, "缺少有效的 order_xtp_id"
    if lookup is None:
        return only_own, "订单 %s 缺少 SDK 客户号查询接口" % order_id
    try:
        owner = lookup(order_id)
    except Exception as exc:
        return only_own, "订单 %s 查询下单客户号失败：%s" % (order_id, exc)
    if not owner:
        return only_own, "订单 %s 未能识别下单客户号" % order_id
    if only_own:
        return owner != client_id, ""
    return owner == client_id, ""
