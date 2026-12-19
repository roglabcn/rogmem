# 现行与过期

日期：2026-12-20

做方案时只看现行。和代码不一致时，以代码为准。

这份仓库是公开树。私有仓里的发版技能、`AGENTS.md`、历史设计稿不在这里；不要按那些路径去找文件，也不要把它们当成这份仓库的现行规则。公开树允许哪些路径，看 `scripts/public_tree.py`。

## 现行

| 做什么 | 看哪里 |
| --- | --- |
| 萃取、并页、速写、专名、身份的提示 | `rogmem/prompts.py` |
| 页面类型和正文怎么写 | `rogmem/pages_md.py` |
| 给外部代理的工具 | `rogmem/app.py` |
| 装到极空间 | `docs/install.md`、`scripts/install_zspace.py` |
| 对外介绍 | `README.md`。改它之前读 `skills/rogmem-readme/SKILL.md` |
| 技能中枢 | `rogmem/skill_hub.py`、`rogmem/skill_store.py` |
| 版本号形状 | `rogmem/version.py`。服务器是 `S-V1-`，插件是 `P-V1-` |

整合裁决这一步，程序仍会从 `docs/prompts/wiki-integrate-adjudicate-prompt-v1.md` 抽出 System prompt 段去调用。抽出来的是运行中的提示，不是一份还可以拿来改页面结构的设计说明。其中的槽位、固定模块已经过期。

## 已过期

这些文件还在仓库里，描述的是旧方案：固定章节、槽位、默认补「暂无来源」、D5 演变链。不要用它们判断现在的页面、检索或工具。

- `docs/prompts/wiki-distill-draft-prompt-v5.md`（文末 §D，含 D5）。模拟程序仍会读取其中 A/B 段，线上萃取不读这份。
- `docs/prompts/wiki-integrate-adjudicate-prompt-v1.md`（见上：只剩抽出的提示还在跑）
- `docs/prompts/README.md`
