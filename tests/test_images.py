import base64
import io
import json

import pytest
from PIL import Image

from fakes import make_task
from rcbench import images
from rcbench.subscription import Session, ToolError, start_run
from rcbench.tasks import save_tasks
from rcbench.trace import codex_without_pictures, slim
from test_subscription import answer, open_run, stdio

URL = "https://img.runcity.org/storage/0/aa/named-after-the-answer.jpg"


def photo(size=(3000, 2000), fmt="JPEG", mode="RGB", **options) -> bytes:
    out = io.BytesIO()
    Image.new(mode, size, "navy").save(out, fmt, **options)
    return out.getvalue()


def test_a_stored_picture_is_pixels_only_and_no_larger_than_a_model_reads():
    exif = Image.Exif()
    exif[0x010E] = "the bridge of the answer"      # ImageDescription
    exif[0x0112] = 6                               # Orientation: turned on its side
    data, fmt, size = images.normalise(photo(exif=exif.tobytes()))
    stored = Image.open(io.BytesIO(data))
    assert fmt == "jpeg" and size == stored.size == (1045, 1568)        # upright, longest side at the limit
    assert not stored.getexif() and b"bridge" not in data
    # a drawing stays a PNG, on white where it was transparent; a small picture is not enlarged
    data, fmt, size = images.normalise(photo((40, 30), "PNG", "RGBA"))
    assert fmt == "png" and size == (40, 30) and Image.open(io.BytesIO(data)).mode == "RGB"
    with pytest.raises(images.NotAPicture):
        images.normalise(b"ID3\x03 this is an mp3")


@pytest.fixture
def home(tmp_path):
    tasks = [make_task("700"),
             make_task("701", description="См. рисунок. Найдите это место.", image_urls=[URL], media=["image"],
                       explanation="Загадан фонтан на Садовой площади, изображённый на рисунке."),
             make_task("702", description="Послушайте запись и найдите улицу.", media=["image", "audio"],
                       image_urls=["https://img.runcity.org/storage/1/bb/a.mp3"],
                       explanation="Загадана улица Композиторов, по мелодии.")]
    save_tasks(tasks, tmp_path / "data" / "tasks" / "x2026.jsonl")
    return tmp_path


def fetch(home, **kw):
    from rcbench.tasks import load_tasks
    served = []

    def download(url):
        served.append(url)
        return b"ID3 sound" if url.endswith(".mp3") else photo((800, 600))

    counts = images.fetch_event(load_tasks(home / "data" / "tasks" / "x2026.jsonl"), home, download=download, delay=0, **kw)
    return counts, served


def test_pictures_are_downloaded_once_and_indexed_by_checkpoint(home):
    counts, served = fetch(home)
    assert counts == {"riddles": 2, "stored": 1, "kept": 0, "skipped": 1} and len(served) == 2
    index = json.loads((home / "data" / "images" / "x2026" / "index.json").read_text(encoding="utf-8"))
    entry, = index["x2026/cp701"]
    assert entry["file"] == "cp701_1.jpg" and entry["source"] == URL and (entry["width"], entry["height"]) == (800, 600)
    assert index["x2026/cp702"][0]["skipped"] == "not a picture"          # recorded, never shown
    assert sorted(p.name for p in (home / "data" / "images" / "x2026").iterdir()) == ["cp701_1.jpg", "index.json"]
    counts, served = fetch(home)                                          # a second time nothing is asked of the site
    assert counts == {"riddles": 2, "stored": 0, "kept": 1, "skipped": 1} and not served
    assert fetch(home, refresh=True)[0]["stored"] == 1


def test_a_picture_riddle_is_not_run_before_its_picture_is_stored(home):
    with pytest.raises(ValueError, match="rcbench images.*x2026/cp701"):
        open_run(home, arms=("closed",), with_images=True)
    assert open_run(home, arms=("closed",))["task_ids"] == ["x2026/cp700"]    # text riddles need none
    fetch(home)
    run = open_run(home, "haiku", arms=("closed",), with_images=True)         # another label: a run id is model and second
    assert run["task_ids"] == ["x2026/cp700", "x2026/cp701"]                  # the mp3 one stays out: it needs audio
    recorded, = run["tasks"]["pictures"]["x2026/cp701"]
    assert recorded["file"] == "data/images/x2026/cp701_1.jpg" and len(recorded["sha256"]) == 64
    with pytest.raises(ValueError, match="not run on Codex yet"):             # nobody has seen a picture reach it
        open_run(home, "gpt-x", arms=("closed",), with_images=True, harness="codex")


def test_only_narrows_a_run_to_named_checkpoints(home):
    fetch(home)
    run = open_run(home, arms=("closed",), with_images=True, only=["x2026/cp701"])
    assert run["task_ids"] == ["x2026/cp701"] and run["skipped"]["not named in --only"] == 1
    assert run["config"]["only"] == ["x2026/cp701"]
    with pytest.raises(ValueError, match="--only names checkpoints that are not tasks of this run: x2026/cp702"):
        open_run(home, arms=("closed",), with_images=True, only=["x2026/cp702"])     # excluded by a rule: not named back in


def test_solver_and_judge_get_the_stored_picture_beside_the_text(home):
    fetch(home)
    run = open_run(home, arms=("closed",), with_images=True)
    text_id, picture_id = (f"{run['run_id']}/closed/x2026/cp{cp}" for cp in (700, 701))
    stored = (home / "data" / "images" / "x2026" / "cp701_1.jpg").read_bytes()

    (plain, shown, _), = [stdio("rcbench.mcp_server", home, [
        ("get_task", {"task_id": text_id}), ("get_task", {"task_id": picture_id}),
        ("submit_answer", {"task_id": picture_id, "place": "фонтан", "clues": "на рисунке фонтан"})])[1]]
    # a riddle without pictures reads exactly as before: one text block and the same value, structured
    assert [c.type for c in plain.content] == ["text"] and plain.structured_content == json.loads(plain.content[0].text)
    assert "pictures" not in plain.structured_content
    # a picture riddle: the text says a picture follows, the picture follows, and nothing structured hides it
    assert [c.type for c in shown.content] == ["text", "image"] and shown.structured_content is None
    task = json.loads(shown.content[0].text)
    assert "приложено картинок: 1" in task["pictures"] and list(task).index("pictures") == list(task).index("checkpoint_text") + 1
    assert base64.b64decode(shown.content[1].data) == stored and shown.content[1].mime_type == "image/jpeg"
    assert "runcity" not in shown.content[0].text and "cp701_1" not in shown.content[0].text    # no address, no file name

    case, = stdio("rcbench.judge_server", home, [("get_case", {"case_id": picture_id})])[1]
    assert [c.type for c in case.content] == ["text", "image"] and base64.b64decode(case.content[1].data) == stored
    assert "приложено картинок: 1" in json.loads(case.content[0].text)["pictures"]

    # the call log names the file that went out and keeps none of its bytes
    log = (home / run["run_dir"] / "calls" / "closed_x2026_cp701.jsonl").read_text(encoding="utf-8")
    first = json.loads(log.split("\n")[0])
    assert first["pictures"] == [{"file": "data/images/x2026/cp701_1.jpg", "sha256": run["tasks"]["pictures"]["x2026/cp701"][0]["sha256"]}]
    assert len(log) < 3000


def test_a_picture_that_changed_after_the_run_opened_stops_the_solver(home):
    fetch(home)
    run = open_run(home, arms=("closed",), with_images=True)
    sid = f"{run['run_id']}/closed/x2026/cp701"
    (home / "data" / "images" / "x2026" / "cp701_1.jpg").write_bytes(photo((10, 10)))
    s = Session(home)
    with pytest.raises(ToolError, match="Остановись"):       # a fault of the harness: the id is interrupted, not answered
        s.call("get_task", sid)
    assert s.attached() == [] and (home / run["run_dir"] / "interrupted" / "closed_x2026_cp701.json").exists()


def test_a_kept_transcript_holds_the_hash_of_a_picture_not_its_bytes():
    data = photo((800, 600))
    picture = {"type": "image", "source": {"type": "base64", "media_type": "image/jpeg", "data": base64.b64encode(data).decode()}}
    entries = [{"type": "user", "message": {"role": "user", "content": [
        {"type": "tool_result", "tool_use_id": "t1", "content": [{"type": "text", "text": "{...}"}, picture]}]}}]
    kept = slim(entries)[1]["message"]["content"][0]["content"]
    assert kept[0] == {"type": "text", "text": "{...}"}
    assert kept[1]["source"] == {"type": "omitted", "media_type": "image/jpeg", "bytes": len(data),
                                 "sha256": __import__("hashlib").sha256(data).hexdigest()}


def test_a_codex_transcript_holds_the_hash_of_a_picture_not_its_bytes():
    data = photo((800, 600))
    encoded, sha = base64.b64encode(data).decode(), __import__("hashlib").sha256(data).hexdigest()
    event = {"type": "item.completed", "item": {"type": "mcp_tool_call", "server": "rcbench", "tool": "get_task", "result": {
        "content": [{"type": "text", "text": "{...}"}, {"type": "image", "data": encoded, "mimeType": "image/jpeg"}]},
        "forwarded": [{"type": "input_image", "image_url": "data:image/jpeg;base64," + encoded}]}}
    kept = codex_without_pictures(event)["item"]
    assert kept["result"]["content"] == [{"type": "text", "text": "{...}"}, {"type": "image", "mimeType": "image/jpeg", "data": {
        "omitted": True, "sha256": sha, "bytes": len(data)}}]
    assert kept["forwarded"] == [{"type": "input_image", "image_url": f"data:image/jpeg;omitted;sha256={sha};bytes={len(data)}"}]
    assert encoded not in json.dumps(kept) and codex_without_pictures("not an event") == "not an event"


def test_the_report_reads_a_case_that_came_with_a_picture(tmp_path):
    from rcbench.html_report import _agent_notes
    case = {"case_id": "r/closed/x2026/cp701", "checkpoint_text": "См. рисунок.", "key": {"organisers_explanation": "фонтан"}}
    result = {"type": "tool_result", "content": [
        {"type": "text", "text": json.dumps(case, ensure_ascii=False, indent=2)},
        {"type": "image", "source": {"type": "omitted", "media_type": "image/png", "sha256": "0" * 64, "bytes": 1}},
        {"type": "text", "text": "[Image: source: /root/.claude/projects/p/tool-results/mcp-rcjudge-blob-1.png]"}]}
    path = tmp_path / "judge.jsonl"
    path.write_text(json.dumps({"type": "user", "message": {"role": "user", "content": [result]}}, ensure_ascii=False) + "\n",
                    encoding="utf-8")
    assert _agent_notes(path)[1] == case
