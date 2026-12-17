"""固定转写和纪要事件。调用时须持有会议锁。"""

LINES = [
    "建议周三上线，能赶上活动。",
    "周三来不及。我们就定周五上线。",
    "小李周四前完成回归测试。",
    "发布通知也要准备，负责人和时间下次再定。",
]
DRAFTS = {"draft1": "建议", "draft2": "建议周三", "draft3": "建议周三上线"}


def advance(meeting, step):
    if step in DRAFTS:
        revision = list(DRAFTS).index(step) + 1
        meeting.emit("transcript.partial", segment_id="01", revision=revision, text=DRAFTS[step])
    elif step == "final1":
        meeting.emit("transcript.final", segment_id="01", revision=4, text=LINES[0])
        meeting.emit("transcript.final", segment_id="02", revision=1, text=LINES[1])
    elif step == "tail":
        for number in (3, 4):
            meeting.emit("transcript.final", segment_id=f"{number:02}", revision=1, text=LINES[number - 1])
        meeting.emit("transcript.completed")
        if not meeting.minutes_provider:
            meeting.set_phase("generating")
    elif step == "summary":
        if meeting.minutes_provider:
            meeting.prepare_minutes()
            return
        participants = [p["nickname"] for p in meeting.people.values()]
        meeting.emit("minutes.ready", topic=meeting.topic or "版本发布评审",
                     started_at=meeting.started_at, ended_at=meeting.ended_at,
                     participants=participants, participant_count=len(participants),
                     topics=[{"topic_id": "release", "title": "版本发布",
                              "points": [{"text": "排期讨论考虑了活动窗口。", "evidence": ["01"]}]}],
                     decisions=[{"topic_id": "release", "text": "周五上线", "evidence": ["02"]}],
                     actions=[{"topic_id": "release", "task": "完成回归测试",
                               "owner": "小李", "scheduled_for": None, "schedule_basis": None,
                               "deadline": "周四前", "evidence": ["03"]},
                              {"topic_id": "release", "task": "准备发布通知",
                               "owner": None, "scheduled_for": None, "schedule_basis": None,
                               "deadline": None, "evidence": ["04"]}])
        meeting.set_phase("done")
