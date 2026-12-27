from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, SecretStr, StringConstraints, field_validator

from app.materials import Changes, MAX_INTEGER
from app.tools.claims import Batch

Status = Literal["PENDING_REVIEW", "REVIEWED", "RETURNED"]
Version = Annotated[int, Field(gt=0, lt=MAX_INTEGER, strict=True)]
Comment = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=500)]


class Input(BaseModel):
    model_config = ConfigDict(extra="forbid")


class Login(Input):
    username: str = Field(min_length=1, max_length=64)
    password: SecretStr = Field(min_length=1, max_length=128)
    grant_type: Literal["password"] | None = None
    scope: str = ""
    client_id: str | None = None
    client_secret: SecretStr | None = None


class Token(BaseModel):
    access_token: str
    token_type: Literal["bearer"] = "bearer"
    expires_in: int


class Page(Input):
    batch_id: Batch | None = None
    limit: int = Field(default=20, ge=1, le=100)
    offset: int = Field(default=0, ge=0, le=1_000_000)

    @field_validator("limit", "offset", mode="before")
    @classmethod
    def decimal_only(cls, value):
        if isinstance(value, str) and not (value.isascii() and value.isdecimal()):
            raise ValueError("分页参数只接受十进制整数")
        return value


class ReviewPage(Page):
    status: Status | None = None


class Patch(Changes):
    expected_version: Version


class EditResult(BaseModel):
    code: Literal["UPDATED", "UNCHANGED"]
    version: int


class Approve(Input):
    expected_version: Version
    comment: Comment | None = None


class Return(Input):
    expected_version: Version
    comment: Comment


class Material(BaseModel):
    claim_id: str
    amount_cents: int
    voucher: str | None
    materials_complete: bool
    version: int


class Claim(Material):
    owner: str
    batch_id: str


class Issue(BaseModel):
    claim_id: str
    type: str
    reason: str
    evidence: dict


class Summary(BaseModel):
    review_id: str
    owner: str
    batch_id: str
    status: Status
    version: int
    created_at: str
    checked: int
    issue_count: int


class Detail(Summary):
    snapshot_hash: str
    rule_version: str
    materials_current: bool
    rules_current: bool
    current_claims: list[Material]
    issues: list[Issue]
    reviewer_id: str | None
    reviewed_at: str | None
    comment: str | None


class Error(BaseModel):
    code: str
    message: str
