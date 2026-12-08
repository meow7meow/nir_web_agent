"""Инструменты модуля: импортируем все модули, чтобы заполнить REGISTRY."""
from . import (
    base,
    build_card,  # noqa: F401
    captcha,  # noqa: F401
    catalog,  # noqa: F401
    check_proxy,  # noqa: F401
    collect_pages,  # noqa: F401
    db_query,  # noqa: F401
    extract_structured,  # noqa: F401
    fetch_page,  # noqa: F401
    parse_proxy_list,  # noqa: F401
    web_search,  # noqa: F401
)

REGISTRY = base.REGISTRY

__all__ = ["REGISTRY"]
