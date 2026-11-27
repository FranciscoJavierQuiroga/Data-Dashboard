from __future__ import annotations

from datetime import datetime
from typing import Literal

from pydantic import BaseModel, ConfigDict, EmailStr, Field, model_validator

Role = Literal["admin", "editor", "viewer", "eps_user"]


class Token(BaseModel):
    access_token: str
    token_type: str = "bearer"
    role: str
    email: str
    eps_id: int | None = None
    eps_name: str | None = None


class TokenPayload(BaseModel):
    sub: str | None = None
    role: str | None = None


class UserBase(BaseModel):
    email: EmailStr
    full_name: str = ""
    role: Role = "viewer"
    active: bool = True
    eps_id: int | None = None


class UserCreate(UserBase):
    password: str = Field(min_length=8, max_length=128)

    @model_validator(mode="after")
    def validate_eps_user(self) -> UserCreate:
        if self.role == "eps_user" and self.eps_id is None:
            raise ValueError("El usuario EPS requiere una EPS asignada")
        return self


class UserUpdate(BaseModel):
    email: EmailStr | None = None
    full_name: str | None = None
    role: Role | None = None
    active: bool | None = None
    eps_id: int | None = None
    password: str | None = Field(default=None, min_length=8, max_length=128)


class UserRead(UserBase):
    model_config = ConfigDict(from_attributes=True)

    id: int
    eps_name: str | None = None
    created_at: datetime
    updated_at: datetime


class LoginRequest(BaseModel):
    email: EmailStr
    password: str
