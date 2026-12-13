"""离线验证 A/B 公共流隔离：运行真实的交易连接配置及回调，替换原生 SDK 和事件出口。

从仓库根目录运行 ``python -m unittest discover -s tests``。不导入生产交易框架，
不连接柜台、数据库或实盘 RPC；客户号及回报只用于本进程内测试。
"""

import importlib.util
import os
import sys
import tempfile
import unittest
from datetime import timezone
from pathlib import Path
from types import ModuleType, SimpleNamespace
from unittest.mock import Mock, patch


def _load_gateway():
    """用最小依赖替身加载网关及同目录过滤模块，退出后恢复模块表。

    导入包入口会加载本机不一定具备的 Linux 扩展，因此只加载 Python 网关文件。
    保留真实枚举映射、订单缓存、回调顺序和登录前校验。
    """
    folder = Path(__file__).resolve().parents[1] / "vnpy_xtp" / "gateway"
    package = ModuleType("vnpy_xtp.gateway")
    package.__path__ = [str(folder)]
    # 原生 OrderData 构造后由回调补时间，替身也从未赋值状态开始。
    objects = Mock(OrderData=lambda **kw: SimpleNamespace(datetime=None, **kw), TradeData=SimpleNamespace)
    deps = {
        "vnpy_xtp": ModuleType("vnpy_xtp"),
        "vnpy_xtp.gateway": package,
        "vnpy_xtp.api": SimpleNamespace(MdApi=object, TdApi=object, XTP_EXCHANGE_UNKNOWN=0),
        "vnpy.trader.database": Mock(),
        "vnpy.event": Mock(),
        "vnpy.trader.event": Mock(),
        "vnpy.trader.constant": Mock(),
        "vnpy.trader.gateway": SimpleNamespace(BaseGateway=object),
        "vnpy.trader.object": objects,
        "lpc_common.trader.position_data": Mock(),
        "vnpy.trader.utility": Mock(ZoneInfo=lambda name: timezone.utc),
    }
    spec = importlib.util.spec_from_file_location("vnpy_xtp.gateway.xtp_gateway", folder / "xtp_gateway.py")
    with patch.dict(sys.modules, deps):
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
    return module


class ReportFilterTest(unittest.TestCase):
    """模拟 A=11、B=22 的共享账户；每个用例使用全新的订单缓存和事件记录。"""

    @classmethod
    def setUpClass(cls):
        """只加载一次网关代码，测试间不共享交易实例。"""
        cls.module = _load_gateway()

    def setUp(self):
        """构造不联网的交易接口和一笔委托，刻意让自定义报单号与 B 的客户号相同。"""
        self.gateway = Mock(gateway_name="XTP")
        self.api = self.module.XtpTdApi(self.gateway)
        self.api.createTraderApi = Mock()
        self.api.setSoftwareKey = Mock()
        self.api.subscribePublicTopic = Mock()
        self.api.login_server = Mock()
        self.api.query_account = Mock()
        self.api.query_credit_asset = Mock()
        self.api.getClientIDByXTPID = Mock(return_value=11)
        self.data = {
            "order_xtp_id": 987654321012345678, "order_client_id": 22, "ticker": "600000",
            "side": 1, "market": 2, "quantity": 100, "qty_traded": 0, "price": 12.5,
            "order_status": 4, "price_type": 1, "insert_time": 20261211101010000,
            "trade_time": 20261211101011000, "exec_id": "trade1",
        }

    def _connect(self, excluded="22", only_own="", client_id=11):
        """每次用独立进程配置模拟登录，不依赖开发机的环境变量。"""
        with patch.dict(os.environ, {"LPC_XTP_EXCLUDE_CLIENT_ID": excluded,
                                     "LPC_XTP_OWN_REPORTS_ONLY": only_own}):
            self.api.connect("", "", client_id, "", 0, "", 0, "")

    def test_default_keeps_legacy_sdk(self):
        """未配置时旧扩展即使没有归属查询方法，也应正常接收订单与成交。"""
        del self.api.getClientIDByXTPID
        self._connect("")
        self.api.onOrderEvent(self.data, {"error_id": 0}, 1)
        self.api.onTradeEvent(self.data, 1)
        self.gateway.on_trade.assert_called_once()
        self.api.query_account.assert_called_once()

    def test_runtime_directory_does_not_use_formal_folder(self):
        """B 的柜台目录独立创建，回报仍然只按 B 的登录号筛选。"""
        with tempfile.TemporaryDirectory() as root:
            directory = os.path.join(root, "xtp_gray")
            with patch.dict(os.environ, {"LPC_XTP_RUNTIME_DIR": directory}):
                self._connect("", "1", 22)
            self.assertTrue(os.path.isdir(directory))
            self.assertEqual(self.api.runtime_dir, directory)
            self.assertEqual(self.api.report_filter, (22, True))
            self.api.createTraderApi.assert_called_once_with(22, directory.encode("GBK"), 0)

    def test_unconfigured_gateway_never_queries_source(self):
        """未设置变量时不调用 SDK 查询，即使收到演示中的 B 订单也照常处理。"""
        with patch.dict(os.environ):
            os.environ.pop("LPC_XTP_EXCLUDE_CLIENT_ID", None)
            os.environ.pop("LPC_XTP_OWN_REPORTS_ONLY", None)
            self.api.connect("", "", 11, "", 0, "", 0, "")
        self.api.getClientIDByXTPID.return_value = 22
        self.api.onOrderEvent(self.data, {"error_id": 0}, 1)
        self.api.getClientIDByXTPID.assert_not_called()
        self.gateway.on_order.assert_called_once()

    def test_invalid_configuration_stops_before_login(self):
        """非法客户号、排除自己或 SDK 缺少查询能力时，不能启动交易连接。"""
        for invalid in ("11", "0", "-1", "100", "22.0", "22,33", "abc"):
            with self.subTest(value=invalid), self.assertRaises(ValueError):
                self._connect(invalid)
        for config in (("22", "1", 11), ("", "yes", 22), ("", "1", 0)):
            with self.subTest(config=config), self.assertRaises(ValueError):
                self._connect(*config)
        del self.api.getClientIDByXTPID
        with self.assertRaises(RuntimeError):
            self._connect()
        with self.assertRaises(RuntimeError):
            self._connect("", "1", 22)
        self.api.createTraderApi.assert_not_called()
        self.api.login_server.assert_not_called()

    def test_exclude_b_before_any_side_effect(self):
        """B 的正常委托、撤单、拒单及成交重传均不进缓存，也不产生事件或资产查询。"""
        self._connect(" 22 ")
        self.api.getClientIDByXTPID.return_value = 22
        for status in (4, 5, 6):
            data = dict(self.data, order_status=status, order_client_id=11)
            self.api.onOrderEvent(data, {"error_id": int(status == 6)}, 11)
        self.api.onTradeEvent(self.data, 11)
        self.api.getClientIDByXTPID.assert_called_with(self.data["order_xtp_id"])
        self.assertEqual(self.api.orders, {})
        self.assertEqual(self.gateway.mock_calls, [])
        self.api.query_account.assert_not_called()
        self.api.query_credit_asset.assert_not_called()

    def test_own_and_manual_reports(self):
        """来源以 SDK 为准，不能按接收会话、自定义报单字段或股票代码判断。"""
        self._connect()
        for owner in (11, 33):
            self.api.getClientIDByXTPID.return_value = owner
            data = dict(self.data, order_xtp_id=1000 + owner)
            self.api.onOrderEvent(data, {"error_id": 0}, 22)
            self.api.onTradeEvent(dict(data, quantity=30), 22)
            order = self.api.orders[str(data["order_xtp_id"])]
            self.assertEqual(order.traded, 30)
            self.assertEqual(order.status, self.module.Status.PARTTRADED)
        self.assertEqual(self.gateway.on_order.call_count, 4)
        self.assertEqual(self.gateway.on_trade.call_count, 2)
        self.assertEqual(self.api.query_credit_asset.call_count, 2)

    def test_b_skips_formal_and_smartx_reports(self):
        """同一会话收到 A、SmartX、B 的回报时，B 只缓存和推送自己发起的订单。"""
        self._connect("", "1", 22)
        for owner in (11, 33, 22):
            self.api.getClientIDByXTPID.return_value = owner
            data = dict(self.data, order_xtp_id=1000 + owner, order_client_id=0)
            self.api.onOrderEvent(data, {"error_id": 0}, 22)
            self.api.onTradeEvent(data, 22)
        self.assertEqual(list(self.api.orders), ["1022"])
        self.assertEqual(self.gateway.on_order.call_count, 2)
        self.gateway.on_trade.assert_called_once()
        self.assertEqual(self.gateway.on_trade.call_args[0][0].orderid, "1022")
        self.api.query_account.assert_called_once()
        self.api.query_credit_asset.assert_called_once()

    def test_b_skips_unknown_source(self):
        """B 不接管归属不明的回报，避免和 A 一起处理人工订单。"""
        self._connect("", "1", 22)
        self.api.getClientIDByXTPID.side_effect = [RuntimeError("SDK"), 0]
        with self.assertLogs("error", level="ERROR") as logs:
            self.api.onOrderEvent(self.data, {"error_id": 0}, 1)
            self.api.onTradeEvent(self.data, 1)
            self.api.onOrderEvent({"order_xtp_id": 0}, {"error_id": 1}, 1)
        self.assertEqual(len(logs.output), 3)
        self.assertEqual(self.api.orders, {})
        self.assertEqual(self.gateway.mock_calls, [])
        self.api.query_account.assert_not_called()
        self.api.query_credit_asset.assert_not_called()

    def test_source_query_failure_preserves_reports_and_warns(self):
        """SDK 查询异常或无有效客户号时不能静默丢单，必须保留回报并记录告警。"""
        self._connect()
        self.api.getClientIDByXTPID.side_effect = [RuntimeError("SDK"), 0]
        with self.assertLogs("error", level="ERROR") as logs:
            self.api.onOrderEvent(self.data, {"error_id": 0}, 1)
            self.api.onTradeEvent(self.data, 1)
        self.assertEqual(len(logs.output), 2)
        self.gateway.on_trade.assert_called_once()
        self.api.query_account.assert_called_once()

    def test_trade_before_order(self):
        """成交先到且没有本地订单时，人工成交仍转发，B 成交直接丢弃。"""
        self._connect()
        self.api.getClientIDByXTPID.side_effect = [22, 33]
        self.api.onTradeEvent(self.data, 1)
        self.api.onTradeEvent(dict(self.data, order_xtp_id=123), 1)
        self.gateway.on_trade.assert_called_once()
        self.assertEqual(self.gateway.on_trade.call_args[0][0].orderid, "123")
        self.api.query_account.assert_not_called()
