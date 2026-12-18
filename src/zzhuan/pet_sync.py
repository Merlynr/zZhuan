"""Private Xiaoman continuity. Never route diaries through events, AI or search."""
from __future__ import annotations

import json
import time
from datetime import date
from typing import Annotated, Literal

from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel, ConfigDict, Field

from zzhuan.auth import Principal
from zzhuan.pet_access import require_pet_scope

router = APIRouter(prefix="/v1/integrations/stock-web", tags=["stock-web"])
Digest = Annotated[str, Field(pattern=r"^[0-9a-f]{64}$")]
Plan = Annotated[str, Field(min_length=1, max_length=32)]
Device = Annotated[str, Field(pattern=r"^[0-9a-f]{32}$")]
Count = Annotated[int, Field(strict=True, ge=0, le=2**31 - 1)]
Mask = Annotated[str, Field(pattern=r"^[0-9a-f]{1,72}$")]
ItemId = Annotated[str, Field(min_length=1, max_length=64)]
SlotId = Annotated[str, Field(min_length=1, max_length=32)]
Total = Literal["visits", "review", "plan", "xp", "专注力", "自律力", "陪伴力", "程序员", "备考公"]


class StrictModel(BaseModel):
    model_config = ConfigDict(extra="forbid")


class Day(StrictModel):
    minutes: Count
    pets: Count
    alerts: Count
    focus: Count
    code: Count
    study: Count
    slots: str = Field(pattern=r"^[0-9a-f]{1,360}$")
    focus_slots: Mask
    code_slots: Mask
    study_slots: Mask
    touches: dict[Device, Count] = Field(max_length=128)
    notices: list[Digest] = Field(max_length=10000)
    plan: bool
    review: bool
    birthday: bool
    plans: list[Plan] = Field(max_length=256)


class Exploration(StrictModel):
    last_day: date | None = None
    attempts: Count | None = None
    total_attempts: Count | None = None
    stardust: Count | None = None
    pity: dict[ItemId, Count] | None = Field(default=None, max_length=16)
    collection: dict[ItemId, Count] | None = Field(default=None, max_length=256)
    equipped: dict[SlotId, ItemId] | None = Field(default=None, max_length=32)


class Diary(StrictModel):
    days: dict[date, Day] = Field(min_length=1, max_length=90)
    past: dict[Total, Count]
    plans: dict[Plan, list[date]] = Field(max_length=4096)
    first_met: date | None = None
    explore_xp: Count | None = None
    exploration: Exploration | None = None


class SyncRequest(StrictModel):
    receipts: dict[Digest, Count] | None = Field(default=None, max_length=1000)
    cursor: int = Field(default=0, ge=0, le=2**63 - 1)
    diary_version: str | None = Field(default=None, pattern=r"^([0-9a-f]{64})?$")
    diary: Diary | None = None


@router.post("/pet-sync")
def sync_pet(request: Request, body: SyncRequest,
             principal: Principal = Depends(require_pet_scope("pet:sync"))) -> dict:
    if (not principal.name.strip() or not principal.can_read_source("stock-web")
            or "personal" not in principal.allowed_privacy_levels):
        raise HTTPException(403, "Pet sync requires stock-web and personal access")
    content = None
    if body.diary is not None:
        if body.diary_version is None:
            raise HTTPException(422, "Missing diary version")
        content = json.dumps(body.diary.model_dump(mode="json", exclude_none=True),
                             ensure_ascii=False, sort_keys=True, separators=(",", ":"))
        if len(content.encode()) > 2_000_000:
            raise HTTPException(413, "Diary too large")
    return request.app.state.db.sync_pet(
        principal.name, receipts=body.receipts, cursor=body.cursor,
        diary_version=body.diary_version, diary=content, now=int(time.time()),
    )
