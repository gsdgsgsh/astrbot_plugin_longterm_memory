# -*- coding: utf-8 -*-
"""Build two clean packages:

release/required/astrbot_plugin_longterm_memory/  -> upload this folder as-is
release/optional/                                 -> docs/tests/manual extras only

AstrBot requires main.py, metadata.yaml, _conf_schema.json, requirements.txt,
logo.png and pages/ at the plugin root, so those cannot be moved into code/.
"""
from __future__ import annotations

import re
import shutil
from pathlib import Path

ROOT = Path(__file__).resolve().parent
RELEASE_ROOT = ROOT / "release"
REQUIRED_ROOT = RELEASE_ROOT / "required"
OPTIONAL_ROOT = RELEASE_ROOT / "optional"
PLUGIN_NAME = "astrbot_plugin_longterm_memory"
OUT = REQUIRED_ROOT / PLUGIN_NAME

# 运行必需：入口、所有 mixin、配置、图标、Dashboard 页面
REQUIRED_CODE = [
    "__init__.py",
    "main.py",
    "core.py",
    "engine.py",
    "brain.py",
    "consolidation.py",
    "starmap.py",
    "timeutil.py",
    "queryutil.py",
    "web.py",
    "affection.py",
    "chroma_db.py",
]
REQUIRED_CONFIG = [
    "metadata.yaml",
    "_conf_schema.json",
    "requirements.txt",
    "logo.png",
]
# 项目要求：这三份文档也随运行包一起上传
REQUIRED_DOCS = ["README.md", "changelog.md", "LICENSE"]
OPTIONAL_DOC_FILES = ["AGENTS.md"]


def main() -> None:
    if RELEASE_ROOT.exists():
        shutil.rmtree(RELEASE_ROOT)
    OUT.mkdir(parents=True)

    # ---- 必需：整包覆盖到 data/plugins/astrbot_plugin_longterm_memory/ ----
    for name in REQUIRED_CODE + REQUIRED_CONFIG + REQUIRED_DOCS:
        src = ROOT / name
        if not src.is_file():
            raise FileNotFoundError(src)
        shutil.copy2(src, OUT / name)

    # pages/ 是 AstrBot 的 Dashboard 页面固定目录，必须保留
    shutil.copytree(ROOT / "pages", OUT / "pages",
                    ignore=shutil.ignore_patterns("__pycache__", "*.pyc"))

    version = "unknown"
    meta = (ROOT / "metadata.yaml").read_text(encoding="utf-8")
    match = re.search(r"^version:\s*(\S+)", meta, re.MULTILINE)
    if match:
        version = match.group(1)

    # ---- 非必需：按类型分类，单独放，不参与上传 ----
    OPTIONAL_ROOT.mkdir(parents=True)
    opt_docs = OPTIONAL_ROOT / "docs"
    opt_docs.mkdir()
    for name in OPTIONAL_DOC_FILES:
        src = ROOT / name
        if src.is_file():
            shutil.copy2(src, opt_docs / name)
    if (ROOT / "docs" / "brain-architecture.md").is_file():
        (opt_docs / "architecture").mkdir()
        shutil.copy2(ROOT / "docs" / "brain-architecture.md",
                     opt_docs / "architecture" / "brain-architecture.md")
    for doc_name in ("跨插件集成契约.md", "三项目架构与整合建议.md"):
        doc = ROOT / "docs" / doc_name
        if doc.is_file():
            (opt_docs / "architecture").mkdir(exist_ok=True)
            shutil.copy2(doc, opt_docs / "architecture" / doc.name)
    if (ROOT / "docs" / "starmap-3d-demo.html").is_file():
        (opt_docs / "demo").mkdir()
        shutil.copy2(ROOT / "docs" / "starmap-3d-demo.html",
                     opt_docs / "demo" / "starmap-3d-demo.html")
    images = sorted((ROOT / "docs").glob("*.png")) if (ROOT / "docs").is_dir() else []
    if images:
        (opt_docs / "images").mkdir()
        for src in images:
            shutil.copy2(src, opt_docs / "images" / src.name)
    if (ROOT / "requirements-optional.txt").is_file():
        shutil.copy2(ROOT / "requirements-optional.txt",
                     OPTIONAL_ROOT / "requirements-optional.txt")
    if (ROOT / "tests").is_dir():
        shutil.copytree(ROOT / "tests", OPTIONAL_ROOT / "tests",
                        ignore=shutil.ignore_patterns("__pycache__", "*.pyc"))

    print(f"required folder: {OUT}")
    print(f"optional folder: {OPTIONAL_ROOT}")
    print("no zip: upload the required folder directly")


if __name__ == "__main__":
    main()
