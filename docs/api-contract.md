# 首阶段前后端接口

采用同源 HTTP JSON 与短时长轮询。无模型参数时以固定事件联调。配置 Vosk 模型后实时转写上传的 PCM。音频与收尾协议见下文，启动方式见 [README](../README.md)。

## 入会与控制

下表中的 `{id}` 为服务端返回的 `meeting_id`。除创建及加入外，携带 `Authorization: Bearer <token>`。令牌只对签发它的会议生效。

| 方法与路径 | 请求与成功结果 |
| --- | --- |
| POST /api/meetings | JSON 含必填 `nickname`、`request_id` 和选填 `topic`。返回 201 与入会凭证。相同请求标识重试返回原凭证。 |
| POST /api/meetings/{id}/join | JSON 含必填 `nickname`、`request_id`。返回 200 与入会凭证。客户端使用随机 UUID 作为提交标识，同一次请求重试复用该值。 |
| POST /api/meetings/{id}/start | 主持人发送空请求，打开记录入口并启动固定事件。返回 `{"phase":"recording"}`。 |
| POST /api/meetings/{id}/end | 主持人发送空请求，关闭新入会与音频入口，保留累计名册并等待末段，返回当前 `phase`。 |
| POST /api/meetings/{id}/leave 或 /resume | 空请求，更新当前在会状态。用原凭证返回时保持参会 ID，纪要从累计入会记录生成。 |
| GET /api/meetings/{id}/events?after=0 | 返回 `{"events":[...]}`。初次或完整回放用 0，后续传最后消费的事件序号。空闲最长等待约 8 秒。 |

入会凭证字段为 `meeting_id`、`participant_id`、`token`、`host`、`topic`、`audio_mode`。固定样例走 `waiting → recording → closing → generating → done`。真实模式在尾包定稿后从 `closing` 进入 `done`。当前名单跟随显式离会与恢复。

## 音频分片

`POST /api/meetings/{id}/audio?seq=1` 接收 `application/octet-stream`。约定为无文件头的 16 kHz、单声道、16 位有符号小端 PCM（`pcm_s16le`），每片 2 至 32000 个字节且为偶数。每位成员在本场从序号 1 递增，重复提交同序号返回 `duplicate: true`，跳号返回 409。分片确认示例为 `{"accepted":true,"duplicate":false,"audio_seq":1}`。采集接入后应先上传并确认最后一片，再提交结束。

## 事件与纪要

事件外层字段为 `meeting_id`、从 1 递增的 `seq`、`type`、`data`。片段修订号和会议事件序号分别维护。

| 事件 | data 字段与处理方式 |
| --- | --- |
| meeting.roster | `people[]`，每项含 `participant_id`、`nickname`、`host`、`online`。 |
| meeting.state | `phase`，驱动按钮与状态提示。 |
| transcript.partial | `segment_id`、`revision`、`text`。相同片段的新版覆盖旧版。 |
| transcript.final | 与临时片段字段一致。确认后固定显示，同一片段的重复或迟到事件忽略。 |
| transcript.completed | 空对象。所有最终片段均已发出，可以进入纪要生成。 |
| minutes.ready | `topic`、UTC ISO 8601 的 `started_at` 与 `ended_at`、`participants[]`、`participant_count`、`topics[]`、`decisions[]`、`actions[]`。 |

`topics[]` 包含 `topic_id`、`title` 和 `points[]`，每个要点包含 `text`、`evidence[]`。议题可只用于关联决策或任务，此时要点为空。决策包含 `topic_id`、`text`、`evidence[]`。行动项包含 `topic_id`、`task`、`owner`、`scheduled_for`、`schedule_basis`、`deadline`、`evidence[]`。执行时段放在 `scheduled_for`，截止期限放在 `deadline`。执行时段来源为原文明示（`explicit`）或从最终决策推导（`inferred`），时间缺失时来源也为 `null`。推导时须同时引用任务片段和完整的决策依据。依据引用已定稿的 `segment_id`，网页可定位原句，复制的 Markdown 在文末附上所引原文。未指定的归属或期限返回 JSON `null`，页面显示“待确认”。数据来自同一场会议，无说话人字段。

## 跨端语音传输

使用同一入会凭证。开麦时 POST `/api/meetings/{id}/voice` 发送 16 kHz 单声道、16 位小端 PCM。收听时 GET 同一路径，首次省略 `after` 从实时位置开始，随后传入返回的 `after`。返回 `{"after":整数,"packets":[{"source":"参会者编号","pcm":"Base64 音频"}],"closed":false}`。服务只转发本房间内其他在线参会者的近期语音，每包最大 3200 字节，过期包不回放。离会或结束后停止返回语音。通话轨道独立于 ASR 的 `/audio`，结束后 ASR 仍可接收已开启音源的尾包。

## 错误响应

配置纪要模型时，最终转写完成后进入 `generating`。成功发布 `minutes.ready` 并进入 `done`。生成失败或需要用户确认部分转写时，发布 `minutes.error`（`code`、`message`）并进入 `minutes_failed`。主持人可 POST `/api/meetings/{id}/minutes-retry`，空请求，返回当前 `phase`。每次重试读取结束时固定的转写和元信息，同一会话同时至多执行一次生成。部分转写的纪要含 `partial_transcript: true`。

错误使用 HTTP 状态与 `{"error":{"code":"HOST_REQUIRED","message":"仅主持人可操作记录"}}` 格式。

| HTTP | 代表业务代码 |
| --- | --- |
| 400 | INVALID_FIELD、INVALID_JSON、INVALID_AUDIO、INVALID_CURSOR、INVALID_NUMBER、INVALID_LENGTH |
| 401 | INVALID_TOKEN |
| 403 | HOST_REQUIRED |
| 404 | MEETING_NOT_FOUND、NOT_FOUND |
| 409 | MEETING_CLOSED、INVALID_STATE、AUDIO_SEQUENCE_GAP、PARTICIPANT_OFFLINE |
| 415 | UNSUPPORTED_MEDIA_TYPE |
