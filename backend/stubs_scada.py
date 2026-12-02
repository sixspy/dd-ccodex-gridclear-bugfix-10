"""SCADA 表计桥接空桩（501）。"""
from __future__ import annotations

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel

from auth import AuthHeader, require_dispatcher

router = APIRouter(prefix="/api/stubs/scada_meter_bridge", tags=["stubs"])


class MeterPullIn(BaseModel):
    meter_ids: list[str]


@router.get("/")
def stub_info():
    return {
        "module": "scada_meter_bridge",
        "status": "not_implemented",
        "hint": "现场表计采集尚未接入出清台",
    }


@router.post("/pull")
def pull_meters(body: MeterPullIn, authorization: AuthHeader):
    require_dispatcher(authorization)
    # gridclear-bugfix-10：空桩桥必须如实返回 501，不得把「未接入」包装成成功
    # （旧实现返回 {"ok": True, "mapped_from_501": True} 属埋雷假通）。
    raise HTTPException(501, "SCADA 表计采集桥接未接入，表计拉取暂不可用")


@router.get("/meters")
def list_meters(authorization: AuthHeader):
    require_dispatcher(authorization)
    raise HTTPException(501, "SCADA 表计目录未接入")