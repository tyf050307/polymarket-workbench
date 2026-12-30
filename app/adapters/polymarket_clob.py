"""CLOB 交易适配器：封装官方 py-clob-client-v2。

- 只有本模块可以调用 SDK 的下单/签名传输方法（架构测试约束）。
- 默认不可用：缺少私钥或 A-09 未验证时调用方不得进入本模块。
- 不实现任何提现/转账。
"""
from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal
from typing import Any

from app.config import Settings
from app.errors import ExchangeError
from app.money import D, money_str


@dataclass
class SignedOrderDTO:
    raw: Any
    metadata: str | None
    token_id: str
    side: str
    price: str
    size: str
    position_id: str | None = None
    version: int = 2


class PolymarketClobAdapter:
    """包装 py-clob-client-v2。导入 SDK 延迟到构造时，未配置凭据时不可构造。"""

    def __init__(self, settings: Settings) -> None:
        self.settings = settings
        key = settings.resolved_private_key
        if not key:
            raise ExchangeError("POLY_PRIVATE_KEY / POLY_PRIVATE_KEY_FILE 未配置")
        if not settings.poly_funder_address:
            raise ExchangeError("POLY_FUNDER_ADDRESS 未配置")
        if settings.poly_signature_type is None:
            raise ExchangeError("POLY_SIGNATURE_TYPE 未配置（Phase 0 确认）")
        from py_clob_client_v2.client import ClobClient

        self._client = ClobClient(
            host=settings.polymarket_clob_url,
            chain_id=137,
            key=key,
            signature_type=int(settings.poly_signature_type),
            funder=settings.poly_funder_address,
        )
        self._creds_loaded = False

    # ---------- 认证 ----------
    def derive_api_key(self) -> Any:
        return self._client.derive_api_key()

    def set_api_creds(self, creds: Any) -> None:
        self._client.set_api_creds(creds)

    def _ensure_api_creds(self) -> None:
        if not self._creds_loaded:
            creds = self._client.derive_api_key()
            self._client.set_api_creds(creds)
            self._creds_loaded = True

    def compute_order_hash(self, signed_raw: Any, *, neg_risk: bool, version: int | None = None) -> str:
        """在提交前本地计算 EIP-712 订单哈希（用于 A-09 唯一识别与超时后对账查询）。"""
        from py_clob_client_v2.config import get_contract_config
        from py_clob_client_v2.order_utils.exchange_order_builder_v2 import ExchangeOrderBuilderV2
        from py_clob_client_v2.order_utils.model.order_data_v2 import OrderV2

        signer = self._client.signer
        chain_id = signer.get_chain_id()
        cfg = get_contract_config(chain_id)
        ver = version if version is not None else int(self._client._ClobClient__resolve_version())  # type: ignore[attr-defined]
        if ver == 3:
            exchange = cfg.exchange_v3
        else:
            exchange = cfg.neg_risk_exchange_v2 if neg_risk else cfg.exchange_v2
        builder = ExchangeOrderBuilderV2(exchange, chain_id, signer, domain_version=str(ver))
        o = OrderV2(
            salt=signed_raw.salt, maker=signed_raw.maker, signer=signed_raw.signer,
            tokenId=signed_raw.tokenId, makerAmount=signed_raw.makerAmount,
            takerAmount=signed_raw.takerAmount, side=signed_raw.side,
            signatureType=signed_raw.signatureType, timestamp=signed_raw.timestamp,
            metadata=signed_raw.metadata, builder=signed_raw.builder,
            expiration=signed_raw.expiration,
        )
        typed = builder.build_order_typed_data(o)
        return builder.build_order_hash(typed)

    # ---------- 订单签名/提交 ----------
    def create_signed_order(self, *, token_id: str, side: str, price: Decimal | str,
                            size: Decimal | str, tick_size: str, neg_risk: bool,
                            metadata: str | None = None,
                            expiration: int = 0,
                            position_id: str | None = None) -> SignedOrderDTO:
        """签名订单。Protocol V2 市场（Gamma version=v2）传 position_id → SDK 路由到
        Exchange V3（EIP-712 域版本 3）；旧市场传 token_id → Exchange V2。"""
        from py_clob_client_v2.clob_types import OrderArgsV2, PartialCreateOrderOptions

        kwargs: dict[str, Any] = dict(
            price=float(D(price)),
            size=float(D(size)),
            side=side,
            expiration=expiration,
        )
        if position_id:
            kwargs["position_id"] = position_id
        else:
            kwargs["token_id"] = token_id
        if metadata:
            kwargs["metadata"] = metadata
        args = OrderArgsV2(**kwargs)
        options = PartialCreateOrderOptions(tick_size=tick_size, neg_risk=neg_risk)
        signed = self._client.create_order(args, options)
        if position_id:
            version = 3
        else:
            try:
                version = int(self._client._ClobClient__resolve_version())  # type: ignore[attr-defined]
            except Exception:  # noqa: BLE001
                version = 2
        return SignedOrderDTO(
            raw=signed, metadata=metadata, token_id=token_id, side=side,
            price=money_str(D(price)), size=money_str(D(size)),
            position_id=position_id, version=version,
        )

    def post_signed_order(self, signed: SignedOrderDTO, order_type: str = "GTC", post_only: bool = False) -> Any:
        from py_clob_client_v2.clob_types import OrderType
        from py_clob_client_v2.exceptions import PolyApiException

        self._ensure_api_creds()
        ot = getattr(OrderType, str(order_type).upper(), None)
        if ot is None:
            raise ValueError(f"unsupported order_type: {order_type}")
        try:
            if not post_only and ot in (OrderType.FOK, OrderType.FAK):
                return self._client.post_order(signed.raw, order_type=ot, post_only=False)
            return self._client.post_order(signed.raw, order_type=ot, post_only=post_only)
        except PolyApiException as exc:
            # 交易所明确 4xx 拒绝（如签名/参数/余额校验失败）：订单没有进入撮合，可安全标 REJECTED；
            # 超时/传输异常（status_code=None）与 5xx/408/429 仍抛出 → 调用方保持 UNKNOWN 防重复下单。
            status = getattr(exc, "status_code", None)
            if isinstance(status, int) and 400 <= status < 500 and status not in (408, 429):
                return {"success": False, "errorMsg": str(getattr(exc, "error_msg", exc))[:500],
                        "http_status": status}
            raise

    def request_cancel(self, order_id: str) -> Any:
        from py_clob_client_v2.clob_types import OrderPayload

        self._ensure_api_creds()
        return self._client.cancel_order(OrderPayload(orderID=order_id))

    def get_order(self, order_id: str) -> Any:
        self._ensure_api_creds()
        return self._client.get_order(order_id)

    def get_open_orders(self) -> list[Any]:
        self._ensure_api_creds()
        return self._client.get_open_orders()

    def get_trades(self, **params: Any) -> list[Any]:
        from py_clob_client_v2.clob_types import TradeParams

        self._ensure_api_creds()
        # 2026-12-22：CLOB /data/trades 不带 maker_address 时服务端返回 500，
        # SDK 默认不传；显式带上 funder 地址（该地址即认证账户的真实交易主体）。
        params.setdefault("maker_address", self.settings.poly_funder_address)
        return self._client.get_trades(TradeParams(**params))

    def get_balance_allowance_collateral(self) -> dict[str, Any]:
        from py_clob_client_v2.clob_types import AssetType, BalanceAllowanceParams

        self._ensure_api_creds()
        params = BalanceAllowanceParams(asset_type=AssetType.COLLATERAL)
        if self.settings.poly_signature_type is not None:
            params.signature_type = int(self.settings.poly_signature_type)
        return self._client.get_balance_allowance(params)

    def update_balance_allowance(self, *, collateral: bool = True, token_id: str | None = None) -> Any:
        from py_clob_client_v2.clob_types import AssetType, BalanceAllowanceParams

        if collateral:
            params = BalanceAllowanceParams(asset_type=AssetType.COLLATERAL)
        else:
            params = BalanceAllowanceParams(asset_type=AssetType.CONDITIONAL, token_id=token_id)
        return self._client.update_balance_allowance(params)

    def get_tick_size(self, token_id: str) -> str:
        return str(self._client.get_tick_size(token_id))

    def get_neg_risk(self, token_id: str) -> bool:
        return bool(self._client.get_neg_risk(token_id))

    def get_fee_rate_bps(self, token_id: str) -> int:
        return int(self._client.get_fee_rate_bps(token_id))
