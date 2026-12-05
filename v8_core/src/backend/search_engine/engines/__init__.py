"""搜索子系统——引擎包。导出全部单引擎类（Google 有 CSE Key 时可用）。

本包同时提供懒加载工厂 get_engine()，便于 orchestrator 按名称选择引擎；
未配置 Google CSE Key 时，GoogleEngine 仍可导入，但构造后请求会因缺 Key 失败。
"""

from .base import SearchEngine, build_headers, decode_text, get_proxy, get_session
from .bing import BingEngine
from .ddg import DDGEngine
from .mojeek import MojeekEngine
from .startpage import StartpageEngine
from .wikipedia import WikipediaEngine
from .academic import AcademicEngine
from .news import NewsEngine
from .google import GoogleEngine
from .github import GitHubEngine
from .pubmed import PubMedEngine
from .crossref import CrossrefEngine
from .huggingface import HuggingFaceEngine

__all__ = [
    "SearchEngine", "build_headers", "decode_text", "get_proxy", "get_session",
    "BingEngine", "DDGEngine", "MojeekEngine", "StartpageEngine",
    "WikipediaEngine", "AcademicEngine", "NewsEngine", "GoogleEngine",
    "GitHubEngine", "PubMedEngine", "CrossrefEngine", "HuggingFaceEngine",
]


# 引擎注册表（名称 -> 引擎类）。orchestrator 按需选择时使用。
# 键统一使用小写 name，避免大小写不一致导致查找失败。
ENGINE_REGISTRY = {
    cls.name.lower(): cls
    for cls in (
        BingEngine,
        DDGEngine,
        MojeekEngine,
        StartpageEngine,
        WikipediaEngine,
        AcademicEngine,
        NewsEngine,
        GoogleEngine,
        GitHubEngine,
        PubMedEngine,
        CrossrefEngine,
        HuggingFaceEngine,
    )
    if getattr(cls, "name", "")
}


def get_engine(name: str):
    """按引擎名（name 或 label 忽略大小写）取引擎类。找不到返回 None。"""
    key = (name or "").strip().lower()
    if not key:
        return None
    if key in ENGINE_REGISTRY:
        return ENGINE_REGISTRY[key]
    for cls in ENGINE_REGISTRY.values():
        if getattr(cls, "label", "").strip().lower() == key:
            return cls
    return None
