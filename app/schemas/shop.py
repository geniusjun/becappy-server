"""상점·꾸미기 API 계약. 장착은 4슬롯 전체 교체(null=선택 슬롯 해제)."""
from __future__ import annotations

from typing import Annotated, Literal

from pydantic import (
    AnyHttpUrl,
    BaseModel,
    ConfigDict,
    Field,
    StringConstraints,
    model_validator,
    model_serializer,
)


PublicID = Annotated[str, StringConstraints(min_length=1, strip_whitespace=True)]
# 요청으로 받는 public_id. 길이 상한을 둔다.
RequestPublicID = Annotated[str, StringConstraints(min_length=1, max_length=128, strip_whitespace=True)]


class Frame(BaseModel):
    model_config = ConfigDict(extra="forbid")

    x: float
    y: float
    width: float
    height: float


class Canvas(BaseModel):
    model_config = ConfigDict(extra="forbid")

    width: Literal[393]
    height: Literal[852]


class ThemeSceneLayer(BaseModel):
    model_config = ConfigDict(extra="forbid")

    id: PublicID
    frame: Frame
    z_index: int
    day_url: AnyHttpUrl
    night_url: AnyHttpUrl | None = None


class ThemeScene(BaseModel):
    model_config = ConfigDict(extra="forbid")

    canvas: Canvas
    # 방 안 캐릭터는 테마가 정한다 — character_frame(어디에) + character_url(무엇을).
    character_frame: Frame
    character_url: AnyHttpUrl
    layers: list[ThemeSceneLayer] = Field(min_length=1)

    @model_validator(mode="after")
    def unique_layer_ids(self) -> "ThemeScene":
        ids = [layer.id for layer in self.layers]
        if len(ids) != len(set(ids)):
            raise ValueError("테마 안의 레이어 id는 고유해야 합니다.")
        return self


class ProductAssets(BaseModel):
    model_config = ConfigDict(extra="forbid")

    thumbnail_url: AnyHttpUrl
    detail_url: AnyHttpUrl
    scene: ThemeScene | None = None
    # 착용 아이템은 upright 포즈에만 입힌다. 방 안 포즈는 테마마다 달라서
    # 상품당 하나뿐인 레이어 URL로는 표현할 수 없다.
    upright_layer_url: AnyHttpUrl | None = None


class ShopProduct(BaseModel):
    model_config = ConfigDict(extra="forbid")

    id: PublicID
    name: str = Field(min_length=1)
    slot: Literal["theme", "head", "neck", "body"]
    # NULL=비매품. 0원은 원장 CHECK(amount<>0)와 충돌하므로 계약에서 금지.
    price_hay: int | None = Field(ge=1)
    owned: bool
    equipped: bool
    asset_version: int = Field(ge=1)
    assets: ProductAssets

    @model_validator(mode="after")
    def validate_assets_for_slot(self) -> "ShopProduct":
        assets = self.assets
        if self.slot == "theme":
            if assets.scene is None:
                raise ValueError("테마 상품에는 scene이 필요합니다.")
            if assets.upright_layer_url is not None:
                raise ValueError("테마 상품에는 착용 레이어 URL을 보낼 수 없습니다.")
        else:
            if assets.scene is not None:
                raise ValueError("착용 상품에는 scene을 보낼 수 없습니다.")
            if assets.upright_layer_url is None:
                raise ValueError("착용 상품에는 upright 레이어 URL이 필요합니다.")
        return self


class ProductsResponse(BaseModel):
    model_config = ConfigDict(extra="forbid")

    themes: list[ShopProduct]
    items: list[ShopProduct]


class InventoryResponse(BaseModel):
    model_config = ConfigDict(extra="forbid")

    data: list[ShopProduct]


class EquipmentResponse(BaseModel):
    model_config = ConfigDict(extra="forbid")

    theme_id: PublicID
    head_id: PublicID | None
    neck_id: PublicID | None
    body_id: PublicID | None


class PurchaseResponse(BaseModel):
    model_config = ConfigDict(extra="forbid")

    product_id: PublicID
    order_id: str
    price_hay: int = Field(ge=1)
    balance_after: int = Field(ge=0)


class PurchaseRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    product_id: RequestPublicID


class EquipmentPutRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    # 4슬롯 모두 필수(전체 교체). 테마는 해제할 수 없다.
    theme_id: RequestPublicID
    head_id: RequestPublicID | None
    neck_id: RequestPublicID | None
    body_id: RequestPublicID | None


# ── v2: head 슬롯을 hat/glasses로 분리, 착용 아이템은 새 자세(rightside) 레이어를 쓴다.
#    구버전 클라이언트는 위 레거시 모델을, 신버전은 아래 v2 모델을 계약으로 삼는다.
class TimerAssetsV2(BaseModel):
    model_config = ConfigDict(extra="forbid")

    body_layer_url: AnyHttpUrl
    hand_lowered_url: AnyHttpUrl
    hand_raised_url: AnyHttpUrl


class ProductAssetsV2(BaseModel):
    model_config = ConfigDict(extra="forbid")

    thumbnail_url: AnyHttpUrl
    detail_url: AnyHttpUrl | None = None  # 테마 전용. 신버전 아이템은 detail을 쓰지 않는다.
    scene: ThemeScene | None = None
    upright_layer_url: AnyHttpUrl | None = None
    timer: TimerAssetsV2 | None = None

    @model_serializer(mode="wrap")
    def serialize_assets(self, handler):
        data = handler(self)
        if self.timer is None:
            data.pop("timer", None)
        return data


class ShopProductV2(BaseModel):
    model_config = ConfigDict(extra="forbid")

    id: PublicID
    name: str = Field(min_length=1)
    slot: Literal["theme", "hat", "glasses", "neck", "body"]
    price_hay: int | None = Field(ge=1)
    owned: bool
    equipped: bool
    subscriber_only: bool
    asset_version: int = Field(ge=1)
    assets: ProductAssetsV2

    @model_validator(mode="after")
    def validate_assets_for_slot(self) -> "ShopProductV2":
        assets = self.assets
        if self.slot == "theme":
            if assets.scene is None:
                raise ValueError("테마 상품에는 scene이 필요합니다.")
            if assets.detail_url is None:
                raise ValueError("테마 상품에는 detail_url이 필요합니다.")
            if assets.upright_layer_url is not None:
                raise ValueError("테마 상품에는 착용 레이어 URL을 보낼 수 없습니다.")
        else:
            if assets.scene is not None:
                raise ValueError("착용 상품에는 scene을 보낼 수 없습니다.")
            if assets.detail_url is not None:
                raise ValueError("착용 상품에는 detail_url을 보낼 수 없습니다.")
            if assets.upright_layer_url is None:
                raise ValueError("착용 상품에는 upright 레이어 URL이 필요합니다.")
        return self


class ProductsResponseV2(BaseModel):
    model_config = ConfigDict(extra="forbid")

    themes: list[ShopProductV2]
    items: list[ShopProductV2]


class InventoryResponseV2(BaseModel):
    model_config = ConfigDict(extra="forbid")

    data: list[ShopProductV2]


class EquipmentResponseV2(BaseModel):
    model_config = ConfigDict(extra="forbid")

    theme_id: PublicID
    hat_id: PublicID | None
    glasses_id: PublicID | None
    neck_id: PublicID | None
    body_id: PublicID | None


class EquipmentPutRequestV2(BaseModel):
    model_config = ConfigDict(extra="forbid")

    # 5슬롯 모두 필수(전체 교체). 테마는 해제할 수 없다.
    theme_id: RequestPublicID
    hat_id: RequestPublicID | None
    glasses_id: RequestPublicID | None
    neck_id: RequestPublicID | None
    body_id: RequestPublicID | None
