"""使用可控的模拟模型测试校验规则与实际会议流程。"""

from copy import deepcopy
import json
from io import BytesIO
import time
import unittest
from unittest.mock import patch
from urllib.error import HTTPError

from eval_server import run
from eval_streaming_asr import FakeRecognizer, scenario as asr_scenario
from minutes import EXAMPLE_INPUT, EXAMPLE_OUTPUT, MinutesError, MinutesProviderError, generate_minutes, openai_provider


METADATA = {"topic": "记录人填写的主题", "participants": ["小张"], "started_at": "", "ended_at": ""}
SEGMENTS = [{"segment_id": "01", "text": "确认周五上线。"}]


def sample(ref):
    return {
        "inferred_topic": "上线",
        "topics": [{"topic_id": "release", "title": "发布",
                    "points": [{"text": "确定上线安排", "evidence": [ref]}]}],
        "decisions": [{"topic_id": "release", "text": "周五上线", "evidence": [ref]}],
        "actions": [{"topic_id": "release", "task": "准备通知", "owner": None, "scheduled_for": None,
                     "schedule_basis": None, "deadline": None,
                     "evidence": [ref]}],
    }


class ValidationTests(unittest.TestCase):
    def test_deepseek_routes_to_official_endpoint_and_maps_auth_error(self):
        url = "https://api.deepseek.com/responses"
        rejected = HTTPError(url, 401, "Unauthorized", {}, BytesIO(b"sensitive upstream detail"))
        env = {"DEEPSEEK_API_KEY": "test-deepseek", "OPENAI_API_KEY": "test-openai"}
        with patch.dict("os.environ", env), patch("minutes.urlopen", side_effect=rejected) as send:
            with self.assertRaises(MinutesProviderError) as failure:
                openai_provider("deepseek-flash")("{}")
        request = send.call_args.args[0]
        self.assertEqual(request.full_url, url)
        self.assertEqual(request.get_header("Authorization"), "Bearer test-deepseek")
        output_format = json.loads(request.data)["text"]["format"]
        self.assertEqual(output_format["type"], "json_schema")
        self.assertNotIn("strict", output_format)
        self.assertEqual(failure.exception.code, "MINUTES_AUTH")
        self.assertEqual(failure.exception.status, 401)
        self.assertNotIn("sensitive", str(failure.exception))

    def test_one_shot_precedes_current_meeting(self):
        example = generate_minutes(lambda _: EXAMPLE_OUTPUT, EXAMPLE_INPUT["meeting"],
                                   EXAMPLE_INPUT["transcript"])
        self.assertEqual([d["text"] for d in example["decisions"]], ["周五迁移机房"])
        self.assertIsNone(example["actions"][1]["owner"])
        self.assertEqual(example["actions"][-1]["scheduled_for"], "周五")
        self.assertEqual(example["actions"][-1]["evidence"], ["05", "03"])
        provider_result = {
            "status": "completed",
            "output": [{"type": "message", "content": [
                {"type": "output_text", "text": json.dumps(sample("01"))},
            ]}],
        }
        with patch.dict("os.environ", {"OPENAI_API_KEY": "test-key"}), patch(
            "minutes.urlopen", return_value=BytesIO(json.dumps(provider_result).encode("utf-8"))
        ) as send:
            generate_minutes(openai_provider("test-model"), METADATA, SEGMENTS)
        payload = json.loads(send.call_args.args[0].data)
        self.assertEqual([message["role"] for message in payload["input"]], ["user", "assistant", "user"])
        self.assertEqual(json.loads(payload["input"][0]["content"]), EXAMPLE_INPUT)
        self.assertEqual(json.loads(payload["input"][1]["content"]), EXAMPLE_OUTPUT)
        self.assertEqual(json.loads(payload["input"][2]["content"])["transcript"], SEGMENTS)

    def test_metadata_and_empty_fields(self):
        result = generate_minutes(lambda _: sample("01"), METADATA, SEGMENTS)
        self.assertEqual(result["topic"], METADATA["topic"])
        self.assertEqual(result["participant_count"], 1)
        self.assertIsNone(result["actions"][0]["deadline"])
        empty = {"inferred_topic": None, "topics": [], "decisions": [], "actions": []}
        result = generate_minutes(lambda _: empty, {**METADATA, "topic": ""}, SEGMENTS)
        self.assertEqual(result["topic"], "未命名会议")
        self.assertEqual(result["decisions"], [])

    def test_invalid_provider_results(self):
        baseline = sample("01")
        cases = [
            {**baseline, "participants": ["模型添加的人"]},
            {**baseline, "actions": {}},
            {**baseline, "topics": baseline["topics"] * 2},
            {**baseline, "decisions": [{**baseline["decisions"][0], "topic_id": "invalid"}]},
            {**baseline, "topics": [{"topic_id": "release", "title": "发布",
                                    "points": [{"text": "无证据", "evidence": ["missing"]}]}]},
        ]
        for evidence in ([], ["missing"], ["01", "01"], [4]):
            cases.append({**baseline, "actions": [{**baseline["actions"][0], "evidence": evidence}]})
        missing = deepcopy(baseline)
        del missing["actions"][0]["deadline"]
        cases.append(missing)
        for output in cases:
            with self.subTest(output=output), self.assertRaises(MinutesError):
                generate_minutes(lambda _: output, METADATA, SEGMENTS)

    def test_empty_and_overlong_input_skip_provider(self):
        for segments in ([], [{"segment_id": "01", "text": "长" * 100_001}]):
            with self.assertRaises(MinutesError):
                generate_minutes(lambda _: self.fail("provider should not be called"), METADATA, segments)

    def test_execution_time_requires_consistent_basis_and_citations(self):
        segments = SEGMENTS + [{"segment_id": "02", "text": "小王负责上线当天值班。"}]
        output = sample("01")
        action = output["actions"][0]
        action.update(task="值班", owner="小王", scheduled_for="周五", schedule_basis="inferred",
                      evidence=["02", "01"])
        self.assertEqual(generate_minutes(lambda _: output, METADATA, segments)["actions"][0], action)
        for overrides in (
            {"evidence": ["02"]}, {"evidence": ["01"]}, {"schedule_basis": None},
            {"schedule_basis": "guessed"}, {"scheduled_for": None},
        ):
            invalid = {**output, "actions": [{**action, **overrides}]}
            with self.subTest(overrides=overrides), self.assertRaises(MinutesError):
                generate_minutes(lambda _: invalid, METADATA, segments)
        explicit = {**action, "scheduled_for": "上线当天", "schedule_basis": "explicit", "evidence": ["02"]}
        self.assertEqual(
            generate_minutes(lambda _: {**output, "actions": [explicit]}, METADATA, segments)["actions"][0],
            explicit,
        )


def test_retry():
    inputs = []

    def provider(source):
        inputs.append(source)
        if len(inputs) == 1:
            return sample("bad-id")
        if len(inputs) == 2:
            raise TimeoutError("mock timeout")
        return sample("02")

    def scenario(call, identity):
        host = call("/api/meetings", post=True, body=identity("小张"), expected=201)
        room = "/api/meetings/" + host["meeting_id"] + "/"
        guest = call(room + "join", post=True, body=identity("小陈"))
        call(room + "minutes-retry", post=True, token=host["token"], expected=409)
        call(room + "start", post=True, token=host["token"])
        call(room + "end", post=True, token=host["token"])
        events = []
        for expected_phase in ("minutes_failed", "minutes_failed", "done"):
            deadline = time.monotonic() + 10
            while time.monotonic() < deadline:
                cursor = events[-1]["seq"] if events else 0
                batch = call(room + f"events?after={cursor}", token=host["token"])["events"]
                events.extend(batch)
                if any(event["type"] == "meeting.state" and event["data"]["phase"] == expected_phase
                       for event in batch):
                    break
            else:
                raise AssertionError(expected_phase)
            if expected_phase == "minutes_failed":
                call(room + "minutes-retry", post=True, token=guest["token"], expected=403)
                call(room + "minutes-retry", post=True, token=host["token"])
        errors = [event["data"]["code"] for event in events if event["type"] == "minutes.error"]
        assert errors == ["MINUTES_INVALID", "MINUTES_FAILED"]
        generated, = [event for event in events if event["type"] == "minutes.ready"]
        assert generated["data"]["participants"] == ["小张", "小陈"]
        done, = [event for event in events if event["type"] == "transcript.completed"]
        assert done["seq"] < generated["seq"]
        call(room + "minutes-retry", post=True, token=host["token"])
        assert len(inputs) == 3 and len(set(inputs)) == 1
        assert len(json.loads(inputs[0])["transcript"]) == 4

    run("http://localhost", in_process=True, scenario=scenario, minutes_provider=provider)


def test_audio_path():
    def provider(source):
        segments = json.loads(source)["transcript"]
        assert segments[-1]["text"] == "尾句已收到"
        return sample(segments[-1]["segment_id"])

    segments, result = run("http://localhost", in_process=True, recognizer_factory=FakeRecognizer,
                           minutes_provider=provider, scenario=lambda call, identity: asr_scenario(
                               call, identity, minutes=True))
    assert result["decisions"][0]["evidence"] == [segments[-1]["segment_id"]]


if __name__ == "__main__":
    suite = unittest.defaultTestLoader.loadTestsFromTestCase(ValidationTests)
    if not unittest.TextTestRunner().run(suite).wasSuccessful():
        raise SystemExit(1)
    test_retry()
    test_audio_path()
    print("PASS: minutes validation, retry with frozen input, and audio-to-minutes integration")
