"""`python -m easycode`：与 `easycode` 命令入口完全一致（pyproject 的 project.scripts 同指 easycode.cli:main）。"""
from easycode.cli import main

raise SystemExit(main())
