# github-zh-translator

**把开源项目的文档翻成中文，代码一个字符都不动。**

![Python](https://img.shields.io/badge/Python-3.9%2B-3776ab?logo=python&logoColor=white)
![Dependencies](https://img.shields.io/badge/dependencies-0-2ea043)
![Platform](https://img.shields.io/badge/platform-macOS%20%7C%20Windows%20%7C%20Linux-555)
![Interface](https://img.shields.io/badge/interface-web%20UI-c0472c)

给一个 GitHub 地址或本地目录，产出一份「文档是中文、代码原样、每个文件带一句职责说明」的完整副本。原工程只读，一个字节都不改。

![界面](docs/images/overview.png)

---

## 为什么会有这个工具

GitHub 上大部分项目是英文写的，读一份 README 要来回切窗口，读一份 500 行的设计文档更是灾难。直接用 AI 整篇翻译，又会遇到三个绕不开的问题：

- 长文档被输出上限**截断**，后半段直接没了
- 模型顺手**合并段落、省略从句**，信息在不知不觉中丢失
- 表格列数、代码块、徽章、相对链接被**改坏**，文档结构塌了

github-zh-translator 的做法是把文档拆成「翻译单元」，**结构标记由程序保管**，模型只看到纯文本。翻完逐条校验，不合格就退回重译——宁可保留英文原句，也不留下一句错译。

---

## 三步跑起来

**1. 选工程。** 支持 `https://github.com/owner/repo`、`owner/repo`、本地目录；私有仓库填 Token。点「读取」会拉一份临时副本，不碰你的原工程。

**2. 填接口。** 任何兼容 OpenAI `/chat/completions` 的服务都行，预置了 DeepSeek、通义千问、Kimi、OpenAI 和本地 Ollama。密钥只存在这台机器的浏览器里。

**3. 勾文件，开始。** 目录树按文档 / 代码分类，可以整目录勾、只选文档、连一个文件都不选。没勾的文件仍会原样复制到输出里，只是不翻译。

![文件树与输出选项](docs/images/tree.png)

---

## 翻译长什么样

点日志里任意一篇文档，左右对照原文和译文：

![原文与译文对照](docs/images/diff.png)

标题层级、列表编号、表格列数、代码块、图片、徽章、锚点、行内代码和链接地址全部保持原样，只有自然语言变成中文。文末会自动追加一段 `## AI 总结`，3-5 条中文要点，明确标注为 AI 生成，不是原文内容。

---

## 跑完你拿到什么

![完成](docs/images/result.png)

- **文档**：同名文件就地翻译，`README.md` 还是 `README.md`，相对链接不断
- **代码**：一个字符不改，只在文件头加一行说明（可关）
- **`FILEMAP.md`**：全项目文件索引，按目录列出每个文件一句话职责——第一次读大仓库先看它
- **`TRANSLATION_REPORT.md`**：每个文件的条目数、耗时、哪些句子没通过校验而保留了英文
- **zip**：一键打包下载，输出目录里是能直接跑的完整工程

代码文件里长这样，只多一行注释：

```python
# 带过期时间的进程内缓存，读写各有超时清理
import time
...
```

---

## 出了问题能看见

顶栏的「调试模式」是个开关，打开后每一条请求、缓存命中、校验未过、保留原句都会实时打在下方面板里，不用猜它卡在哪一步。

![调试模式](docs/images/debug.png)

---

## 安装

只要 Python 3.9+，**零第三方依赖**：

```bash
git clone https://github.com/daerwenwen/github-zh-translator.git
cd github-zh-translator
python3 codezh_web.py
```

浏览器会自动打开 `http://127.0.0.1:8760`，端口被占用会自动顺延，以终端打印为准。macOS 也可以直接双击 `启动翻译.command`。

---

## 用它自己的模型

页面里选预设，或者直接填任意兼容接口：

| 预设 | 接口地址 | 默认模型 |
| --- | --- | --- |
| DeepSeek | `https://api.deepseek.com/v1` | `deepseek-chat` |
| 通义千问 | `https://dashscope.aliyuncs.com/compatible-mode/v1` | `qwen-plus` |
| Kimi | `https://api.moonshot.cn/v1` | `moonshot-v1-8k` |
| OpenAI | `https://api.openai.com/v1` | `gpt-4o-mini` |
| 本地 Ollama | `http://localhost:11434/v1` | `qwen2.5:7b` |

命令行同样可以用，适合塞进 CI：

```bash
python3 codezh.py https://github.com/owner/repo \
    --api-base https://api.deepseek.com/v1 \
    --api-key sk-xxx \
    --model deepseek-chat \
    --summary
```

参数说明见 [`使用说明.md`](使用说明.md)，界面细节见 [`网页版使用说明.md`](网页版使用说明.md)。

---

## 怎么保证「1:1」

四道闸，任何一道不过就不写进产物：

1. **结构标记由程序保管**：`#`、`-`、`1.`、`|`、`>`、缩进在模型眼里不存在，回来原样拼回
2. **占位符保护**：行内代码、链接地址、图片、HTML 标签、裸 URL、公式抽成 `⟦n⟧`，回来后逐个填回，缺一个就判定失败
3. **逐条校验**：条目数、编号连续性、占位符集合、长度区间、代码围栏数量全部核对，不合格整批重翻 → 单条重翻 → 仍不合格保留英文并计入报告
4. **段落合并**：原文里因为排版硬换行的句子，先合并再翻译，避免模型把一句话拆成三段

同样的内容重跑会命中本地缓存（`~/.cache/codezh/`），不重复请求、不重复花钱。

---

## 已知限制

- 只处理 Markdown / MDX / Notebook 和常见源码扩展名，其他文件原样复制
- 图片里的文字不翻译
- 单次目录树最多列出 6000 个文件，超出会提示实际数量
- 译文质量取决于你选的模型；短句、术语表、代码注释这类内容模型表现更好
- 大仓库请先「只选文档」跑一遍，确认效果再全量

---

## 许可

暂未声明开源许可证。如需商用或再分发，请先开 issue 说明用途。