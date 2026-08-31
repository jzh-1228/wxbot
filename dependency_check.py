"""由首次启动器调用，输出 WeMai Python 依赖检查结果。"""

from __future__ import annotations

import importlib.util
import json
from importlib import metadata

REQUIREMENTS = (
    ("wx4py", "wx4py", "0.2.1"),
    ("Pillow", "PIL", "12.3.0"),
    ("pyperclip", "pyperclip", "1.11.0"),
    ("websockets", "websockets", "16.1.1"),
    ("maim-message", "maim_message", "0.6.8"),
    ("aiofiles", "aiofiles", "25.1.0"),
    ("python-dotenv", "dotenv", "1.2.2"),
)


def check_dependencies() -> list[dict[str, str]]:
    missing: list[dict[str, str]] = []
    for distribution, module, required_version in REQUIREMENTS:
        if importlib.util.find_spec(module) is None:
            missing.append({
                "package": distribution,
                "reason": "未安装",
                "required": required_version or "兼容版本",
            })
            continue
        if required_version is not None:
            try:
                installed = metadata.version(distribution)
            except metadata.PackageNotFoundError:
                installed = "未知"
            # 主版本一致即可：补丁版本差异不影响兼容性，
            # 精确匹配会让 wheelhouse 外的同版本系也被判缺失。
            if installed.split(".")[0] != required_version.split(".")[0]:
                missing.append({
                    "package": distribution,
                    "reason": f"当前版本 {installed}",
                    "required": required_version,
                })
    return missing


if __name__ == "__main__":
    print(json.dumps(check_dependencies(), ensure_ascii=False))
