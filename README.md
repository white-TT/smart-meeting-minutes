# 智能会议纪要工具

面向中文小型会议的实时转写与纪要应用。参会者可在同一个房间通话，主持人按需开启记录。会议结束后，应用从定稿转写提取讨论要点、最终决策和行动项，支持按编号查看依据并复制带原文引用的 Markdown。

## 核心能力

- **会议与通话**：创建会议、通过链接加入，按需开麦和收听。只有主持人可以开始记录或结束会议。
- **流式转写**：浏览器采集 16 kHz 单声道 PCM，Vosk 返回临时文本和最终片段。结束会议后先处理尾包，再生成纪要。
- **结构化纪要**：提取决定、任务、负责人、执行时间和截止时间，校验结构及引用片段。生成失败时可使用已定稿文本重试。
- **Markdown 导出**：网页可点击引用查看原话。复制内容附上引用原文，便于离开页面后核对。

### 技术架构

| 模块 | 实现 |
| --- | --- |
| Web 客户端 | 原生 JavaScript、AudioWorklet 音频采集、Web Audio 语音播放 |
| 会议服务 | Python HTTP 服务，管理房间、成员权限、PCM 中继和事件分发 |
| 语音识别 | 本地 Vosk 流式识别，共享模型权重并按会议创建识别器 |
| 纪要生成 | 支持 DeepSeek 和 OpenAI Responses API，后端校验模型输出 |

原始音频由本地 Vosk 识别。启用纪要模型后，定稿转写和会议元信息会发送给所选服务商。会话状态存于服务进程内，重启后会话结束。

## 快速开始

需要 Python 3.10+ 和支持麦克风与 Web Audio 的浏览器。执行前端测试另需 Node.js。以下命令在仓库根目录执行。

### 1. 安装依赖并准备模型

```text
python -m pip install vosk
```

从 [Vosk 模型列表](https://alphacephei.com/vosk/models) 下载 `vosk-model-small-cn-0.22`，解压至 `models/vosk-model-small-cn-0.22/`。启动参数应指向直接包含 `am/` 和 `conf/` 的目录。

### 2. 配置模型服务

在仓库根目录创建 `config.local.json`，填入与模型服务商匹配的 API Key。

```json
{
  "openai": {
    "model": "deepseek-flash",
    "api_key": ""
  }
}
```

使用 OpenAI 时可将模型改为 `gpt-4.1-mini`。服务优先读取所选服务商对应的 `DEEPSEEK_API_KEY` 或 `OPENAI_API_KEY`，其次读取本地配置。配置文件和下载的模型均已加入 Git 忽略规则。

### 3. 启动服务

```text
python -B server.py --vosk-model models/vosk-model-small-cn-0.22
```

打开 [http://127.0.0.1:8000](http://127.0.0.1:8000) 后可直接创建一场会议。

1. 输入昵称并创建会议，通过入会链接邀请成员。本机可以用两个独立浏览器窗口走通流程。
2. 点击「收听会议语音」接收其他成员语音，发言者点击「开启麦克风」。主持人点击「开始记录」启动实时转写。
3. 点击「结束会议」，等尾包处理完毕后查看纪要。点击引用编号核对转写，点击「复制 Markdown」导出。

跨设备使用时，请通过所有参会设备均可访问的可信 HTTPS 地址进入会议，并分享该地址下的入会链接。若开麦被拒绝，先在普通浏览器标签页打开链接，再检查该站点和系统的麦克风权限。若只想体验固定转写，可运行 `python -B server.py`。未配置模型凭证时，此模式也会使用内置纪要。

## 测试与评测

### 自动回归

```text
python -B tests/eval_server.py
python -B tests/eval_streaming_asr.py --tcp
python -B tests/eval_minutes.py
python -B tests/eval_server_voice.py
python -B tests/eval_meeting_integration.py
node tests/eval_pcm_worklet.mjs
node tests/eval_transcript.mjs
node tests/eval_voice_playback.mjs
node tests/eval_minutes_document.mjs
```

最近一次本地运行的 **9 组自动回归全部通过**，覆盖入会与权限、转写收尾、双向语音、断线恢复、纪要校验和 Markdown 复制。

### 识别与纪要质量

用同一份会议内容分别运行两条链路。人工校对稿直接进入纪要模型，WAV 则先由 Vosk 转写再生成纪要。评审时对照决策、任务、负责人、执行时间、截止时间和引用，区分识别错误与纪要提取错误。

以下以 `release` 样本为例。准备一份和 [测试语料](tests/eval_minutes_cases.json) 中该样本对应的 16 kHz、单声道、16 位 PCM WAV，保存为 `release.wav`。

```text
python -B tests/eval_minutes_quality.py run --model deepseek-flash --case release --wav release.wav --vosk-model models/vosk-model-small-cn-0.22 --output release-paired.json
python -B tests/eval_minutes_quality.py review release-paired.json --output release-review.json
```

| 测试 | 已记录结果 |
| --- | --- |
| 人工校对稿 → DeepSeek | 发布样本正确提取最终上线日、值班时段与待办。部分样本仍有待办分类偏差。 |
| 5 份合成语音 → Vosk → DeepSeek | 4 份生成纪要，1 份触发引用校验。失败样本中，值班任务与最终上线日落在同一个转写片段，当前校验规则要求不同的依据片段编号。 |
| 关键字段核对 | 姓名、数字及否定词出现识别偏差。例如「陈立」被识别成「城里」，随后影响任务归属。 |
| 实机验证 | 跨设备收听、环境回声及弱网表现仍待复测。 |

## 后续优化

| 方向 | 计划 |
| --- | --- |
| 服务端大模型 ASR | 当前默认使用 Vosk 中文小模型，便于本地启动。线上可部署更大规模的流式 ASR 模型，对比字符错误率、姓名和数字错误率，以及首次出字与末句定稿延迟。识别质量提升后，再验证纪要中的负责人、时间和决策是否更准确。 |
| 引用粒度 | 支持句级或词级时间戳，让同一转写片段内的任务与决策可以分别核对。 |
| 纪要评测 | 扩充含否定、反转和模糊分工的样本，持续记录任务漏提、误提和无依据事实。 |
| 实时语音 | 评估 WebRTC，实测弱网丢包、重连、端到端延迟和回声。 |
| 会话管理 | 按需求增加纪要持久化、访问权限和数据保留策略。 |

## 设计文档

- [产品需求](docs/prd.md)
- [流程与原型](docs/flow-and-prototype.md)
- [接口约定](docs/api-contract.md)
