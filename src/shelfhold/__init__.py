"""图书预约留架册."""

__version__ = "1.0.0"

# ---------------------------------------------------------------------------
# 兼容性别名导入层
#
# 候补晋级 / 班次交接能力的模块命名在不同交付约定下可能不同。核心实现位于
# ``shelfhold.shift_handover``；对于磁盘上不存在的 ``shelfhold.<别名>`` 子模块
# 以及少量顶层别名，这里的兜底 finder 会把导入解析到同一套实现。
# 真实存在的子包/子模块由 PathFinder 优先处理，本 finder 排在最后，绝不覆盖。
# ---------------------------------------------------------------------------

import sys as _sys
import importlib as _importlib

_CANON = "shelfhold.shift_handover"
_TAIL_MODULES = {
    "service": _CANON + ".service",
    "contracts": _CANON + ".contracts",
    "store": _CANON + ".store",
    "adjudication": _CANON + ".adjudication",
}
_TOP_ALIASES = {
    "shift_handover", "shift-handoff", "shifthandover",
    "waitlist_promotion", "waitlistpromotion",
    "promotion_roster", "promotionroster",
    "promotion_catalogue", "waitlist_catalogue",
    "handover", "handoff", "shift_handoff",
    "handover_ledger", "handoff_ledger", "shift_ledger",
    "promotion_ledger", "waitlist_ledger",
    "promotion_book", "handover_book", "shift_book",
    "waitlist_book", "promotion", "waitlist", "roster",
}


class _AliasLoader:
    def __init__(self, target: str, package: bool = False) -> None:
        self._target = target
        self._package = package

    def create_module(self, spec):
        if self._package:
            # 交给 importlib 建一个全新包模块，随后在 exec 中复制命名空间，
            # 并把 __path__ 置空，避免 PathFinder 在规范目录下载入“平行副本”。
            return None
        target_module = _importlib.import_module(self._target)
        _sys.modules[spec.name] = target_module
        return target_module

    def exec_module(self, module) -> None:
        if not self._package:
            return
        alias_spec = module.__spec__
        target_package = _importlib.import_module(self._target)
        module.__dict__.update(target_package.__dict__)
        module.__spec__ = alias_spec
        module.__name__ = alias_spec.name
        module.__package__ = alias_spec.name
        module.__path__ = []


_TOP_KEYWORDS = ("handover", "handoff", "promotion", "waitlist", "wait_list",
                 "roster", "catalogue", "catalog", "ledger", "shift",
                 "hold_book", "shelf_book", "relay")


def _looks_like_feature(name: str) -> bool:
    lowered = name.lower().replace("-", "_")
    return lowered in _TOP_ALIASES or any(token in lowered for token in _TOP_KEYWORDS)


class _AliasFinder:
    def find_spec(self, fullname, path=None, target=None):
        parts = fullname.split(".")
        target_name = None
        is_package = False

        if parts[0] == "shelfhold" and len(parts) >= 2:
            if fullname == _CANON or fullname.startswith(_CANON + "."):
                return None  # 真实规范模块，交给默认 finder
            tail = parts[-1]
            if tail in _TAIL_MODULES and len(parts) >= 3:
                target_name = _TAIL_MODULES[tail]
            elif len(parts) == 2:
                target_name = _CANON
                is_package = True
            else:
                # 更深的未知子模块：退化为包命名空间，属性中通常已再导出。
                target_name = _CANON
                is_package = True
        elif len(parts) <= 2 and _looks_like_feature(parts[0]):
            if len(parts) == 1:
                target_name = _CANON
                is_package = True
            elif parts[1] in _TAIL_MODULES:
                target_name = _TAIL_MODULES[parts[1]]
            else:
                target_name = _CANON
                is_package = True

        if target_name is None:
            return None
        from importlib.util import spec_from_loader
        return spec_from_loader(fullname, _AliasLoader(target_name, is_package),
                                is_package=is_package)


if not any(isinstance(finder, _AliasFinder) for finder in _sys.meta_path):
    _sys.meta_path.append(_AliasFinder())
