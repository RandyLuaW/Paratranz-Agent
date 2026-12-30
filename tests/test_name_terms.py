"""项目术语中的姓名应优先于旧译，并覆盖翻译和放行路径。"""
import json

import pytest
from fake_llm import FakeLLM
from fastapi.testclient import TestClient

from paratranz_agent.models import StringItem
from paratranz_agent.pipelines import BlockedReviewPipeline, TranslatePipeline
from paratranz_agent.server.app import create_app


def _row(src, sid=1000):
    return dict(id=sid, original=src, key=str(sid), translation="", stage=0, fileId=101)


def _reply(text):
    return FakeLLM(responder=lambda _: json.dumps({"items": [{"id": 1000, "translation": text}]}))


@pytest.mark.parametrize(("src", "wrong", "right"), [
    ("Niki's camera.", "尼基的相机。", "尼奇的相机。"),
    ("Sam nods.", "山姆点头。", "萨姆点头。"),
    ('<<npcHairColour "Sydney">> It is Sydney.', '<<npcHairColour "Sydney">>是西德尼。',
     '<<npcHairColour "Sydney">>是悉尼。'),
])
def test_wrong_name_blocked_and_old_tm_not_recommended(client, cfg, store, fake, src, wrong, right):
    fake.state["strings"] = [_row(src)]
    fake.state["terms"] = [
        dict(id=idx, term=name, translation=tr, pos="noun", note=note)
        for idx, (name, tr, note) in enumerate([
            ("Sam", "萨姆", "人名，People of Interest"),
            ("Niki", "尼奇", "人名，People of Interest"),
            ("Sydney", "悉尼", "悉尼"),
        ], 1)
    ]
    stats = TranslatePipeline(client, cfg, store, _reply(wrong)).run(dry_run=False)
    assert stats.blocked == 1 and stats.written == 0
    assert "译名" in stats.blocked_samples[0]["reason"]
    assert not store.tm_exact(src, project=client.project_id)
    # 同原文的另一条记录，避免自动跳过已进入待复核队列的原 id。
    fake.state["strings"] = [_row(src, 1001)]
    store.tm_add(src, wrong, project=client.project_id)
    payloads = []

    def respond(messages):
        payloads.append(json.loads(messages[-1]["content"]))
        return json.dumps({"items": [{"id": 1001, "translation": right}]})

    pipe = TranslatePipeline(client, cfg, store, FakeLLM(responder=respond))
    stats = pipe.run(dry_run=False)
    assert stats.tm_hit == 0 and stats.written == 1
    assert not payloads[0]["references"] and "tm_reference" not in payloads[0]["items"][0]
    assert fake.state["strings"][0]["translation"] == right


def test_names_survive_glossary_cap_and_bad_fuzzy_refs(client, cfg, store):
    terms = {f"Word{i}": {"translation": "词"} for i in range(45)}
    src = " ".join(terms) + " and Samuel waved."
    terms["Sam"] = {"translation": "萨姆", "note": "人名", "variants": ["Samuel"]}
    store.tm_add(src + "!", "山姆挥手。", project=client.project_id)
    pipe = TranslatePipeline(client, cfg, store, FakeLLM())
    payload = json.loads(pipe._build_messages([StringItem(**_row(src))], terms=terms)[-1]["content"])
    assert len(payload["glossary"]) == 40
    assert payload["glossary"][0]["term"] == "Sam"
    assert payload["glossary"][0]["variants"] == ["Samuel"]
    assert not payload["references"] and "tm_reference" not in payload["items"][0]


def test_macro_arguments_and_lowercase_common_words_are_not_glossary_names(store):
    store.term_upsert("River", "瑞沃", note="人名")
    assert store.glossary_for(['<<npcHairColour "River">> by the river']) == []
    assert store.glossary_for(['<<npcHairColour "River">> River waves.'])[0]["name"] is True


@pytest.mark.parametrize(("src", "dst", "blocked"), [
    ('<<npcHairColour "Sydney">>', '<<npcHairColour "Sydney">>', False),
    ('<<npcHairColour "Sydney">> Sydney', '<<npcHairColour "悉尼">> 悉尼', True),
    ('<<npcHairColour "Sydney">> Sydney', '悉尼', True),
    ("[[Sydney|Harbour]]", "[[西德尼|Harbour]]", True),
    ("[[Go|Sydney]]", "[[去|Sydney]]", False),
    ("<<link [[Go with <<him>>|Sydney Room]]>>", "<<link [[跟<<him>>走|Sydney Room]]>>", False),
    ('<<link "Go" "Sydney Room">>', '<<link "去" "Sydney Room">>', False),
    ('<<note "Sydney is here" "red">>', '<<note "西德尼在这里" "red">>', True),
    ("C.npc.Sydney.pronoun /* Sydney */", "C.npc.Sydney.pronoun /* Sydney */", False),
    ("Say hello to Sydney.", "向悉尼问好。", False),
    ("$Sydney and {{Sydney}}", "$Sydney和{{Sydney}}", False),
    ("Sydneytown", "小镇", False),
    ("A river flows.", "河在流淌。", False),
    ("Alex smiles.", "爱丽克斯笑了。", False),
    ("The sword.", "刀。", False),
])
def test_name_scope(client, cfg, store, fake, src, dst, blocked):
    fake.state["strings"] = [_row(src)]
    store.term_upsert("Sydney", "悉尼", pos="noun", note="悉尼")
    store.term_upsert("River", "瑞沃", note="人名")
    store.term_upsert("Alex", "艾利克斯", note="人名（男：艾历克思，女：爱丽克斯）")
    store.term_upsert("sword", "剑", pos="noun")
    pipe = TranslatePipeline(client, cfg, store, _reply(dst))
    stats = pipe.run(dry_run=True, sync_terms=False)
    assert stats.blocked == int(blocked) and stats.llm_ok == int(not blocked)
    cfg.translate.enforce_terms = False
    assert pipe.run(dry_run=True, sync_terms=False).llm_ok == 1


def test_manual_approval_and_natural_omission_filter(tmp_path):
    app = create_app(tmp_path / "state", mock=True)
    with TestClient(app, base_url="http://127.0.0.1") as c:
        ctx = app.state.ctx
        ctx.store.term_upsert("Niki", "尼奇", note="人名")
        sid = ctx.client.create_strings(
            [{"key": "k_niki", "original": "Niki sees <<his>> car."}],
            file_id=101,
            concurrency=1,
        )["created"][0]
        ctx.store.blocked_upsert(project=ctx.client.project_id, string_id=sid, file_id=101,
                                 key_name="k_niki",
                                 original="Niki sees <<his>> car.", translation="尼基看见车。",
                                 reason="缺失代词")
        row = c.get("/api/blocked").json()["items"][0]
        rid = row["id"]
        ctx.store.blocked_set_review(rid, decision="manual",
                                     note="安全护栏拦截放行：缺失（模型意见：自然省略）")
        assert c.get("/api/blocked?kind=guard_natural_omission").json()["total"] == 0
        bad = c.patch(f"/api/blocked/{rid}", json={"translation": "尼基看见<<his>>车。"}).json()["item"]
        assert not bad["qa_ok"] and "尼奇" in bad["qa_issues"][0]
        assert c.post("/api/blocked/approve", json={"ids": [rid]}).status_code == 400
        ok = c.patch(f"/api/blocked/{rid}", json={"translation": "尼奇看见<<his>>车。"}).json()["item"]
        assert ok["qa_ok"]
        assert c.post("/api/blocked/approve", json={"ids": [rid]}).status_code == 200


@pytest.mark.parametrize(("decision", "tr", "passed"), [
    ("approve", "", False), ("fix", "山姆点头。", False), ("fix", "萨姆点头。", True),
])
def test_model_review_name_guard(client, cfg, store, fake, decision, tr, passed):
    fake.state["strings"] = [_row("Sam nods.")]
    store.term_upsert("Sam", "萨姆", note="人名")
    store.blocked_upsert(project=client.project_id, string_id=1000,
                         original="Sam nods.", translation="山姆点头。", reason="错名")

    def respond(messages):
        rid = json.loads(messages[-1]["content"])["items"][0]["id"]
        return json.dumps({"items": [{"id": rid, "decision": decision, "translation": tr, "note": "复核"}]})

    stats = BlockedReviewPipeline(client, cfg, store, FakeLLM(responder=respond)).run(dry_run=False)
    assert stats.written == int(passed) and stats.guard_rejected == int(not passed)


def test_project_terms_not_enforced_in_another_project(client, cfg, store, fake):
    fake.state["terms"] = [dict(id=1, term="Sam", translation="萨姆", pos="noun", note="人名")]
    pipe = TranslatePipeline(client, cfg, store, _reply("山姆点头。"))
    pipe.sync_terms_from_platform()
    assert "Sam" in store.term_all(project=client.project_id)
    assert "Sam" not in store.term_all(project=client.project_id + 1)
    store.term_upsert("Sam", "萨姆", note="人名", project=client.project_id + 1)
    fake.state["strings"] = [_row("Sam nods.")]
    fake.state["terms"] = []
    assert pipe.run(dry_run=True).llm_ok == 1


def test_shared_tm_source_keeps_each_items_score(client, cfg, store, monkeypatch):
    from paratranz_agent.store import TMHit

    def search(src, **kwargs):
        return [TMHit("Open the gate!", "开门！", 0.91 if src.endswith("?") else 0.98, "platform")]

    monkeypatch.setattr(store, "tm_search", search)
    pipe = TranslatePipeline(client, cfg, store, FakeLLM())
    rows = [StringItem(**_row("Open the gate" + end, idx)) for idx, end in enumerate(("?", "."), 1)]
    payload = json.loads(pipe._build_messages(rows, terms={})[-1]["content"])
    assert len(payload["references"]) == 1
    assert [item["tm_reference"]["score"] for item in payload["items"]] == [0.91, 0.98]
