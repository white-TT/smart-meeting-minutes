import { buildMinutesDocument, renderMinutes, toMarkdown } from "./minutes-document.js";
import { mergeSegment } from "./transcript.js";
import { AudioUpload, openMicrophone } from "./microphone.js";
import { sendVoice, VoicePlayer } from "./voice.js";

const $ = (id) => document.getElementById(id);
const target = new URL(location.href).searchParams.get("meeting");
const phases = {
  waiting: "未记录", recording: "记录中", closing: "正在确认最后一段",
  generating: "正在生成纪要", minutes_failed: "纪要待处理", done: "会议已结束",
};
const segments = new Map();
let session;
let after = 0;
let phase = "waiting";
let stopped = false;
let minutesMarkdown;
let pending = false;
let requestId = crypto.randomUUID();
let device;
let upload;
let micPending = false;
let voicePlayer;
let stopSendingVoice;
const canTalk = () => ["waiting", "recording"].includes(phase);
const voiceStatus = (message) => { $("voice-status").textContent = message; };
// 按顺序处理记录状态变化与本机开关麦操作。
let audioChanges = Promise.resolve();

async function api(path, options = {}) {
  const headers = {};
  if (session) headers.Authorization = "Bearer " + session.token;
  if (options.body) {
    headers["Content-Type"] = options.body instanceof ArrayBuffer ? "application/octet-stream" : "application/json";
  }
  const response = await fetch(path, { ...options, headers });
  const body = await response.json();
  if (!response.ok) {
    throw Object.assign(new Error(body.error.message), { status: response.status });
  }
  return body;
}

function meetingPath(action) {
  return "/api/meetings/" + session.meeting_id + "/" + action;
}

function updatePhase(value) {
  phase = value;
  $("phase").textContent = phases[phase];
  $("start").hidden = !session.host || phase !== "waiting";
  $("end").hidden = !session.host || phase !== "recording";
  $("leave").hidden = session.host || !["waiting", "recording"].includes(phase);
  $("new-room").hidden = !["done", "minutes_failed"].includes(phase);
  $("minutes-retry").hidden = !session.host || phase !== "minutes_failed";
  if (phase === "generating" || phase === "done") $("minutes-status").textContent = "";
  $("mic").hidden = $("listen").hidden = !canTalk();
  if (!canTalk()) {
    stopListening();
    closeDevice();
  } else if (session.audio_mode === "vosk") {
    syncAudio();
  }
  if (!segments.size && phase === "recording") $("empty-transcript").textContent = "等待转写片段";
}

function reportAudio(error) {
  $("audio-status").textContent = error.message || "无法使用麦克风";
}

function syncAudio() {
  audioChanges = audioChanges.then(async () => {
    if (phase === "recording" && device && !upload && !device.muting) {
      const candidate = new AudioUpload(api, meetingPath, device, (error) => {
        reportAudio(error);
        closeDevice();
      });
      await candidate.start();
      upload = candidate;
    }
  }).catch(reportAudio);
}

function closeDevice() {
  stopSendingVoice?.();
  stopSendingVoice = undefined;
  if (device) device.muting = true;
  audioChanges = audioChanges.then(async () => {
    const closingDevice = device;
    try {
      if (upload) await upload.stop();
    } finally {
      closingDevice?.stream.getTracks().forEach((track) => track.stop());
      if (closingDevice) void closingDevice.context.close();
      device = upload = undefined;
      $("mic").textContent = "开启麦克风";
    }
  }).catch(reportAudio);
  return audioChanges;
}

function stopListening() {
  if (!voicePlayer) return;
  voicePlayer.stop();
  voicePlayer = undefined;
  $("listen").textContent = "收听会议语音";
  voiceStatus("");
}

$("listen").onclick = async () => {
  if (!canTalk()) return;
  if (voicePlayer) {
    stopListening();
    return;
  }
  let player;
  try {
    player = new VoicePlayer(api, meetingPath, voiceStatus);
    voicePlayer = player;
    await player.start();
    if (voicePlayer === player) $("listen").textContent = "停止收听";
  } catch {
    if (player && voicePlayer !== player) return;
    stopListening();
    voiceStatus("无法播放会议语音，请检查浏览器的声音权限后重试");
  }
};

$("mic").onclick = async () => {
  if (micPending) return;
  micPending = $("mic").disabled = true;
  $("mic-status").textContent = "";
  try {
    if (device) {
      await closeDevice();
    } else {
      $("audio-status").textContent = "";
      device = await openMicrophone();
      if (!["waiting", "recording"].includes(phase)) {
        await closeDevice();
        return;
      }
      device.stream.getAudioTracks()[0].onended = () => {
        $("mic-status").textContent = "麦克风已断开，请重新连接设备后开启。";
        closeDevice();
      };
      $("mic").textContent = "静音";
      stopSendingVoice = sendVoice(api, meetingPath, device, () => {
        voiceStatus("部分通话音频未发出，请检查网络");
      });
      if (session.audio_mode === "vosk") syncAudio();
    }
  } catch (error) {
    $("mic-status").textContent = error.message || "无法使用麦克风";
  } finally {
    micPending = $("mic").disabled = false;
  }
};

function showRoster(people) {
  const online = people.filter((person) => person.online);
  $("online").textContent = "当前在会 " + online.length + " 人";
  const seen = new Map();
  $("roster").replaceChildren(...online.map((person) => {
    const count = (seen.get(person.nickname) || 0) + 1;
    seen.set(person.nickname, count);
    const tile = document.createElement("li");
    const avatar = document.createElement("span");
    avatar.className = "avatar";
    avatar.setAttribute("aria-hidden", "true");
    avatar.textContent = Array.from(person.nickname)[0];
    const suffix = (count > 1 ? "（" + count + "）" : "") + (person.host ? " · 主持人" : "");
    tile.append(avatar, person.nickname + suffix);
    return tile;
  }));
}

function showSegment(event) {
  if (!mergeSegment(segments, event)) return;
  const id = event.data.segment_id;
  const segment = segments.get(id);
  let row = $("segment-" + id);
  // 复用转写行，让片段修订和引用定位使用同一个元素。
  if (!row) {
    row = document.createElement("li");
    row.id = "segment-" + id;
    row.tabIndex = -1;
    $("transcript").append(row);
  }
  row.className = segment.final ? "" : "draft";
  row.textContent = id + " · " + (segment.final ? "" : "识别中 · ") + segment.text;
  $("empty-transcript").hidden = true;
}

function showMinutes(value) {
  const blocks = buildMinutesDocument(value, segments);
  minutesMarkdown = toMarkdown(blocks);
  renderMinutes(blocks, $("minutes-content"), (id) => $("segment-" + id)?.focus());
  $("manual-copy").hidden = true;
  $("minutes").hidden = false;
}

async function poll() {
  while (!stopped && phase !== "done") {
    try {
      const { events } = await api(meetingPath("events?after=" + after));
      if (stopped) return;
      $("status").textContent = "";
      for (const event of events) {
        // 重连可能重放已经应用的事件，按游标跳过重复项。
        if (event.meeting_id !== session.meeting_id || event.seq <= after) continue;
        if (event.type === "meeting.roster") showRoster(event.data.people);
        if (event.type === "meeting.state") updatePhase(event.data.phase);
        if (["transcript.partial", "transcript.final"].includes(event.type)) showSegment(event);
        if (event.type === "transcript.discarded") {
          segments.delete(event.data.segment_id);
          $("segment-" + event.data.segment_id)?.remove();
        }
        if (event.type === "transcript.warning") $("audio-status").textContent = event.data.message;
        if (event.type === "transcript.completed" && session.audio_mode === "vosk") {
          $("audio-status").textContent ||= event.data.final_count ? "转写已完成" : "未识别到有效语音";
        }
        if (event.type === "minutes.ready") showMinutes(event.data);
        if (event.type === "minutes.error") {
          const { code, message } = event.data;
          $("minutes-status").textContent = code === "PARTIAL_TRANSCRIPT" ? message : message + "（" + code + "）";
          $("minutes-retry").textContent = event.data.code === "PARTIAL_TRANSCRIPT"
            ? "使用已确认的转写生成" : "重新生成纪要";
        }
        after = event.seq;
        // 模拟模式下给同一批返回的多次修订留出可观察的时间。
        if (session.audio_mode === "mock" && event.type === "transcript.partial") {
          await new Promise((resolve) => setTimeout(resolve, 120));
        }
      }
    } catch (error) {
      $("status").textContent = error.status ? error.message : "连接中断，正在重连";
      if (error.status >= 400 && error.status < 500) return;
      await new Promise((resolve) => setTimeout(resolve, 1000));
    }
  }
}

function openRoom(credentials) {
  session = credentials;
  const { meeting_id, topic } = session;
  sessionStorage.setItem("meeting:" + meeting_id, JSON.stringify(session));
  // 邀请链接只带会议编号，成员凭证保存在当前标签页。
  const invite = new URL("/", location.origin);
  invite.searchParams.set("meeting", meeting_id);
  history.replaceState(null, "", invite);
  $("invite").value = invite.href;
  $("title").textContent = topic || "未命名会议";
  $("mode").textContent = session.audio_mode === "vosk" ? "实时语音转写" : "固定事件联调";
  $("entry").hidden = true;
  $("room").hidden = false;
  updatePhase("waiting");
  void poll();
}

if (target) {
  $("entry-title").textContent = $("enter").textContent = "加入会议";
  $("topic-field").hidden = true;
  const saved = sessionStorage.getItem("meeting:" + target);
  if (saved) {
    session = JSON.parse(saved);
    api(meetingPath("resume"), { method: "POST" }).then(() => openRoom(session)).catch((error) => {
      sessionStorage.removeItem("meeting:" + target);
      session = undefined;
      $("status").textContent = error.message;
    });
  }
}

$("entry-form").onsubmit = async (event) => {
  event.preventDefault();
  const data = Object.fromEntries(new FormData(event.currentTarget));
  $("enter").disabled = true;
  try {
    openRoom(await api(target ? "/api/meetings/" + encodeURIComponent(target) + "/join" : "/api/meetings",
      { method: "POST", body: JSON.stringify({ ...data, request_id: requestId }) }));
  } catch (error) {
    $("status").textContent = error.message;
    if (error.status) requestId = crypto.randomUUID();
  } finally {
    $("enter").disabled = false;
  }
};

for (const command of ["start", "end", "leave", "minutes-retry"]) {
  $(command).onclick = async () => {
    if (pending) return;
    pending = $(command).disabled = true;
    try {
      if (command === "leave") await closeDevice();
      await api(meetingPath(command), { method: "POST" });
      if (command === "leave") {
        stopListening();
        stopped = true;
        $("room").hidden = true;
        const rejoin = document.createElement("a");
        rejoin.href = location.href;
        rejoin.textContent = "重新进入";
        $("status").replaceChildren("已离开会议。", rejoin);
      }
    } catch (error) {
      $("status").textContent = error.message;
    } finally {
      pending = $(command).disabled = false;
    }
  };
}

$("copy").onclick = async () => {
  const text = minutesMarkdown;
  try {
    await navigator.clipboard.writeText(text);
    $("status").textContent = "已复制纪要";
  } catch {
    const manual = $("manual-copy");
    manual.hidden = false;
    manual.value = text;
    manual.select();
    $("status").textContent = "请手动复制选中的全文";
  }
};
