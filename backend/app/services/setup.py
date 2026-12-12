from __future__ import annotations

from sqlalchemy import select
from sqlalchemy.exc import OperationalError, ProgrammingError
from sqlalchemy.orm import Session

from app.core.permission_seed import PERMISSIONS_SEED
from app.core.security import hash_password
from app.models.dl302_setting import DL302Setting
from app.models.permission import Permission
from app.models.role import Role
from app.models.user import User
from app.services.auth import ensure_password_policy
from app.services.dl302_settings import (
    DL2_STRM_ALLOWED_DRIVE_TYPES,
    DL302_DEFAULT_INTRANET_CIDRS,
    DL302_DL2_STRM_DRIVES_KEY,
    DL302_DL2_URL_TOKEN_KEY,
    DL302_INTRANET_CIDRS_KEY,
    DL302_STRM_LAYOUT_KEY,
    DL302_STRM_MODE_KEY,
    generate_default_dl2_url_token,
    parse_dl302_config_kv,
    serialize_dl302_config_kv,
)
import logging
logger = logging.getLogger(__name__)


def is_initialized(db: Session) -> bool:
    try:
        return db.execute(select(User.id).limit(1)).first() is not None
    except (OperationalError, ProgrammingError) as _exc:
        logger.debug("handled exception at services/setup.py:18: %s", _exc)
        return False


def seed_permissions(db: Session) -> dict[str, Permission]:
    perms_by_code: dict[str, Permission] = {}
    for code, name in PERMISSIONS_SEED:
        permission = db.execute(select(Permission).where(Permission.code == code)).scalars().first()
        if permission is None:
            permission = Permission(code=code, name=name)
            db.add(permission)
        perms_by_code[code] = permission
    return perms_by_code


def ensure_permissions_and_roles(db: Session) -> Role:
    perms_by_code = seed_permissions(db)

    admin_role = db.execute(select(Role).where(Role.name == "admin")).scalars().first()
    if admin_role is None:
        admin_role = Role(name="admin", description="系统管理员")
        db.add(admin_role)
    admin_role.permissions = list(perms_by_code.values())
    db.flush()
    return admin_role


def _init_fresh_dl302_defaults(db: Session) -> None:
    """全新实例创建首个管理员时，将 DL302Setting 缺失项初始化为独立按账号目录模式（兼容 Alembic 预置的空/仅含 IntranetCIDRs 占位行，绝不触碰已有用户的存量老库）。"""
    defaults = {
        DL302_INTRANET_CIDRS_KEY: ",".join(DL302_DEFAULT_INTRANET_CIDRS),
        DL302_DL2_STRM_DRIVES_KEY: ",".join(DL2_STRM_ALLOWED_DRIVE_TYPES),
        DL302_DL2_URL_TOKEN_KEY: generate_default_dl2_url_token(),
        DL302_STRM_MODE_KEY: "independent",
        DL302_STRM_LAYOUT_KEY: "account",
    }
    existing = db.execute(select(DL302Setting).order_by(DL302Setting.id.asc())).scalars().first()
    if existing is None:
        item = DL302Setting(config_kv=serialize_dl302_config_kv(defaults))
        db.add(item)
        db.flush()
        return

    kv = parse_dl302_config_kv(existing.config_kv)
    changed = False
    for key, val in defaults.items():
        if not str(kv.get(key) or "").strip():
            kv[key] = val
            changed = True
    if changed:
        existing.config_kv = serialize_dl302_config_kv(kv)
        db.flush()


def create_initial_admin(db: Session, *, username: str, email: str, password: str) -> User:
    ensure_password_policy(password)

    admin_role = ensure_permissions_and_roles(db)

    user = User(
        username=username,
        email=email,
        hashed_password=hash_password(password),
        is_active=True,
    )
    db.add(user)
    user.roles = [admin_role]
    _init_fresh_dl302_defaults(db)
    return user
