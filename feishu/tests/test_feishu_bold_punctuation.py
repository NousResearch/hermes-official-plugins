"""Feishu renders ``**`` that touches CJK punctuation on its inner side as literal stars.

The adapter moves such edge punctuation outside the delimiter before building the ``post`` payload,
only when CommonMark flanking would otherwise fail, and never inside code.
"""

from __future__ import annotations

import json

import pytest

from feishu_plugin import adapter as _adapter


@pytest.mark.parametrize(
    ("source", "expected"),
    [
        ("**结论：**这里应该是粗体", "**结论**：这里应该是粗体"),
        ("这是**“引号开头”**结尾", "这是“**引号开头**”结尾"),
        ("**“几点开会”由你来定。**明天见", "**“几点开会”由你来定**。明天见"),
        ("这些字段**（id、name）。**剩下的", "这些字段（**id、name**）。剩下的"),
        ("```\ncode\n```\n**结论：**正文", "```\ncode\n```\n**结论**：正文"),
        ("~~~\ncode\n~~~~\n**结论：**正文", "~~~\ncode\n~~~~\n**结论**：正文"),
        ("```a``` 之后 **结论：**正文", "```a``` 之后 **结论**：正文"),
        ("    - **结论：**嵌套列表不是代码", "    - **结论**：嵌套列表不是代码"),
        ("**`` a`b ``：**后", "**`` a`b ``**：后"),
        ("- 步骤\n    ```\n    code\n    ```\n    **结论：**正文", "- 步骤\n    ```\n    code\n    ```\n    **结论**：正文"),
    ],
)
def test_failing_bold_edges_are_repaired(source, expected):
    assert _adapter._normalize_feishu_bold(source) == expected


@pytest.mark.parametrize(
    "source",
    [
        "**结论**：已经正常",
        "**行尾冒号：**",
        "前面 **“有空格”** 后面",
        "代码 `a**b：**c` 不动",
        "```\n**x：**y\n```",
        "~~~python\n**结论：**正文\n~~~",
        "````md\n```\n**x：**y\n```\n**z：**w\n````",
        "   ```\n**x：**y\n   ```",
        "- 步骤\n    ```\n    **x：**y\n    ```",
        "没有粗体。",
        # a span's closer must never pair with the next span's opener
        "**运行 `npm test` 命令**，然后**提交**",
        "**重要 *提示* 内容**，请查看**文档**",
        "> ```\n> **x：**y\n> ```",
        # link syntax and destinations, and code spans closed by an equal backtick run, stay intact
        "**[运行 `npm test`](https://example.com)**正文",
        "[x](https://e.com/a**b.**c)正",
        "``**x：**y``",
    ],
)
def test_valid_or_code_bold_is_untouched(source):
    assert _adapter._normalize_feishu_bold(source) == source


def test_post_payload_uses_repaired_bold():
    payload = json.loads(_adapter._build_markdown_post_payload("**结论：**正文"))
    assert payload["zh_cn"]["content"][0][0]["text"] == "**结论**：正文"
