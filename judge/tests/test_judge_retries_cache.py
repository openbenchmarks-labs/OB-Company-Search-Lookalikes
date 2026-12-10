"""Judge retries and the on-disk verdict cache (offline: stub judges, no network, no sleep).

  - A failed judge call is retried with a 2, 4, 8 s wait, and a later success is its vote.
  - A call that still fails after the retries is not a vote.
  - A cached verdict skips the judge call, also after a restart (read back from disk).
  - A failed call is never cached.
  - A change of system prompt (rubric or seed block) misses the cache.
"""
from __future__ import annotations

import dataclasses
import json
from types import SimpleNamespace

import pytest

from harness.models import Candidate, JudgedCandidate, RunResult, Seed
from judge import llm_judge
from judge.llm_judge import Judge, JudgeError, JudgePanel

SEED = Seed(seed_slug="acme", seed_name="Acme", seed_domain="acme.example",
            description="B2B support", category="b2b-saas")
CAND = Candidate(name="Co1", domain="co1.com", rank=1)


def _run(cands: list[Candidate]) -> RunResult:
    return RunResult(seed_slug="acme", provider_slug="x", config_name="c", config={},
                     candidates=cands, latency_ms=1)


@pytest.fixture
def sleeps(monkeypatch: pytest.MonkeyPatch) -> list[float]:
    waited: list[float] = []
    monkeypatch.setattr(llm_judge.time, "sleep", waited.append)
    return waited


@pytest.fixture
def cache_file(tmp_path, monkeypatch: pytest.MonkeyPatch):
    path = tmp_path / "verdicts.jsonl"
    monkeypatch.setenv("LOOKALIKE_JUDGE_CACHE_FILE", str(path))
    monkeypatch.delenv("LOOKALIKE_JUDGE_NO_CACHE", raising=False)
    monkeypatch.setattr(llm_judge, "_VERDICT_CACHE", {})
    monkeypatch.setattr(llm_judge, "_VERDICT_CACHE_LOADED", False)
    return path


# --------------------------------------------------------------------------- #
# Retries (stub judges in a live panel)                                        #
# --------------------------------------------------------------------------- #

class StubJudge:
    """Raises the queued errors in order, then votes `vote`."""

    def __init__(self, vote: bool, errors: list[Exception] | None = None, always_fail: Exception | None = None):
        self.model = "stub"
        self.vote = vote
        self.errors = list(errors or [])
        self.always_fail = always_fail
        self.calls = 0

    def score_candidate(self, seed: Seed, candidate: Candidate) -> JudgedCandidate:
        self.calls += 1
        if self.always_fail is not None:
            raise self.always_fail
        if self.errors:
            raise self.errors.pop(0)
        return JudgedCandidate(candidate=candidate, relevant=self.vote, rationale="stub")


def _panel(judges: list[StubJudge]) -> JudgePanel:
    panel = JudgePanel(models=["a", "b", "c"], mock=True)
    panel.mock = False  # live path: retries apply
    panel.concurrency = 1
    panel.judges = judges  # type: ignore[assignment]
    panel.vote_labels = ["a", "b", "c"]
    return panel


def test_retry_then_success(sleeps: list[float]) -> None:
    flaky = StubJudge(True, errors=[TimeoutError("t1"), TimeoutError("t2")])
    third = StubJudge(False)
    jr = _panel([flaky, StubJudge(True), third]).score_run(SEED, _run([CAND]))
    assert flaky.calls == 3
    assert sleeps == [2, 4]
    assert jr.judged[0].relevant is True
    assert [v.relevant for v in jr.judged[0].votes] == [True, True]
    assert third.calls == 0  # first two agree once the retry succeeds


def test_retries_exhausted_is_not_a_vote(sleeps: list[float]) -> None:
    dead = StubJudge(False, always_fail=TimeoutError("down"))
    jr = _panel([dead, StubJudge(True), StubJudge(True)]).score_run(SEED, _run([CAND]))
    assert dead.calls == 4  # first call + 3 retries
    assert sleeps == [2, 4, 8]
    # The failed seat is empty: the third judge decides, and no "no" vote is recorded.
    assert jr.judged[0].relevant is True
    assert [v.judge_model for v in jr.judged[0].votes] == ["b", "c"]


def test_retries_exhausted_without_majority_fails(sleeps: list[float]) -> None:
    dead = StubJudge(False, always_fail=TimeoutError("down"))
    with pytest.raises(JudgeError):
        _panel([dead, StubJudge(True), StubJudge(False)]).score_run(SEED, _run([CAND]))


# --------------------------------------------------------------------------- #
# Verdict cache (one live Judge with a stub client)                            #
# --------------------------------------------------------------------------- #

class StubClient:
    def __init__(self, fail: bool = False):
        self.calls = 0
        self.fail = fail
        self.chat = SimpleNamespace(completions=SimpleNamespace(create=self._create))

    def _create(self, **request):
        self.calls += 1
        if self.fail:
            raise TimeoutError("judge down")
        body = {"anchor_match": True, "capabilities_matched": [], "relevant": True, "rationale": "same category"}
        return SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(content=json.dumps(body)))], usage=None)


def _judge(client: StubClient) -> Judge:
    judge = Judge(mock=True)
    judge.mock = False
    judge._client = client
    judge._kind = "openai"
    judge._send_model = judge.model
    return judge


def _forget_memory(monkeypatch: pytest.MonkeyPatch) -> None:
    """Simulate a new process: empty the in-memory cache so it is read back from disk."""
    monkeypatch.setattr(llm_judge, "_VERDICT_CACHE", {})
    monkeypatch.setattr(llm_judge, "_VERDICT_CACHE_LOADED", False)


def test_cache_hit_skips_call(cache_file, monkeypatch: pytest.MonkeyPatch) -> None:
    client = StubClient()
    judge = _judge(client)
    first = judge.score_candidate(SEED, CAND)
    second = judge.score_candidate(SEED, CAND)
    assert client.calls == 1
    assert (second.relevant, second.rationale) == (first.relevant, first.rationale)

    lines = [json.loads(line) for line in cache_file.read_text().splitlines()]
    assert len(lines) == 1
    assert {"judge", "prompt_version", "seed", "system_sha", "candidate"} <= lines[0].keys()

    _forget_memory(monkeypatch)
    third = _judge(client).score_candidate(SEED, CAND)
    assert client.calls == 1  # served from the file on disk
    assert third.relevant is True


def test_failed_call_is_never_cached(cache_file) -> None:
    down = StubClient(fail=True)
    with pytest.raises(TimeoutError):
        _judge(down).score_candidate(SEED, CAND)
    assert not cache_file.exists() or cache_file.read_text() == ""

    up = StubClient()
    assert _judge(up).score_candidate(SEED, CAND).relevant is True
    assert up.calls == 1  # judged, not served a stored failure


def test_prompt_change_misses_cache(cache_file, monkeypatch: pytest.MonkeyPatch) -> None:
    client = StubClient()
    _judge(client).score_candidate(SEED, CAND)
    assert client.calls == 1

    # Edited rubric: same judge, prompt version, seed and candidate, new system prompt.
    monkeypatch.setattr(llm_judge, "JUDGE_SYSTEM_PROMPT", llm_judge.JUDGE_SYSTEM_PROMPT + "\nEdited.")
    _judge(client).score_candidate(SEED, CAND)
    assert client.calls == 2

    # Edited seed definition (part of the system prompt): also a miss.
    edited_seed = dataclasses.replace(SEED, description="B2B support, edited")
    _judge(client).score_candidate(edited_seed, CAND)
    assert client.calls == 3

    # Another judge model: a miss too.
    other = _judge(client)
    other.model = "another-judge"
    other.score_candidate(SEED, CAND)
    assert client.calls == 4
